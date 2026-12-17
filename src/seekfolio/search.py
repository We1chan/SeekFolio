"""Rank files using BM25, cosine similarity, or reciprocal rank fusion."""

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Literal

from seekfolio import _core
from seekfolio import embeddings as embeddings_module
from seekfolio.embeddings import HYBRID_MIN_COSINE, MIN_COSINE, ModelError, SemanticIndex
from seekfolio.library import Library, _continue
from seekfolio.neural import Encoder
from seekfolio.storage import FileRecord, Passage, SearchScope
from seekfolio.text_index import catalog_terms, highlight_terms, significant_terms

SearchMode = Literal["keyword", "semantic", "hybrid", "filename", "visual"]
MAX_QUERY_CHARS = 1_500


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
    has_more: bool = False
    within_file: bool = False


def _content_hash(file: FileRecord) -> str | None:
    return file.sha256 if file.size else None


class Search:
    def __init__(self, library: Library) -> None:
        self.library = library
        self.store = library.store
        self.use_reranker = False
        self.visual = Encoder(library.paths.local_model.parent, "clip")
        self.reranker = Encoder(library.paths.local_model.parent, "reranker")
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

    def find_in_file(self, query: str, scope: SearchScope, limit: int, cancelled=_continue):
        ids = self.store.matching_chunks(scope, query[:MAX_QUERY_CHARS], limit)
        passages = self.store.passages(ids)
        found = [passages[cid] for cid in ids if cid in passages]
        if not found or cancelled() or not self.library.content_current(found[0].file):
            return SearchResult((), "keyword", within_file=True)
        return SearchResult(
            tuple(SearchHit(p.file, (p,)) for p in found), "keyword", within_file=True
        )

    def find(
        self,
        query: str,
        mode: SearchMode = "hybrid",
        scope: SearchScope = SearchScope(),
        *,
        limit: int = 30,
        sort: int = 0,
        passages_per_file: int = 1,
        wait_for_vectors: bool = True,
        cancelled: Callable[[], bool] = _continue,
    ) -> SearchResult:
        query = query.strip()[:MAX_QUERY_CHARS]
        if not query or limit <= 0 or cancelled():
            return SearchResult((), mode)
        if mode == "visual" and not scope.content_only:
            if not self.visual.installed():
                return SearchResult((), mode, "请先安装中文 CLIP 图文模型。")
            try:
                matches = self.visual.query_images(self.library, query, scope, limit, cancelled)
                return SearchResult(
                    tuple(SearchHit(file, ()) for file in matches),
                    mode,
                    "按画面相似度推荐，图片索引由后台补建。",
                )
            except ModelError as exc:
                return SearchResult((), mode, str(exc))
        if mode == "filename":
            ids = self.store.filename_ranks(query, scope, max(120, limit * 4), sort)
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

        rank_limit = max(6000 if sort else 150, limit * 4)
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

        def rank_keywords(terms, current):
            def match(expression, **options):
                if cancelled():
                    return []
                return self.store.keyword_ranks(
                    expression,
                    scope,
                    budget=rank_limit,
                    passages_per_file=passages_per_file,
                    current=current,
                    cancelled=cancelled,
                    **options,
                )

            rows = match(" AND ".join(terms))
            # Jieba can join a character to the preceding word in a longer sentence.
            # Anchor on the other tokens, then require the literal phrase inside this chunk.
            if not rows and len(terms) >= 2 and re.fullmatch(r"[\u3400-\u9fff]{3,32}", query):
                anchors = [t for t in terms if len(bytes.fromhex(t[1:]).decode()) >= 2]
                if anchors and len(anchors) < len(terms):
                    rows = match(" AND ".join(anchors), phrase=query)
            if not rows and len(terms) >= 3:
                return match(" OR ".join(terms), terms=terms), False
            return rows, True

        keyword_rows = []
        image_ids = []
        keyword_terms: tuple[str, ...] = ()
        strict_keyword = True
        if mode != "semantic":
            keyword_terms = significant_terms(query)
            keyword_rows, strict_keyword = rank_keywords(keyword_terms, metadata_current)
            if cancelled():
                return SearchResult((), mode, notice)
            image_ids = self.store.image_label_ranks(keyword_terms, scope)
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

        if cancelled():
            return SearchResult((), mode)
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
            keyword_rows, strict_keyword = rank_keywords(keyword_terms, final_current)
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

        def stream(rows, *, catalog=False):
            keys = set()
            for file_id, chunk_id, cosine in rows:
                if cancelled():
                    return
                file = files.get(file_id)
                if file is None:
                    continue
                key = _content_hash(file) or str(file_id)
                if len(keys) >= rank_limit and key not in keys:
                    continue
                if catalog:
                    if not self.library.catalog_current(file):
                        continue
                elif not final_current(file):
                    continue
                keys.add(key)
                yield key, file_id, chunk_id, cosine

        lexical = list(stream(((i, 0, 0.0) for i in catalog_ids), catalog=True))
        lexical.extend(stream((i, c, 0.0) for i, c in keyword_rows))
        lexical.extend(stream((i, 0, 0.0) for i in image_ids))
        fused = _core.fuse(
            lexical,
            list(stream((i, c, semantic_scores.get(c, MIN_COSINE)) for i, c in semantic_rows)),
            strict_keyword,
            passages_per_file,
            MIN_COSINE,
        )
        if sort == 1:
            fused.sort(key=lambda r: (files[r[0]].name.casefold(), r[0]))
        elif sort == 2:
            fused.sort(key=lambda r: (-(files[r[0]].modified_ns or 0), r[0]))
        pool = max(48, limit * 2) if mode == "hybrid" else limit
        hits = []
        for start in range(0, max(len(fused), 1), pool):
            if cancelled():
                return SearchResult((), mode)
            group = fused[start : start + pool]
            passages_map = self.store.passages(
                [chunk for _, chunks, *_ in group for chunk in chunks]
            )
            if cancelled():
                return SearchResult((), mode, notice)
            candidates = {}
            scores = []
            for file_id, chunks, score, catalog, borderline in group:
                found = tuple(
                    passages_map[c]
                    for c in chunks
                    if c in passages_map and passages_map[c].file.id == file_id
                )
                if not found and not catalog:
                    continue
                candidates[file_id] = SearchHit(files[file_id], found)
                if mode == "hybrid":
                    scores.append(
                        (
                            file_id,
                            score,
                            borderline,
                            files[file_id].name.casefold(),
                            "\n".join(p.text for p in found).casefold(),
                        )
                    )
            if mode == "hybrid":
                terms = [
                    term.casefold()
                    for term in highlight_terms(query, segment=True)
                    if term.casefold() != query.casefold() or " " not in query
                ][:16]
                order = _core.rerank(query.casefold(), terms, scores)
                if sort:
                    accepted = set(order)
                    order = [fid for fid in candidates if fid in accepted]
                hits.extend(candidates[fid] for fid in order)
            else:
                hits.extend(candidates.values())
            if len(hits) >= limit:
                break
        if mode == "hybrid" and not sort and self.use_reranker and self.reranker.installed():
            try:
                hits = self.reranker.rerank(query, hits, cancelled)
            except ModelError as exc:
                notice += str(exc) + "已使用原混合排序。"
        hits = hits[:limit]
        if cancelled():
            return SearchResult((), mode, notice)
        if stale:
            notice += "部分文件已变更或无法访问，请刷新索引。"
        counted = self._count_copies(hits, scope)
        return SearchResult(() if cancelled() else counted, mode, notice)
