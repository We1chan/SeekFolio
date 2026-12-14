"""Opt-in weight installation and local BGE inference with ONNX Runtime."""

from __future__ import annotations

import heapq
import logging
import os
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import islice
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from seekfolio.model_files import ModelError, install_model_file, verified_bytes
from seekfolio.storage import FileRecord, LocalStore, SearchScope
from seekfolio.text_index import MAX_MODEL_TOKENS, bge_tokenizer

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

MODEL_ID = "BAAI/bge-small-zh-v1.5"
MODEL_URL = (
    "https://huggingface.co/Xenova/bge-small-zh-v1.5/resolve/"
    "75c43b069aac4d136ba6bc1122f995fedcfd2781/onnx/model.onnx?download=true"
)
MODEL_SHA256 = "69a0b846f4f116b5e6aabf9546ea6754d02264f3211a13a1bd69b31b8040749a"
MODEL_BYTES = 94_851_877
LEGACY_FINGERPRINT = f"{MODEL_ID}:{MODEL_SHA256}:cls-f32-v1"
FINGERPRINT = f"{MODEL_ID}:{MODEL_SHA256}:cls-f32-v2"
READ_FINGERPRINTS = (FINGERPRINT, LEGACY_FINGERPRINT)
DIMENSIONS = 512
RANK_BATCH = 2048
RANK_LIMIT = 3000
VECTOR_CACHE_BYTES = 640 * 1024 * 1024
MIN_COSINE = 0.53
HYBRID_MIN_COSINE = 0.48
CPU_PROVIDER = "CPUExecutionProvider"
GPU_PROVIDER = "DmlExecutionProvider"
_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
_DISABLED = "语义检索未启用"


@dataclass(frozen=True, slots=True)
class _VectorBlock:
    files: tuple[int, ...]
    chunks: tuple[int, ...]
    matrix: NDArray[np.float32]


def install_model(destination: Path) -> None:
    install_model_file(destination, MODEL_URL, MODEL_BYTES, MODEL_SHA256)


class BgeModel:
    def __init__(self, path: Path) -> None:
        import onnxruntime as ort

        model = verified_bytes(path, MODEL_BYTES, MODEL_SHA256)
        self._lock = Lock()
        if (
            GPU_PROVIDER in ort.get_available_providers()
            and os.environ.get("SEEKFOLIO_EMBED_DEVICE") != "cpu"
        ):
            try:
                self.session = self._session(model, gpu=True)
            except Exception:
                logging.getLogger(__name__).warning(
                    "DirectML initialization failed, using CPU", exc_info=True
                )
                self.session = self._session(model)
        else:
            self.session = self._session(model)
        self.input_names = {item.name for item in self.session.get_inputs()}
        self.uses_gpu = GPU_PROVIDER in self.session.get_providers()

    @staticmethod
    def _session(model: bytes, *, gpu: bool = False):
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = min(4, os.cpu_count() or 1)
        options.inter_op_num_threads = 1
        providers = [CPU_PROVIDER]
        if gpu:
            options.enable_mem_pattern = False
            options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            providers.insert(0, GPU_PROVIDER)
        return ort.InferenceSession(model, sess_options=options, providers=providers)

    def embed(self, texts: list[str]) -> NDArray[np.float32]:
        import numpy as np

        tokenizer = bge_tokenizer()
        inputs = []
        for encoding in tokenizer.encode_batch(texts):
            ids = encoding.ids
            if len(ids) > MAX_MODEL_TOKENS:
                ids = [*ids[: MAX_MODEL_TOKENS - 1], ids[-1]]
            inputs.append(ids)
        shape = (len(inputs), max(map(len, inputs)))
        input_ids = np.full(shape, tokenizer.token_to_id("[PAD]"), dtype=np.int64)
        mask = np.zeros(shape, dtype=np.int64)
        for index, ids in enumerate(inputs):
            input_ids[index, : len(ids)] = ids
            mask[index, : len(ids)] = 1
        feed = {"input_ids": input_ids, "attention_mask": mask}
        if "token_type_ids" in self.input_names:
            feed["token_type_ids"] = np.zeros(shape, dtype=np.int64)
        with self._lock:
            try:
                hidden = self.session.run(["last_hidden_state"], feed)[0]
            except Exception:
                if not self.uses_gpu:
                    raise
                logging.getLogger(__name__).warning(
                    "DirectML inference failed, using CPU", exc_info=True
                )
                self.session.set_providers([CPU_PROVIDER])
                hidden = self.session.run(["last_hidden_state"], feed)[0]
            self.uses_gpu = GPU_PROVIDER in self.session.get_providers()
        vectors = hidden[:, 0, :]
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        if (
            vectors.shape != (len(texts), DIMENSIONS)
            or not np.isfinite(norms).all()
            or np.any(norms == 0)
        ):
            raise ModelError("模型返回了无效向量。")
        return np.ascontiguousarray(vectors / norms, dtype="<f4")


