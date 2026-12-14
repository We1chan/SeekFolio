"""Rank files using BM25, cosine similarity, or reciprocal rank fusion."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Literal

from seekfolio import embeddings as embeddings_module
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
        paths = library.paths
        model, notice, valid = paths.model_selection()
        self.semantic = SemanticIndex(model, self.store, source_notice=notice)
        if valid is False and notice:
            self.semantic.error = notice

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
            if cancelled():
                return SearchResult((), mode)
            records = self.store.files_by_id(set(ids))
            if cancelled():
                return SearchResult((), mode)
            hits = []
            for file_id in ids:
                if cancelled():
                    return SearchResult((), mode)
                file = records.get(file_id)
                if file is not None and self.library.catalog_current(file):
                    hits.append(SearchHit(file, ()))
                    if len(hits) >= limit:
                        break
            return SearchResult(() if cancelled() else tuple(hits), mode)

        stale = False

        @lru_cache(maxsize=4096)
        def metadata_current(file: FileRecord) -> bool:
            nonlocal stale
            valid = self.library.metadata_current(file)
            stale |= not valid
            return valid

        rank_limit = max(150, limit * 4)
        notice = ""
        semantic_rows = []
        semantic_scores: dict[int, float] = {}
        semantic_keys: dict[int, str | int] = {}
        if mode != "keyword":
            try:
                semantic_rows = self.semantic.rank(
                    query,
                    scope,
                    cancelled,
                    populate=wait_for_vectors,
                    passages_per_file=passages_per_file,
                    current=metadata_current,
                    scores=semantic_scores,
                    content_keys=semantic_keys,
                    min_cosine=HYBRID_MIN_COSINE if mode == "hybrid" else MIN_COSINE,
                )
            except ModelError as error:
                mode = "keyword"
                notice = f"语义检索未启用。{error}"
                if self.store.fts5_available:
                    notice += "已使用关键词检索。"
            if cancelled():
                return SearchResult((), mode, notice)
        if not self.store.fts5_available and mode != "semantic":
            notice += "当前 SQLite 缺少 FTS5，关键词检索不可用。"
            if mode == "hybrid":
                mode = "semantic"
        keyword_rows = []
        image_ids = []
        keyword_terms: tuple[str, ...] = ()
        keyword_query = ""
        strict_keyword = True
        if mode != "semantic":
            terms = significant_terms(query)
            keyword_terms = terms
            keyword_query = " AND ".join(terms)
            if cancelled():
                return SearchResult((), mode, notice)
            keyword_rows = self.store.keyword_ranks(
                keyword_query,
                scope,
                budget=rank_limit,
                passages_per_file=passages_per_file,
                current=metadata_current,
                cancelled=cancelled,
            )
            if cancelled():
                return SearchResult((), mode, notice)
            if not keyword_rows and len(terms) >= 3:
                strict_keyword = False
                keyword_rows = self.store.keyword_ranks(
                    " OR ".join(terms),
                    scope,
                    budget=rank_limit,
                    terms=terms,
                    passages_per_file=passages_per_file,
                    current=metadata_current,
                    cancelled=cancelled,
                )
                if cancelled():
                    return SearchResult((), mode, notice)
            image_ids = self.store.image_label_ranks(terms, scope)
            if cancelled():
                return SearchResult((), mode, notice)
        catalog_ids = []
        if mode != "semantic" and not scope.content_only:
            terms = catalog_terms(query).split()[:24]
            if cancelled():
                return SearchResult((), mode, notice)
            catalog_ids = self.store.catalog_ranks(" AND ".join(terms), scope)
            if cancelled():
                return SearchResult((), mode, notice)

        file_ids = {file_id for file_id, _ in keyword_rows}
        file_ids.update(file_id for file_id, _ in semantic_rows)
        file_ids.update(catalog_ids)
        file_ids.update(image_ids)
        files = self.store.files_by_id(file_ids)
        if cancelled():
            return SearchResult((), mode, notice)

        @lru_cache(maxsize=4096)
        def final_current(file: FileRecord) -> bool:
            nonlocal stale
            valid = self.library.metadata_current(file)
            stale |= not valid
            return valid

        chunk_ids = {chunk_id for _, chunk_id in (*keyword_rows, *semantic_rows)}
        owners = self.store.valid_chunk_owners(chunk_ids, scope, cancelled) if chunk_ids else {}
        if cancelled():
            return SearchResult((), mode, notice)
        if any(
            owners.get(chunk_id) != file_id
            or (file := files.get(file_id)) is None
            or not final_current(file)
            for file_id, chunk_id in keyword_rows
        ):
            # Rebuild only when a shortlisted chunk/file became stale. Reusing the
            # original query and scope preserves BM25 order and duplicate grouping.
            stale = True
            final_current.cache_clear()
            keyword_rows = self.store.keyword_ranks(
                keyword_query,
                scope,
                budget=rank_limit,
                passages_per_file=passages_per_file,
                current=final_current,
                cancelled=cancelled,
            )
            if cancelled():
                return SearchResult((), mode, notice)
            strict_keyword = True
            if not keyword_rows and len(keyword_terms) >= 3:
                strict_keyword = False
                keyword_rows = self.store.keyword_ranks(
                    " OR ".join(keyword_terms),
                    scope,
                    budget=rank_limit,
                    terms=keyword_terms,
                    passages_per_file=passages_per_file,
                    current=final_current,
                    cancelled=cancelled,
                )
                if cancelled():
                    return SearchResult((), mode, notice)
            files.update(self.store.files_by_id({file_id for file_id, _ in keyword_rows}))
            final_current.cache_clear()

        # The candidate may have changed after the initial ranking check. Only
        # then rescore copies of the same content in the original search scope.
        verified_semantic = []
        retried: set[str] = set()
        initial_best: dict[int, float] = {}
        for file_id, chunk_id in semantic_rows:
            if chunk_id in semantic_scores:
                initial_best[file_id] = max(
                    initial_best.get(file_id, float("-inf")), semantic_scores[chunk_id]
                )
        saturated = len(initial_best) >= embeddings_module.RANK_LIMIT
        cutoff = min(initial_best.values()) if saturated else float("-inf")
        needs_refill = False
        for file_id, chunk_id in semantic_rows:
            if cancelled():
                return SearchResult((), mode, notice)
            file = files.get(file_id)
            original_key = semantic_keys.get(file_id)
            if (
                file is not None
                and (original_key is None or original_key == (_content_hash(file) or file_id))
                and owners.get(chunk_id) == file_id
                and final_current(file)
            ):
                verified_semantic.append((file_id, chunk_id))
                continue
            stale = True
            content_hash = (
                original_key if original_key is not None else _content_hash(file) if file else None
            )
            if not isinstance(content_hash, str):
                needs_refill |= saturated
                continue
            if content_hash in retried:
                continue
            retried.add(content_hash)
            try:
                replacement = self.semantic.rank(
                    query,
                    replace(scope, content_hash=content_hash),
                    cancelled,
                    populate=False,
                    passages_per_file=passages_per_file,
                    current=self.library.metadata_current,
                    scores=semantic_scores,
                    use_cache=False,
                    min_cosine=HYBRID_MIN_COSINE if mode == "hybrid" else MIN_COSINE,
                )
            except ModelError:
                needs_refill |= saturated
                continue
            if cancelled():
                return SearchResult((), mode, notice)
            files.update(self.store.files_by_id({file_id for file_id, _ in replacement}))
            live_scores = []
            for replacement_id, replacement_chunk in replacement:
                candidate = files.get(replacement_id)
                if candidate is not None and final_current(candidate):
                    verified_semantic.append((replacement_id, replacement_chunk))
                    live_scores.append(semantic_scores[replacement_chunk])
            if saturated and (not live_scores or max(live_scores) <= cutoff):
                needs_refill = True
        if needs_refill and not cancelled():
            refreshed_scores: dict[int, float] = {}
            try:
                refreshed = self.semantic.rank(
                    query,
                    scope,
                    cancelled,
                    populate=False,
                    passages_per_file=passages_per_file,
                    current=final_current,
                    scores=refreshed_scores,
                    min_cosine=HYBRID_MIN_COSINE if mode == "hybrid" else MIN_COSINE,
                )
            except ModelError:
                refreshed = None
            if cancelled():
                return SearchResult((), mode, notice)
            if refreshed is not None:
                files.update(self.store.files_by_id({file_id for file_id, _ in refreshed}))
                final_current.cache_clear()
                verified_semantic = [
                    (file_id, chunk_id)
                    for file_id, chunk_id in refreshed
                    if (file := files.get(file_id)) is not None and final_current(file)
                ]
                semantic_scores = refreshed_scores
        semantic_rows = sorted(
            verified_semantic, key=lambda row: (-semantic_scores.get(row[1], float("-inf")), row[1])
        )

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
                if final_current(file):
                    representative, passages = results.setdefault(key, (file_id, []))
                    if file_id == representative and len(passages) < passages_per_file:
                        passages.append(chunk_id)
            return results

        keyword = group(keyword_rows)
        if cancelled():
            return SearchResult((), mode, notice)
        semantic = group(semantic_rows)
        if cancelled():
            return SearchResult((), mode, notice)
        catalog: Ranking = {}
        for file_id in catalog_ids:
            if cancelled():
                return SearchResult((), mode, notice)
            file = files.get(file_id)
            if file is not None and self.library.catalog_current(file):
                key = _content_hash(file) or file_id
                catalog.setdefault(key, keyword.get(key, (file_id, [])))
        keyword = {**catalog, **keyword}
        for file_id in image_ids:
            if cancelled():
                return SearchResult((), mode, notice)
            file = files.get(file_id)
            if file is not None and final_current(file):
                key = _content_hash(file) or file_id
                if key not in keyword:
                    catalog[key] = keyword[key] = (file_id, [])
        if mode == "hybrid":
            group_scores: dict[ContentKey, float] = {}
            for file_id, chunk_id in semantic_rows:
                file = files.get(file_id)
                if file is not None and chunk_id in semantic_scores:
                    key = _content_hash(file) or file_id
                    group_scores[key] = max(group_scores.get(key, -1.0), semantic_scores[chunk_id])
            fused = _fuse(
                keyword, semantic, semantic_scores=group_scores, strict_keyword=strict_keyword
            )
            rerank_pool = list(fused.items())[: max(48, limit * 2)]
            pool_chunk_ids = [
                chunk_id
                for _, (_, _, chunks) in rerank_pool
                for chunk_id in dict.fromkeys(chunks[:passages_per_file])
            ]
            passages = self.store.passages(pool_chunk_ids)
            if cancelled():
                return SearchResult((), mode, notice)
            raw_terms = tuple(
                term.casefold()
                for term in highlight_terms(query, segment=True)
                if term.casefold() != query.casefold() or " " not in query
            )[:16]
            reranked: list[tuple[float, int, ContentKey, tuple[Passage, ...]]] = []
            for key, (base_score, file_id, chunk_ids) in rerank_pool:
                if cancelled():
                    return SearchResult((), mode, notice)
                unique_chunks = list(dict.fromkeys(chunk_ids))[:passages_per_file]
                found = tuple(
                    passages[chunk_id] for chunk_id in unique_chunks if chunk_id in passages
                )
                if not found and key not in catalog:
                    continue
                boost, coverage = _lexical_boost(query, raw_terms, files[file_id], found)
                if (
                    key not in keyword
                    and group_scores.get(key, 0.0) < MIN_COSINE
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
            if cancelled():
                return SearchResult((), mode, notice)
            passages = self.store.passages(
                [chunk_id for _, (_, chunk_ids) in selected for chunk_id in chunk_ids]
            )
            if cancelled():
                return SearchResult((), mode, notice)
            hits = []
            for key, (file_id, chunk_ids) in selected:
                if cancelled():
                    return SearchResult((), mode, notice)
                found = tuple(passages[chunk_id] for chunk_id in chunk_ids if chunk_id in passages)
                if found or key in catalog:
                    hits.append(SearchHit(files[file_id], found))
        if stale:
            notice += "部分文件已变更或无法访问，请刷新索引。"
        counted = self._count_copies(hits, scope)
        return SearchResult(() if cancelled() else counted, mode, notice)
