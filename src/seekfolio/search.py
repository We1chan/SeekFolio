"""Rank files using BM25, cosine similarity, or score-aware reciprocal rank fusion."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

from seekfolio.embeddings import HYBRID_MIN_COSINE, MIN_COSINE, ModelError, SemanticIndex
from seekfolio.library import Library, _continue
from seekfolio.storage import FileRecord, Passage, SearchScope
from seekfolio.text_index import catalog_terms, highlight_terms, significant_terms

SearchMode = Literal["keyword", "semantic", "hybrid", "filename"]
MAX_QUERY_CHARS = 1_500
_RRF_K = 50


@dataclass(frozen=True, slots=True)
class SearchHit:
    file: FileRecord
    passages: tuple[Passage, ...]
    copies: int = 1


@dataclass(frozen=True, slots=True)
class SearchResult:
    hits: tuple[SearchHit, ...]
    mode: SearchMode
    notice: str = ""


type ContentKey = str | int
type Ranking = dict[ContentKey, tuple[int, list[int]]]


def _content_hash(file: FileRecord) -> str | None:
    return file.sha256 if file.size else None


def _fuse(
    keyword: Ranking,
    semantic: Ranking,
    *,
    semantic_scores: dict[ContentKey, float] | None = None,
    strict_keyword: bool = True,
) -> dict[ContentKey, tuple[float, int, list[int]]]:
    scores: dict[ContentKey, float] = {}
    passages: Ranking = {}
    kw_weight = 1.0 if strict_keyword else 0.78
    for rank, (key, (file_id, chunk_ids)) in enumerate(keyword.items(), 1):
        scores[key] = scores.get(key, 0.0) + kw_weight / (_RRF_K + rank)
        passages[key] = (file_id, list(chunk_ids))
    for rank, (key, (file_id, chunk_ids)) in enumerate(semantic.items(), 1):
        cosine = (semantic_scores or {}).get(key, MIN_COSINE)
        strength = 0.65 + 0.70 * max(0.0, min(1.0, (cosine - 0.48) / 0.32))
        scores[key] = scores.get(key, 0.0) + strength / (_RRF_K + rank)
        representative, current = passages.setdefault(key, (file_id, []))
        if representative == file_id:
            current.extend(chunk_ids)
        elif not current and chunk_ids:
            passages[key] = file_id, list(chunk_ids)
    return {
        key: (scores[key], passages[key][0], passages[key][1])
        for key in sorted(scores, key=lambda key: (-scores[key], passages[key][0]))
    }


def _lexical_boost(
    query: str,
    atomic_terms: tuple[str, ...],
    file: FileRecord,
    passages: tuple[Passage, ...],
) -> tuple[float, float]:
    folded_query = query.casefold()
    name_folded = file.name.casefold()
    body_folded = "\n".join(passage.text for passage in passages).casefold()
    combined = f"{name_folded}\n{body_folded}"
    meaningful = tuple(term for term in atomic_terms if len(term) >= 2)
    coverage = (
        sum(1 for term in meaningful if term in combined) / len(meaningful) if meaningful else 0.0
    )
    boost = 0.0022 * coverage
    if len(folded_query) >= 2:
        if folded_query in name_folded:
            boost += 0.003
        elif folded_query in body_folded:
            boost += 0.0018
    return boost, coverage


class Search:
    def __init__(self, library: Library) -> None:
        self.library = library
        self.store = library.store
        self.semantic = SemanticIndex(library.paths.model, self.store)

    def _count_copies(self, hits: list[SearchHit], scope: SearchScope) -> tuple[SearchHit, ...]:
        hashes = {sha256 for hit in hits if (sha256 := _content_hash(hit.file))}
        counts = self.store.copy_counts(hashes, scope)
        return tuple(
            replace(hit, copies=counts.get(_content_hash(hit.file) or "", 1)) for hit in hits
        )

    def find(
        self,
        query: str,
        mode: SearchMode = "hybrid",
        scope: SearchScope = SearchScope(),
        *,
        limit: int = 30,
        passages_per_file: int = 1,
        wait_for_vectors: bool = True,
        cancelled: Callable[[], bool] = _continue,
    ) -> SearchResult:
        query = query.strip()[:MAX_QUERY_CHARS]
        if not query or cancelled():
            return SearchResult((), mode)
        if mode == "filename":
            ids = self.store.filename_ranks(query, scope, max(120, limit * 4))
            records = self.store.files_by_id(set(ids))
            hits = []
            for file_id in ids:
                file = records.get(file_id)
                if file is not None and self.library.catalog_current(file):
                    hits.append(SearchHit(file, ()))
                    if len(hits) >= limit:
                        break
            return SearchResult(tuple(hits), mode)

        notice = ""
        semantic_rows: list[tuple[int, int, float]] = []
        if mode != "keyword":
            try:
                min_cosine = HYBRID_MIN_COSINE if mode == "hybrid" else MIN_COSINE
                semantic_rows = self.semantic.rank_scored(
                    query, scope, cancelled, populate=wait_for_vectors, min_cosine=min_cosine
                )
            except ModelError as error:
                mode = "keyword"
                notice = f"语义检索未启用。{error}"
                if self.store.fts5_available:
                    notice += "已使用关键词检索。"
        if not self.store.fts5_available and mode != "semantic":
            notice += "当前 SQLite 缺少 FTS5，关键词检索不可用。"
            if mode == "hybrid":
                mode = "semantic"
        keyword_rows = []
        strict_keyword = True
        image_ids = []
        if mode != "semantic":
            terms = significant_terms(query)
            keyword_rows = self.store.keyword_ranks(" AND ".join(terms), scope)
            if not keyword_rows and len(terms) >= 3:
                strict_keyword = False
                keyword_rows = self.store.keyword_ranks(" OR ".join(terms), scope, terms=terms)
            image_ids = self.store.image_label_ranks(terms, scope)
        catalog_ids = []
        if mode != "semantic" and not scope.content_only:
            terms = catalog_terms(query).split()[:24]
            catalog_ids = self.store.catalog_ranks(" AND ".join(terms), scope)

        file_ids = {file_id for file_id, _ in keyword_rows}
        file_ids.update(file_id for file_id, _, _ in semantic_rows)
        file_ids.update(catalog_ids)
        file_ids.update(image_ids)
        files = self.store.files_by_id(file_ids)
        current: dict[int, bool] = {}
        rank_limit = max(150, limit * 4)

        def group(rows: list[tuple[int, int]]) -> Ranking:
            results: Ranking = {}
            for file_id, chunk_id in rows:
                if cancelled():
                    break
                file = files.get(file_id)
                if file is None:
                    continue
                key = _content_hash(file) or file_id
                if len(results) >= rank_limit and key not in results:
                    continue
                if file_id not in current:
                    current[file_id] = self.library.metadata_current(file)
                if current[file_id]:
                    representative, passages = results.setdefault(key, (file_id, []))
                    if file_id == representative and len(passages) < passages_per_file:
                        passages.append(chunk_id)
            return results

        keyword = group(keyword_rows)
        semantic_scores: dict[ContentKey, float] = {}
        semantic_pairs: list[tuple[int, int]] = []
        for file_id, chunk_id, cosine in semantic_rows:
            file = files.get(file_id)
            if file is None:
                continue
            key = _content_hash(file) or file_id
            if cosine > semantic_scores.get(key, -1.0):
                semantic_scores[key] = cosine
            semantic_pairs.append((file_id, chunk_id))
        semantic = group(semantic_pairs)

        catalog: Ranking = {}
        for file_id in catalog_ids:
            file = files.get(file_id)
            if file is not None and self.library.catalog_current(file):
                key = _content_hash(file) or file_id
                catalog.setdefault(key, keyword.get(key, (file_id, [])))
        keyword = {**catalog, **keyword}
        for file_id in image_ids:
            file = files.get(file_id)
            if file is not None and self.library.metadata_current(file):
                key = _content_hash(file) or file_id
                if key not in keyword:
                    catalog[key] = keyword[key] = (file_id, [])

        if mode == "hybrid":
            fused = _fuse(
                keyword,
                semantic,
                semantic_scores=semantic_scores,
                strict_keyword=strict_keyword,
            )
            rerank_pool = list(fused.items())[: max(48, limit * 2)]
            pool_chunk_ids = [
                chunk_id
                for _, (_, _, chunk_ids) in rerank_pool
                for chunk_id in dict.fromkeys(chunk_ids[:passages_per_file])
            ]
            passages_map = self.store.passages(pool_chunk_ids)
            raw_terms = tuple(
                term.casefold()
                for term in highlight_terms(query, segment=True)
                if term.casefold() != query.casefold() or " " not in query
            )[:16]
            reranked: list[tuple[float, int, ContentKey, tuple[Passage, ...]]] = []
            for key, (base_score, file_id, chunk_ids) in rerank_pool:
                unique_chunks = list(dict.fromkeys(chunk_ids))[:passages_per_file]
                found = tuple(
                    passages_map[chunk_id] for chunk_id in unique_chunks if chunk_id in passages_map
                )
                if not found and key not in catalog:
                    continue
                boost, coverage = _lexical_boost(query, raw_terms, files[file_id], found)
                # Reject borderline semantic-only candidates lacking lexical evidence.
                if (
                    key not in keyword
                    and semantic_scores.get(key, 0.0) < MIN_COSINE
                    and coverage < 0.34
                ):
                    continue
                reranked.append((base_score + boost, file_id, key, found))
            reranked.sort(key=lambda item: (-item[0], item[1]))
            hits = [SearchHit(files[file_id], found) for _, file_id, _, found in reranked[:limit]]
        else:
            ranked = keyword if mode == "keyword" else semantic
            selected = [
                (key, (file_id, list(dict.fromkeys(chunk_ids))[:passages_per_file]))
                for key, (file_id, chunk_ids) in list(ranked.items())[:limit]
            ]
            passages_map = self.store.passages(
                [chunk_id for _, (_, chunk_ids) in selected for chunk_id in chunk_ids]
            )
            hits = []
            for key, (file_id, chunk_ids) in selected:
                found = tuple(
                    passages_map[chunk_id] for chunk_id in chunk_ids if chunk_id in passages_map
                )
                if found or key in catalog:
                    hits.append(SearchHit(files[file_id], found))

        if not all(current.values()):
            notice += "部分文件已变更或无法访问，请刷新索引。"
        return SearchResult(self._count_copies(hits, scope), mode, notice)