class SemanticIndex:
    def __init__(self, path: Path, store: LocalStore, *, source_notice: str = "") -> None:
        self.path = path
        self.store = store
        self.model: BgeModel | None = None
        self.signature: tuple[int, int, int] | None = None
        self.error = ""
        self.source_notice = source_notice
        self._load_lock = Lock()
        self._vector_lock = Lock()
        self._vector_key: tuple[int, SearchScope] | None = None
        self._vectors: list[_VectorBlock] = []
        self._chunk_ids: set[int] = set()

    @property
    def status(self) -> str:
        if not self.path.is_file():
            return f"{_DISABLED} · 缺少本地 BGE 权重"
        if self.error:
            return f"{_DISABLED} · {self.error}"
        if self.model is None:
            status = "已找到本地 BGE 权重 · 检索时加载"
            return f"{status} · {self.source_notice}" if self.source_notice else status
        backend = "GPU (DirectML)" if self.uses_gpu else "CPU"
        status = f"已启用 · BGE Small · {backend}"
        return f"{status} · {self.source_notice}" if self.source_notice else status

    @property
    def uses_gpu(self) -> bool:
        model = self.model
        return model is not None and model.uses_gpu

    def _load(self) -> BgeModel:
        with self._load_lock:
            return self._load_if_needed()

    def _load_if_needed(self) -> BgeModel:
        try:
            info = self.path.stat()
        except OSError as error:
            self.model = None
            self.signature = None
            raise ModelError("缺少本地 BGE 权重。") from error
        signature = info.st_size, info.st_mtime_ns, info.st_ino
        if signature != self.signature:
            self.model = None
            self.error = ""
            self.signature = signature
        if self.model is None:
            try:
                self.model = BgeModel(self.path)
            except ModelError as error:
                self.error = str(error)
                raise
            except Exception as error:
                self.error = "本地模型加载失败。"
                raise ModelError(self.error) from error
        return self.model

    def rank(
        self,
        query: str,
        scope: SearchScope,
        cancelled: Callable[[], bool],
        *,
        populate: bool = True,
        passages_per_file: int = 1,
        current: Callable[[FileRecord], bool] | None = None,
        scores: dict[int, float] | None = None,
        content_keys: dict[int, str | int] | None = None,
        use_cache: bool = True,
        min_cosine: float = MIN_COSINE,
    ) -> list[tuple[int, int]]:
        return [
            (file_id, chunk_id)
            for file_id, chunk_id, _ in self.rank_scored(
                query,
                scope,
                cancelled,
                populate=populate,
                passages_per_file=passages_per_file,
                current=current,
                scores=scores,
                content_keys=content_keys,
                use_cache=use_cache,
                min_cosine=min_cosine,
            )
        ]

    def rank_scored(
        self,
        query: str,
        scope: SearchScope,
        cancelled: Callable[[], bool],
        *,
        populate: bool = True,
        passages_per_file: int = 1,
        current: Callable[[FileRecord], bool] | None = None,
        scores: dict[int, float] | None = None,
        content_keys: dict[int, str | int] | None = None,
        use_cache: bool = True,
        min_cosine: float = MIN_COSINE,
    ) -> list[tuple[int, int, float]]:
        model = self._load()
        import numpy as np

        if populate:
            while not cancelled() and self.populate_batch(scope):
                pass
        if cancelled():
            return []
        target = self._embed(model, [_QUERY_PREFIX + query])[0]

        # Keep the best current file per content hash, not the best raw chunks.
        # A large document or many identical copies must not exhaust the shortlist.
        best: dict[str | int, tuple[float, int, int]] = {}
        heap: list[tuple[float, int, str | int]] = []
        records: OrderedDict[int, FileRecord] = OrderedDict()

        @lru_cache(maxsize=4096)
        def is_current(file: FileRecord) -> bool:
            return current is None or current(file)

        read_blocks = self._vector_blocks if use_cache else self._read_vector_blocks
        with closing(read_blocks(scope, cancelled)) as blocks:
            for block in blocks:
                similarities = np.einsum("ij,j->i", block.matrix, target)
                selected = np.flatnonzero(similarities >= min_cosine)
                if current is not None:
                    missing = {block.files[i] for i in selected if block.files[i] not in records}
                    records.update(self.store.files_by_id(missing))
                for i in selected:
                    file_id, chunk_id = block.files[i], block.chunks[i]
                    file = records.get(file_id) if current is not None else None
                    if current is not None and file is None:
                        continue
                    key = file.sha256 if file and file.size and file.sha256 else file_id
                    order = (float(similarities[i]), -chunk_id)
                    previous = best.get(key)
                    if previous is not None and order <= previous[:2]:
                        continue
                    while heap and best.get(heap[0][2], ())[:2] != heap[0][:2]:
                        heapq.heappop(heap)
                    if previous is None and len(best) >= RANK_LIMIT and order <= heap[0][:2]:
                        continue
                    if file is not None and not is_current(file):
                        continue
                    if previous is None and len(best) >= RANK_LIMIT:
                        del best[heapq.heappop(heap)[2]]
                    best[key] = (*order, file_id)
                    heapq.heappush(heap, (*order, key))
                    if len(heap) > max(2 * RANK_LIMIT, 16):
                        heap = [(score, chunk, key) for key, (score, chunk, _) in best.items()]
                        heapq.heapify(heap)
                while len(records) > 4096:
                    records.popitem(last=False)

        rows = [(score, -chunk, file_id) for score, chunk, file_id in best.values()]
        if passages_per_file > 1 and rows and not cancelled():
            selected_files = {file_id for _, _, file_id in rows}
            passages: dict[int, list[tuple[float, int]]] = {
                file_id: [] for file_id in selected_files
            }
            second_scope = (
                replace(scope, file_ids=tuple(selected_files))
                if not use_cache and scope.content_hash is not None
                else scope
            )
            with closing(read_blocks(second_scope, cancelled)) as blocks:
                for block in blocks:
                    indices = [
                        i for i, file_id in enumerate(block.files) if file_id in selected_files
                    ]
                    if not indices:
                        continue
                    similarities = np.einsum("ij,j->i", block.matrix[indices], target)
                    for i, score in zip(indices, similarities, strict=True):
                        if score < min_cosine:
                            continue
                        values = passages[block.files[i]]
                        candidate = (float(score), -block.chunks[i])
                        if len(values) < passages_per_file:
                            heapq.heappush(values, candidate)
                        elif candidate > values[0]:
                            heapq.heapreplace(values, candidate)
            # A file can be removed from the index between the two passes.
            # Retain its first candidate so the caller can find a live copy.
            for score, chunk, file_id in best.values():
                if not passages[file_id]:
                    passages[file_id].append((score, chunk))
            rows = [
                (score, -chunk, file_id)
                for file_id, values in passages.items()
                for score, chunk in values
            ]
        self.error = ""
        if cancelled():
            return []
        ordered = sorted(rows, key=lambda row: (-row[0], row[1]))
        if scores is not None:
            scores.update((chunk_id, score) for score, chunk_id, _ in ordered)
        if content_keys is not None:
            content_keys.update((file_id, key) for key, (_, _, file_id) in best.items())
        return [(file_id, chunk_id, score) for score, chunk_id, file_id in ordered]

    def _vector_blocks(
        self, scope: SearchScope, cancelled: Callable[[], bool]
    ) -> Iterator[_VectorBlock]:
        with self._vector_lock:
            key = (self.store.vector_revision, scope)
            if (
                self._vector_key is not None
                and self._vector_key[1] == scope
                and self._vector_key != key
            ):
                revision, updates = self.store.vector_updates_since(self._vector_key[0])
                if updates is not None and updates.isdisjoint(self._chunk_ids):
                    with closing(
                        self._read_vector_blocks(scope, cancelled, chunk_ids=sorted(updates))
                    ) as rows:
                        blocks = list(rows) if updates else []
                    if cancelled():
                        return
                    total = sum(block.matrix.nbytes for block in (*self._vectors, *blocks))
                    if total <= VECTOR_CACHE_BYTES and self.store.vector_revision == revision:
                        self._vectors.extend(blocks)
                        self._chunk_ids.update(
                            chunk_id for block in blocks for chunk_id in block.chunks
                        )
                        self._vector_key = (revision, scope)
                        key = self._vector_key
            if self._vector_key == key:
                for block in self._vectors:
                    if cancelled():
                        return
                    yield block
                return
            self._vector_key = None
            self._vectors.clear()
            self._chunk_ids.clear()
            total = 0
            with closing(self._read_vector_blocks(scope, cancelled)) as blocks:
                for block in blocks:
                    total += block.matrix.nbytes
                    if total <= VECTOR_CACHE_BYTES:
                        self._vectors.append(block)
                    elif self._vectors:
                        self._vectors.clear()
                    yield block
            if (
                not cancelled()
                and self.store.vector_revision == key[0]
                and total <= VECTOR_CACHE_BYTES
            ):
                self._vector_key = key
                self._chunk_ids.update(
                    chunk_id for block in self._vectors for chunk_id in block.chunks
                )
            else:
                self._vectors.clear()

    def _read_vector_blocks(
        self,
        scope: SearchScope,
        cancelled: Callable[[], bool],
        *,
        chunk_ids: list[int] | None = None,
    ) -> Iterator[_VectorBlock]:
        import numpy as np

        if scope.content_hash is not None:
            vectors = self.store.embeddings(
                READ_FINGERPRINTS, scope, chunk_ids=chunk_ids, cancelled=cancelled
            )
        else:
            vectors = self.store.embeddings(READ_FINGERPRINTS, scope, chunk_ids=chunk_ids)
        with closing(vectors) as rows:
            while not cancelled() and (batch := list(islice(rows, RANK_BATCH))):
                files, chunks, vectors = zip(*batch, strict=True)
                matrix = np.frombuffer(b"".join(vectors), dtype="<f4").reshape(-1, DIMENSIONS)
                yield _VectorBlock(files, chunks, matrix)

    def populate_batch(
        self,
        scope: SearchScope = SearchScope(content_only=True),
        *,
        batches: int = 1,
        cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        if cancelled is not None and cancelled():
            return False
        model = self._load()
        batch_size = 32 if model.uses_gpu else 16
        pending = self.store.embedding_inputs(FINGERPRINT, scope, limit=batch_size * batches)
        reusable = self.store.reusable_vectors(FINGERPRINT, [chunk_id for chunk_id, _ in pending])
        computed = {text: reusable[chunk_id] for chunk_id, text in pending if chunk_id in reusable}
        encoded = []
        for start in range(0, len(pending), batch_size):
            if cancelled is not None and cancelled():
                break
            batch = pending[start : start + batch_size]
            missing = list(dict.fromkeys(text for _, text in batch if text not in computed))
            if missing:
                vectors = self._embed(model, missing)
                computed.update(zip(missing, (vector.tobytes() for vector in vectors), strict=True))
            encoded.extend((computed[text], chunk_id) for chunk_id, text in batch)
        if encoded:
            self.store.set_embeddings(FINGERPRINT, encoded)
        return bool(encoded)

    def _embed(self, model: BgeModel, texts: list[str]) -> NDArray[np.float32]:
        try:
            return model.embed(texts)
        except Exception as error:
            self.error = "本地模型推理失败。"
            raise ModelError(self.error) from error
