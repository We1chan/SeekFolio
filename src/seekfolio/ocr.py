"""Recognize document images with the models shipped in the RapidOCR wheel."""

import os
from contextlib import closing
from functools import cache
from io import BytesIO
from math import isfinite
from pathlib import Path
from time import monotonic

from PIL import Image, ImageOps

_IMAGE_FORMATS = ("PNG", "JPEG", "WEBP", "BMP")
_MAX_IMAGE_PIXELS = 24_000_000
_RENDER_SIDE = 2_000
# The detector rounds dimensions to multiples of 32.
_DETECTOR_STRIDE = 32
_DETECTOR_MAX_SIDE = 1_984
_DETECTOR_PREFERRED_SHORT_SIDE = 736
_MIN_LINE_CONFIDENCE = 0.50
_MIN_SHORT_LATIN_CONFIDENCE = 0.72


class OcrError(ValueError):
    """OCR could not process the input."""


@cache
def _engine():
    try:
        import rapidocr

        models = Path(rapidocr.__file__).parent / "models"
        threads = min(4, max(2, (os.cpu_count() or 2) // 2))
        params = {
            "Global.log_level": "error",
            "Det.limit_type": "max",
            "Det.limit_side_len": _DETECTOR_MAX_SIDE,
            "EngineConfig.onnxruntime.intra_op_num_threads": threads,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        }
        # Explicit bundled paths keep the worker off RapidOCR's model-download path.
        for stage, name in (
            ("Det", "PP-OCRv6_det_small.onnx"),
            ("Cls", "ch_ppocr_mobile_v2.0_cls_mobile.onnx"),
            ("Rec", "PP-OCRv6_rec_small.onnx"),
        ):
            path = models / name
            if not path.is_file():
                raise OcrError("本地 OCR 模型缺失，请重新同步项目依赖。")
            params[f"{stage}.model_path"] = str(path)
        return rapidocr.RapidOCR(params=params)
    except OcrError:
        raise
    except Exception as error:
        raise OcrError("无法加载本地 OCR，请检查项目依赖。") from error


def _prepare_ocr_image(image: Image.Image) -> Image.Image:
    width, height = image.size
    scale = min(
        max(1.0, _DETECTOR_PREFERRED_SHORT_SIDE / min(width, height)),
        _DETECTOR_MAX_SIDE / max(width, height),
    )
    if scale != 1:
        image = image.resize(
            (max(1, round(width * scale)), max(1, round(height * scale))),
            Image.Resampling.BILINEAR,
        )
    # Pad thin inputs so RapidOCR does not stretch them to its minimum side length.
    width, height = image.size
    right = max(0, _DETECTOR_STRIDE - width)
    bottom = max(0, _DETECTOR_STRIDE - height)
    if right or bottom:
        image = ImageOps.expand(image.convert("RGB"), (0, 0, right, bottom), fill="white")
    return image


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _keep_ocr_line(text: str, score: float | None) -> bool:
    cleaned = text.strip()
    if not cleaned or not any(ch.isalnum() for ch in cleaned):
        return False
    if score is None:
        return True
    if score < _MIN_LINE_CONFIDENCE:
        return False
    compact = "".join(ch for ch in cleaned if not ch.isspace())
    if len(compact) <= 2 and not _has_cjk(compact) and score < _MIN_SHORT_LATIN_CONFIDENCE:
        return False
    return True


def _clean_ocr_output(txts, scores=None, boxes=None) -> str:
    if not txts:
        return ""
    raw_texts = tuple(txts)
    score_list = (
        tuple(float(s) for s in scores)
        if scores is not None and len(scores) == len(raw_texts)
        else (None,) * len(raw_texts)
    )
    has_boxes = boxes is not None and len(boxes) == len(raw_texts)
    entries: list[tuple[float, float, float, float, str]] = []
    plain: list[str] = []
    for index, (raw, score) in enumerate(zip(raw_texts, score_list, strict=True)):
        text = raw.strip() if isinstance(raw, str) else ""
        if not _keep_ocr_line(text, score):
            continue
        plain.append(text)
        if has_boxes:
            try:
                pts = boxes[index]
                xs = [float(point[0]) for point in pts]
                ys = [float(point[1]) for point in pts]
                x_min, x_max = min(xs), max(xs)
                y_min, y_max = min(ys), max(ys)
                height = max(1.0, y_max - y_min)
                y_center = (y_min + y_max) / 2.0
                entries.append((y_center, x_min, x_max, height, text))
            except (TypeError, ValueError, IndexError):
                has_boxes = False
    if not plain:
        return ""
    if not has_boxes or len(entries) != len(plain):
        return "\n".join(plain)

    entries.sort(key=lambda item: (item[0], item[1]))
    rows: list[list[tuple[float, float, float, float, str]]] = []
    for item in entries:
        y_center, _, _, height, _ = item
        if rows:
            last_row = rows[-1]
            avg_y = sum(member[0] for member in last_row) / len(last_row)
            min_h = min(height, *(member[3] for member in last_row))
            if abs(y_center - avg_y) <= 0.55 * min_h:
                last_row.append(item)
                continue
        rows.append([item])

    lines: list[str] = []
    for row in rows:
        row.sort(key=lambda item: item[1])
        parts = [row[0][4]]
        prev_x_max, prev_h, prev_text = row[0][2], row[0][3], row[0][4]
        for _, x_min, x_max, height, text in row[1:]:
            gap = x_min - prev_x_max
            if gap > max(prev_h, height) * 1.4:
                sep = "\t"
            elif (
                _has_cjk(prev_text[-1:]) and _has_cjk(text[:1]) and gap < min(prev_h, height) * 0.4
            ):
                sep = ""
            else:
                sep = " "
            parts.append(sep + text)
            prev_x_max, prev_h, prev_text = x_max, height, text
        lines.append("".join(parts))
    return "\n".join(lines)


def recognize_image(image: Image.Image) -> str:
    try:
        result = _engine()(_prepare_ocr_image(image))
    except OcrError:
        raise
    except Exception as error:
        raise OcrError("本地 OCR 识别失败。") from error
    return _clean_ocr_output(
        getattr(result, "txts", None),
        getattr(result, "scores", None),
        getattr(result, "boxes", None),
    )


def decode_image(data: bytes) -> Image.Image:
    try:
        with Image.open(BytesIO(data), formats=_IMAGE_FORMATS) as source:
            if source.width * source.height > _MAX_IMAGE_PIXELS:
                raise OcrError("图片超过 2400 万像素的 OCR 上限。")
            image = ImageOps.exif_transpose(source).convert("RGBA")
            image.thumbnail((_RENDER_SIDE, _RENDER_SIDE), Image.Resampling.LANCZOS)
            background = Image.new("RGB", image.size, "white")
            background.paste(image, mask=image.getchannel("A"))
    except OcrError:
        raise
    except Image.DecompressionBombError as error:
        raise OcrError("图片超过 2400 万像素的 OCR 上限。") from error
    except (OSError, SyntaxError, ValueError) as error:
        raise OcrError("无法解码图片。请检查格式及完整性。") from error
    return background


def pdf_text(
    data: bytes, pages: list[int], deadline: float
) -> tuple[dict[int, str], str, tuple[int, ...]]:
    from pypdfium2 import PdfDocument, PdfiumError

    recognized = {}
    completed = 0
    reason = ""
    try:
        with PdfDocument(data) as document:
            for number in pages:
                if monotonic() >= deadline:
                    reason = "已达到单文件 OCR 时间上限。"
                    break
                try:
                    with closing(document[number - 1]) as page:
                        width, height = page.get_size()
                        if not (isfinite(width) and isfinite(height) and min(width, height) > 0):
                            completed += 1
                            continue
                        scale = min(3.0, _RENDER_SIDE / max(width, height))
                        with closing(page.render(scale=scale)) as bitmap:
                            text = recognize_image(bitmap.to_pil())
                except PdfiumError:
                    completed += 1
                    continue
                if text:
                    recognized[number] = text
                completed += 1
    except PdfiumError:
        reason = "无法渲染扫描页。"
    except OcrError as error:
        reason = str(error)

    remaining = tuple(pages[completed:]) if completed < len(pages) else ()
    if remaining:
        reason = f"有 {len(remaining)} 页未完成 OCR。{reason}"
    return recognized, reason, remaining
