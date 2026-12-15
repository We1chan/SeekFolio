"""Explicitly installed, local-only cross-encoder and Chinese CLIP inference."""

import logging
from pathlib import Path
from threading import Lock

import numpy as np

from seekfolio.model_files import ModelError, install_model_file, verified_bytes

_MODELS = {
    "clip": (
        "Xenova/chinese-clip-vit-base-patch16",
        "f26904860903e70e050b8f48255e5f48401816e9",
        (190842404, "a2c2849329eafb24100acec5a9421a39f8cb445296444c5c98855b69e5e7a751"),
        (439124, "7dfbf1966ebf99d471c3796e9b457329d2b2182b817e144f1e904b957745c839"),
    ),
    "reranker": (
        "Xenova/bge-reranker-base",
        "280bcc27a84e0b898c251e06fddb25171bd9b101",
        (279301077, "dd98f3e67837d23210a6b7550c08cced4f61845b940ac45be3565840a10f3244"),
        (17098079, "48564c5c7d3fa64d85d95e65414a542385f88b0f128fd8d4163fd7a57f2be05c"),
    ),
}
CLIP_REV = _MODELS["clip"][1]


def install(directory: Path, kind: str):
    repo, revision, weights, tokenizer = _MODELS[kind]
    base = f"https://huggingface.co/{repo}/resolve/{revision}/"
    for filename, remote, spec in (
        ("json", "tokenizer.json", tokenizer),
        ("onnx", "onnx/model_quantized.onnx", weights),
    ):
        install_model_file(directory / f"{kind}.{filename}", base + remote, *spec)


class Encoder:
    def __init__(self, directory, kind):
        self._after = 0
        self.kind = kind
        self.model = directory / f"{kind}.onnx"
        self.tokenizer = directory / f"{kind}.json"
        self.session = None
        self.lock = Lock()

    def installed(self):
        return self.model.is_file() and self.tokenizer.is_file()

    def _load(self):
        if self.session is not None:
            return
        import onnxruntime as ort
        from tokenizers import Tokenizer

        _, _, weights, tokenizer = _MODELS[self.kind]
        tokens = Tokenizer.from_buffer(verified_bytes(self.tokenizer, *tokenizer))
        tokens.enable_truncation(max_length=512 if self.kind == "reranker" else 52)
        tokens.enable_padding(
            pad_id=tokens.token_to_id("<pad>" if self.kind == "reranker" else "[PAD]") or 0
        )
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 3
        opts.inter_op_num_threads = 1
        self.tokens = tokens
        self.session = ort.InferenceSession(
            verified_bytes(self.model, *weights),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )

    def infer(self, inputs, output, image=None):
        try:
            with self.lock:
                self._load()
                enc = self.tokens.encode_batch(inputs)
                feed = {
                    "input_ids": np.array([e.ids for e in enc], dtype=np.int64),
                    "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64),
                }
                if self.kind == "clip":
                    feed["pixel_values"] = (
                        image if image is not None else np.zeros((1, 3, 224, 224), dtype=np.float32)
                    )
                result = self.session.run([output], feed)[0]
                if not np.isfinite(result).all():
                    raise ValueError("invalid output")
                return result
        except Exception as exc:
            raise ModelError(f"{self.kind} 模型不可用，请检查权重。") from exc

    def rerank(self, query, hits, cancelled):
        # Catalog-only results retain their original positions.
        top = [(i, h) for i, h in enumerate(hits[:12]) if h.passages]
        if len(top) < 2:
            return hits
        scores = []
        for start in range(0, len(top), 4):
            if cancelled():
                return []
            batch = top[start : start + 4]
            pairs = [(query, h.file.name + "\n" + h.passages[0].text[:1500]) for _, h in batch]
            scores.extend(self.infer(pairs, "logits").reshape(-1))
        result = hits.copy()
        for (slot, _), index in zip(top, np.argsort(-np.array(scores), kind="stable"), strict=True):
            result[slot] = top[index][1]
        return result

    def image_vector(self, data):
        from PIL import Image

        from seekfolio.ocr import decode_image

        img = decode_image(data).resize((224, 224), Image.Resampling.BICUBIC)
        values = np.asarray(img, dtype=np.float32) / 255
        values = (values - [0.48145466, 0.4578275, 0.40821073]) / [
            0.26862954,
            0.26130258,
            0.27577711,
        ]
        return (
            self.infer(
                ["图片"], "image_embeds", values.transpose(2, 0, 1)[None].astype(np.float32)
            )[0]
            .astype("<f4")
            .tobytes()
        )

    def backfill(self, library, cancelled):
        from seekfolio.library import FileAccessError
        from seekfolio.ocr import OcrError

        files = library.store.pending_images(CLIP_REV, self._after)
        if not files:
            self._after = 0
        for file in files:
            if cancelled():
                return False
            try:
                blob = self.image_vector(library.image_snapshot(file))
            except (FileAccessError, OSError, OcrError):
                logging.getLogger(__name__).debug("Image not available for CLIP")
                blob = None
            if not cancelled():
                library.store.save_visual(file, CLIP_REV, blob)
                self._after = file.id
        return bool(files)

    def query_images(self, library, query, scope, limit, cancelled):
        vector = self.infer([query], "text_embeds")[0]
        rows = []
        for batch in library.store.visual_batches(scope, CLIP_REV):
            if cancelled():
                return []
            matrix = np.frombuffer(b"".join(row[1] for row in batch), dtype="<f4").reshape(-1, 512)
            scores = np.einsum("ij,j->i", matrix, vector)
            rows.extend((float(s), r[0]) for r, s in zip(batch, scores, strict=True))
            rows = sorted(rows, reverse=True)[: max(100, limit * 3)]
        files = library.store.files_by_id({fid for _, fid in rows})
        return [
            files[fid] for _, fid in rows if fid in files and library.metadata_current(files[fid])
        ][:limit]
