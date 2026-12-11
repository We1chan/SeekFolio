"""Render pages from verified PDF snapshots in a reusable isolated worker process."""

import json
import struct
import sys

import pypdfium2 as pdfium
from PySide6.QtCore import QBuffer, QIODevice, QRectF
from PySide6.QtGui import QColor, QImage, QPainter

from seekfolio.documents import MAX_FILE_BYTES, MAX_PAGES

_OPEN_HEADER = struct.Struct("!II")
_RENDER_HEADER = struct.Struct("!III")
_RESPONSE_HEADER = struct.Struct("!III")
_MIN_SIDE = 1_000
_MAX_SIDE = 3_800
_MAX_TERMS = 16
_MAX_HIGHLIGHT_RECTS = 200


def _read_exact(stream, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise EOFError("Incomplete PDF worker frame")
    return data


def _decode_terms(raw: bytes) -> tuple[str, ...]:
    if not raw:
        return ()
    text = raw.decode("utf-8")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        cleaned = " ".join(text.splitlines()).strip()
        return (cleaned,) if cleaned else ()
    if isinstance(parsed, list):
        items = [
            " ".join(str(item).splitlines()).strip()
            for item in parsed
            if isinstance(item, str) and item.strip()
        ]
        return tuple(dict.fromkeys(items))[:_MAX_TERMS]
    if isinstance(parsed, str) and parsed.strip():
        return (" ".join(parsed.splitlines()).strip(),)
    return ()


def main() -> None:
    source = sys.stdin.buffer
    sink = sys.stdout.buffer
    doc: pdfium.PdfDocument | None = None
    count = 0
    terms: tuple[str, ...] = ()
    try:
        while command := source.read(1):
            if command == b"O":
                if doc is not None:
                    doc.close()
                    doc = None
                term_size, size = _OPEN_HEADER.unpack(_read_exact(source, _OPEN_HEADER.size))
                if not 0 <= term_size <= 65_536 or not 0 < size <= MAX_FILE_BYTES:
                    raise ValueError("PDF open request")
                terms = _decode_terms(_read_exact(source, term_size))
                data = _read_exact(source, size)
                doc = pdfium.PdfDocument(data)
                count = len(doc)
                if not 0 < count <= MAX_PAGES:
                    raise ValueError("PDF page count")
            elif command == b"R":
                if doc is None:
                    raise ValueError("PDF render without open document")
                seq, number, max_side = _RENDER_HEADER.unpack(
                    _read_exact(source, _RENDER_HEADER.size)
                )
                if not 1 <= number <= count:
                    raise ValueError("PDF page")
                clamped = max(_MIN_SIDE, min(_MAX_SIDE, max_side))
                png = render(doc, number, terms, max_side=clamped)
                sink.write(_RESPONSE_HEADER.pack(seq, count, len(png)))
                sink.write(png)
                sink.flush()
            elif command == b"C":
                if doc is not None:
                    doc.close()
                    doc = None
                    count = 0
                    terms = ()
            else:
                raise ValueError("Unknown PDF worker command")
    finally:
        if doc is not None:
            doc.close()


def render(
    doc: pdfium.PdfDocument,
    number: int,
    terms: str | tuple[str, ...],
    *,
    max_side: int = 2_200,
) -> bytes:
    page = doc[number - 1]
    term_list = (terms,) if isinstance(terms, str) else terms
    try:
        width, height = page.get_size()
        scale = min(4.0, max_side / max(width, height))
        bitmap = page.render(scale=scale, rev_byteorder=True)
        image = QImage(
            bytes(bitmap.buffer),
            bitmap.width,
            bitmap.height,
            bitmap.stride,
            QImage.Format.Format_RGB888,
        ).copy()
        active_terms = [t for t in term_list if t]
        if active_terms:
            text = page.get_textpage()
            painter = QPainter(image)
            coords = bitmap.get_posconv(page)
            drawn: set[tuple[int, int, int, int]] = set()
            total = 0
            highlight = QColor(246, 213, 129, 118)
            for term in active_terms[:_MAX_TERMS]:
                if total >= _MAX_HIGHLIGHT_RECTS:
                    break
                search = text.search(term)
                for _ in range(80):
                    if total >= _MAX_HIGHLIGHT_RECTS:
                        break
                    hit = search.get_next()
                    if not hit:
                        break
                    rect_count = text.count_rects(*hit)
                    for index in range(rect_count):
                        left, bottom, right, top = text.get_rect(index)
                        x, y = coords.to_bitmap(left, top)
                        x2, y2 = coords.to_bitmap(right, bottom)
                        rect = QRectF(x, y, x2 - x, y2 - y).normalized()
                        key = (
                            round(rect.x()),
                            round(rect.y()),
                            round(rect.width()),
                            round(rect.height()),
                        )
                        if key in drawn:
                            continue
                        drawn.add(key)
                        painter.fillRect(rect, highlight)
                        total += 1
                        if total >= _MAX_HIGHLIGHT_RECTS:
                            break
            painter.end()
        out = QBuffer()
        out.open(QIODevice.OpenModeFlag.WriteOnly)
        if not image.save(out, "PNG"):
            raise ValueError("PDF bitmap")
        return bytes(out.data())
    finally:
        page.close()


if __name__ == "__main__":
    main()
