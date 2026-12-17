"""Opt-in weight installation and local BGE inference with ONNX Runtime."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from contextlib import closing
from itertools import islice
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from seekfolio._core import VectorIndex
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
        self._index: VectorIndex | None = None
        self._revision = -1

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
        if populate:
            while not cancelled() and self.populate_batch(scope, cancelled=cancelled):
                pass
        if cancelled():
            return []
        target = self._embed(model, [_QUERY_PREFIX + query])[0]
        try:
            with self._vector_lock:
                broad = (
                    use_cache
                    and scope.file_ids is None
                    and scope.content_hash is None
                    and (
                        self._index is not None
                        or scope in (SearchScope(), SearchScope(content_only=True))
                    )
                )
                index = self._load_index(
                    SearchScope() if broad else scope, cancelled, use_cache=use_cache
                )
                if index is None or cancelled():
                    return []
                # Apply the allowlist before top-k selection even for a hot index.
                allowed = self.store.scoped_ids(scope) if broad and scope != SearchScope() else None
                rows = index.rank_files(
                    target.tolist(), min_cosine, passages_per_file, cancelled, allowed
                )
        except (OSError, ValueError) as exc:
            raise ModelError("本地向量缓存无法读取，请检查磁盘空间或重建索引。") from exc
        self.error = ""
        # Rust returns the best passages per file in score order. Collapse
        # identical copies only after checking that the representative is live.
        winners = {}
        keys = {}
        ranked = []
        for start in range(0, len(rows), RANK_BATCH):
            if cancelled():
                return []
            batch = rows[start : start + RANK_BATCH]
            unseen = {fid for fid, _, _ in batch if fid not in keys}
            if current is not None and unseen and len(winners) < RANK_LIMIT:
                records = self.store.files_by_id(unseen)
            else:
                records = {}
            for fid, cid, value in batch:
                if fid not in keys:
                    if len(winners) >= RANK_LIMIT:
                        continue
                    file = records.get(fid)
                    key = file.sha256 if file and file.size and file.sha256 else fid
                    if key in winners or (current is not None and (not file or not current(file))):
                        keys[fid] = None
                        continue
                    keys[fid] = key
                    winners[key] = fid
                    if content_keys is not None:
                        content_keys[fid] = key
                if keys[fid] is not None:
                    ranked.append((fid, cid, value))
                    if scores is not None:
                        scores[cid] = value
                if len(ranked) == RANK_LIMIT * passages_per_file:
                    break
            if len(ranked) == RANK_LIMIT * passages_per_file:
                break
        return [] if cancelled() else ranked

    def _load_index(
        self, scope: SearchScope, cancelled: Callable[[], bool], *, use_cache: bool = True
    ) -> VectorIndex | None:
        # Narrow searches never evict the full-library index. Scope-specific rows
        # are read by file id, so tag, date, size and source changes apply immediately.
        reusable = use_cache and scope == SearchScope()
        rev = self.store.vector_revision
        cached = self._index if reusable else None
        delta = None
        if cached is not None:
            if rev == self._revision:
                return cached
            rev, changes = self.store.vector_updates_since(self._revision)
            if changes is not None and not cached.overlaps(list(changes)):
                delta = sorted(changes)
        if reusable:
            self._index = None
        if delta is None:
            cached = None
        index = (
            cached
            if cached is not None
            else VectorIndex(
                self.store.database_path.parent / "tmp",
                VECTOR_CACHE_BYTES if reusable else 32 * 1024**2,
            )
        )
        with closing(
            self.store.embeddings(READ_FINGERPRINTS, scope, chunk_ids=delta, cancelled=cancelled)
        ) as rows:
            while not cancelled() and (batch := list(islice(rows, RANK_BATCH))):
                index.append([(f, c) for f, c, _ in batch], b"".join(row[2] for row in batch))
        if cancelled():
            return None
        if reusable and rev == self.store.vector_revision:
            self._index, self._revision = index, rev
        return index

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
        names = {}
        pending = self.store.embedding_inputs(
            FINGERPRINT, scope, limit=batch_size * batches, names=names
        )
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
            self.store.set_embeddings(FINGERPRINT, encoded, names=names)
        return bool(encoded)

    def encode_texts(self, texts):
        return self._embed(self._load(), texts)

    def _embed(self, model: BgeModel, texts: list[str]) -> NDArray[np.float32]:
        try:
            return model.embed(texts)
        except Exception as error:
            self.error = "本地模型推理失败。"
            raise ModelError(self.error) from error
