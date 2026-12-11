"""Extract plain text and locations from an immutable file snapshot."""

import codecs
import json
import os
import posixpath
import struct
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from io import BytesIO
from pathlib import Path
from time import monotonic
from typing import BinaryIO
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import Element
from zipfile import ZipFile

from defusedxml.ElementTree import fromstring

WORD_EXTENSIONS = (".docx", ".docm")
SLIDE_EXTENSIONS = (".pptx", ".pptm")
LEGACY_OFFICE_EXTENSIONS = (".doc", ".ppt")
SHEET_EXTENSIONS = (".xlsx", ".xls", ".xlsm", ".xlsb")
ARCHIVE_EXTENSIONS = (".zip", ".7z", ".rar", ".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2")
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
DOCUMENT_EXTENSIONS = (".pdf", ".doc", ".txt", ".md", *WORD_EXTENSIONS)
PRESENTATION_EXTENSIONS = (".ppt", *SLIDE_EXTENSIONS)
OCR_EXTENSIONS = (".pdf", *IMAGE_EXTENSIONS)
OCR_COMPATIBLE_PARSER_VERSION = 2
OCR_PARSER_VERSION = 3
OCR_LOCATION_SUFFIX = " · OCR"
TEXT_EXTENSIONS = (
    *DOCUMENT_EXTENSIONS,
    *PRESENTATION_EXTENSIONS,
    *SHEET_EXTENSIONS,
    *IMAGE_EXTENSIONS,
)
EXTENSIONS = (*TEXT_EXTENSIONS, *ARCHIVE_EXTENSIONS, ".exe")
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_TEXT_CHARS = 2_000_000
MAX_SECTIONS = 20_000
MAX_XML_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_PAGES = 1_000
OFFICE_GROUP_CHARS = 320
PARSE_TIMEOUT = 25
OCR_PARSE_TIMEOUT = 75
PDF_OCR_SECONDS = 55
PARSER_BATCH_SIZE = 32
MAX_RESULT_BYTES = 64 * 1024 * 1024
MAX_PARSER_MEMORY_BYTES = 2 * 1024 * 1024 * 1024
_REQUEST = struct.Struct("!II")
_LENGTH = struct.Struct("!I")
_LABEL_REQUEST = "--label"
_OCR_PAGES_REQUEST = "--ocr"
_LOW_TEXT_OCR_CHARS = 30
_IMAGE_MODEL_ENV = "SEEKFOLIO_PARSER_IMAGE_MODEL"
_BATCH_EXTENSIONS = frozenset(
    (*OCR_EXTENSIONS, *WORD_EXTENSIONS, *SLIDE_EXTENSIONS, *SHEET_EXTENSIONS)
)
_INVALID_UNICODE = dict.fromkeys(range(0xD800, 0xE000), "\ufffd")


class DocumentError(ValueError):
    """A file cannot be indexed."""


@dataclass(frozen=True, slots=True)
class Section:
    location: str
    text: str
    first_line: int | None = None
    heading: str = ""


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    sections: list[Section]
    notice: str = ""
    image_labels: tuple[str, ...] | None = None
    pending_ocr_pages: tuple[int, ...] = ()


def file_extension(path: Path) -> str:
    suffixes = "".join(path.suffixes[-2:]).lower()
    return suffixes if suffixes in ARCHIVE_EXTENSIONS else path.suffix.lower()


def _parser_command(argument: str) -> list[str]:
    executable = Path(sys.executable)
    if executable.stem.lower() == "pythonw":
        executable = executable.with_name("python.exe")
    return [str(executable), "-m", "seekfolio.documents", argument]


def _parser_environment(temp_dir: Path, image_model: Path | None = None) -> dict[str, str]:
    temp_dir.mkdir(parents=True, exist_ok=True)
    directory = str(temp_dir)
    environment = dict(os.environ, TMP=directory, TEMP=directory, TMPDIR=directory)
    if image_model is None:
        environment.pop(_IMAGE_MODEL_ENV, None)
    else:
        environment[_IMAGE_MODEL_ENV] = str(image_model)
    return environment


def _parse_timeout(extension: str) -> int:
    return (
        OCR_PARSE_TIMEOUT
        if extension in OCR_EXTENSIONS or extension == _OCR_PAGES_REQUEST
        else PARSE_TIMEOUT
    )


def parse_document(data: bytes, extension: str, *, temp_dir: Path) -> ParsedDocument:
    if len(data) > MAX_FILE_BYTES:
        raise DocumentError("文件超过 32 MiB。")
    if extension in (".md", ".txt"):
        return ParsedDocument(_collect(_text_sections(data, markdown=extension == ".md")))
    if extension not in TEXT_EXTENSIONS:
        raise DocumentError("不支持此文件格式。")

    try:
        process = subprocess.run(
            _parser_command(extension),
            input=data,
            capture_output=True,
            env=_parser_environment(temp_dir),
            timeout=_parse_timeout(extension),
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired as error:
        raise DocumentError(f"解析超过 {_parse_timeout(extension)} 秒。") from error
    if process.returncode:
        raise DocumentError("无法解析文件。请检查文件格式及完整性。")
    return _decode_result(process.stdout)


def _decode_result(payload: bytes) -> ParsedDocument:
    result = json.loads(payload)
    if "error" in result:
        raise DocumentError(result["error"])
    labels = result.get("image_labels")
    pending = result.get("pending_ocr_pages") or ()
    return ParsedDocument(
        [Section(**item) for item in result["sections"]],
        result.get("notice", ""),
        None if labels is None else tuple(labels),
        tuple(int(page) for page in pending),
    )


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise EOFError("Incomplete parser frame")
    return data


class DocumentParser:
    """Reuse an isolated process for PDFs, images and modern Office snapshots."""

    def __init__(self, temp_dir: Path, *, image_model: Path | None = None) -> None:
        self.temp_dir = temp_dir
        self.image_model = image_model
        self._process: subprocess.Popen[bytes] | None = None
        self._remaining = 0
        self._io = ThreadPoolExecutor(max_workers=1, thread_name_prefix="SeekFolio parser")

    def parse(self, data: bytes, extension: str) -> ParsedDocument:
        if extension not in _BATCH_EXTENSIONS:
            return parse_document(data, extension, temp_dir=self.temp_dir)
        return self._parse_batch(data, extension)

    def label_image(self, data: bytes) -> ParsedDocument:
        return self._parse_batch(data, _LABEL_REQUEST)

    def ocr_pdf_pages(self, data: bytes, pages: tuple[int, ...]) -> ParsedDocument:
        header = json.dumps(list(pages), separators=(",", ":")).encode("ascii")
        payload = _LENGTH.pack(len(header)) + header + data
        return self._parse_batch(payload, _OCR_PAGES_REQUEST)

    def _parse_batch(self, data: bytes, extension: str) -> ParsedDocument:
        max_bytes = MAX_FILE_BYTES + 65_536 if extension == _OCR_PAGES_REQUEST else MAX_FILE_BYTES
        if len(data) > max_bytes:
            raise DocumentError("文件超过 32 MiB。")
        if self._process is None or self._remaining == 0 or self._process.poll() is not None:
            self._stop()
            self._process = subprocess.Popen(
                _parser_command("--batch"),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=_parser_environment(self.temp_dir, self.image_model),
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            self._remaining = PARSER_BATCH_SIZE
        self._remaining -= 1
        reply = self._io.submit(self._exchange, self._process, extension.encode("ascii"), data)
        timeout = _parse_timeout(extension)
        try:
            return _decode_result(reply.result(timeout=timeout))
        except DocumentError:
            raise
        except TimeoutError as error:
            self._stop()
            raise DocumentError(f"解析超过 {timeout} 秒。") from error
        except (EOFError, OSError, ValueError, TypeError, KeyError) as error:
            self._stop()
            raise DocumentError("无法解析文件。请检查文件格式及完整性。") from error

    @staticmethod
    def _exchange(process: subprocess.Popen[bytes], extension: bytes, data: bytes) -> bytes:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(_REQUEST.pack(len(extension), len(data)))
        process.stdin.write(extension)
        process.stdin.write(data)
        process.stdin.flush()
        (size,) = _LENGTH.unpack(_read_exact(process.stdout, _LENGTH.size))
        if not 0 < size <= MAX_RESULT_BYTES:
            raise ValueError("Invalid parser frame size")
        return _read_exact(process.stdout, size)

    def _stop(self) -> None:
        if self._process is not None:
            process, self._process = self._process, None
            process.kill()
            process.wait()
            assert process.stdin is not None and process.stdout is not None
            try:
                process.stdin.close()
            except OSError:
                pass
            process.stdout.close()

    def close(self) -> None:
        self._stop()
        self._io.shutdown()


def _text_sections(data: bytes, *, markdown: bool = False) -> Iterator[Section]:
    try:
        if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            content = data.decode("utf-16")
        else:
            try:
                content = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                content = data.decode("gb18030")
    except UnicodeError as error:
        raise DocumentError(
            "无法识别文本编码。请使用 UTF-8、带 BOM 的 UTF-16 或 GB18030。"
        ) from error
    if "\0" in content:
        raise DocumentError("文件包含二进制数据。")
    if len(content) > MAX_TEXT_CHARS:
        raise DocumentError("提取的文本超过 200 万字符。")
    lines = content.splitlines(keepends=True)
    if not markdown:
        for start in range(0, len(lines), 48):
            end = min(start + 48, len(lines))
            yield Section(line_location(start + 1, end), "".join(lines[start:end]), start + 1)
        return
    heading = ""
    in_fence = False
    buffer: list[str] = []
    first_line = 1
    for number, line in enumerate(lines, 1):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
        elif not in_fence and stripped.startswith("#"):
            hashes = len(stripped) - len(stripped.lstrip("#"))
            title = stripped[hashes:].strip().rstrip("#").strip()
            if 1 <= hashes <= 6 and title:
                if buffer:
                    yield Section(
                        line_location(first_line, number - 1),
                        "".join(buffer),
                        first_line,
                        heading=heading,
                    )
                    buffer.clear()
                heading = title[:100]
                first_line = number
        if not buffer:
            first_line = number
        buffer.append(line)
        if len(buffer) >= 48:
            yield Section(
                line_location(first_line, number),
                "".join(buffer),
                first_line,
                heading=heading,
            )
            buffer.clear()
    if buffer:
        yield Section(
            line_location(first_line, len(lines)),
            "".join(buffer),
            first_line,
            heading=heading,
        )


def line_location(first: int, last: int) -> str:
    return f"第 {first} 行" if first == last else f"第 {first}–{last} 行"


def _collect(sections: Iterator[Section]) -> list[Section]:
    result = []
    chars = 0
    for section in sections:
        if not section.text.strip():
            continue
        chars += len(section.text)
        if chars > MAX_TEXT_CHARS or len(result) >= MAX_SECTIONS:
            raise DocumentError("提取的文本或段落数量超过上限。")
        # Some PDF fonts emit unpaired UTF-16 surrogates in extracted text.
        result.append(
            replace(
                section,
                location=section.location.translate(_INVALID_UNICODE),
                text=section.text.translate(_INVALID_UNICODE),
            )
        )
    return result


def _page_has_images(page) -> bool:
    try:
        resources = page.get("/Resources")
        if resources is None:
            return False
        if hasattr(resources, "get_object"):
            resources = resources.get_object()
        xobjects = resources.get("/XObject") if hasattr(resources, "get") else None
        if xobjects is None:
            return False
        if hasattr(xobjects, "get_object"):
            xobjects = xobjects.get_object()
        for value in xobjects.values():
            obj = value.get_object() if hasattr(value, "get_object") else value
            if hasattr(obj, "get") and obj.get("/Subtype") == "/Image":
                return True
    except Exception:
        return False
    return False


def _merge_native_and_ocr(native: str, ocr_text: str) -> str:
    native_clean = native.strip()
    if not native_clean:
        return ocr_text
    native_compact = "".join(native_clean.split()).casefold()
    extra_lines = [
        line
        for line in ocr_text.splitlines()
        if line.strip() and "".join(line.split()).casefold() not in native_compact
    ]
    if not extra_lines:
        return native_clean
    return f"{native_clean}\n" + "\n".join(extra_lines)


def _pdf_sections(
    data: bytes, scan_pages: list[int], low_text_pages: dict[int, str]
) -> Iterator[Section]:
    from pypdf import PdfReader, apply_configuration

    with apply_configuration(
        maximum_declared_stream_length=MAX_FILE_BYTES,
        array_based_stream_maximum_output_length=MAX_ARCHIVE_BYTES,
        zlib_maximum_output_length=MAX_XML_BYTES,
        lzw_maximum_output_length=MAX_XML_BYTES,
        run_length_maximum_output_length=MAX_XML_BYTES,
        stream_decoding_work_maximum_length=MAX_ARCHIVE_BYTES,
        page_tree_maximum_entries=MAX_PAGES * 4,
    ):
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted:
            raise DocumentError("PDF 已加密。请导入解密后的副本。")
        if len(reader.pages) > MAX_PAGES:
            raise DocumentError("PDF 超过 1000 页。")
        stream_bytes = 0
        for number, page in enumerate(reader.pages, 1):
            contents = page.get_contents()
            page_bytes = len(contents.get_data()) if contents is not None else 0
            stream_bytes += page_bytes
            if page_bytes > MAX_XML_BYTES or stream_bytes > MAX_ARCHIVE_BYTES:
                raise DocumentError("PDF 解压后的内容超过解析上限。")
            text = page.extract_text()
            if text.strip():
                alnum = sum(1 for ch in text if ch.isalnum())
                if alnum < _LOW_TEXT_OCR_CHARS and _page_has_images(page):
                    low_text_pages[number] = text
                    scan_pages.append(number)
                else:
                    yield Section(f"第 {number} 页", text)
            elif page_bytes:
                scan_pages.append(number)


def _pdf_document(data: bytes, *, only_ocr_pages: tuple[int, ...] | None = None) -> ParsedDocument:
    deadline = monotonic() + PDF_OCR_SECONDS
    if only_ocr_pages is not None:
        from seekfolio.ocr import pdf_text

        valid_pages = [page for page in only_ocr_pages if 1 <= page <= MAX_PAGES]
        if not valid_pages:
            return ParsedDocument([])
        texts, notice, remaining = pdf_text(data, valid_pages, deadline)
        sections = _collect(
            Section(f"第 {number} 页{OCR_LOCATION_SUFFIX}", text)
            for number, text in sorted(texts.items())
        )
        return ParsedDocument(sections, notice, pending_ocr_pages=remaining)

    scan_pages: list[int] = []
    low_text_pages: dict[int, str] = {}
    sections = _collect(_pdf_sections(data, scan_pages, low_text_pages))
    if not scan_pages:
        return ParsedDocument(sections)

    from seekfolio.ocr import pdf_text

    texts, notice, remaining = pdf_text(data, scan_pages, deadline)
    ocr_sections: list[Section] = []
    for number, native in low_text_pages.items():
        if number in texts:
            merged = _merge_native_and_ocr(native, texts[number])
            ocr_sections.append(Section(f"第 {number} 页{OCR_LOCATION_SUFFIX}", merged))
        else:
            ocr_sections.append(Section(f"第 {number} 页", native))
    for number, text in texts.items():
        if number not in low_text_pages:
            ocr_sections.append(Section(f"第 {number} 页{OCR_LOCATION_SUFFIX}", text))
    if ocr_sections:
        sections.extend(ocr_sections)
        sections.sort(key=lambda section: int(section.location.split()[1]))
        sections = _collect(iter(sections))
    return ParsedDocument(sections, notice, pending_ocr_pages=remaining)


def _image_document(data: bytes, *, labels_only: bool = False) -> ParsedDocument:
    from seekfolio.ocr import OcrError, decode_image, recognize_image

    try:
        image = decode_image(data)
    except OcrError as error:
        raise DocumentError(str(error)) from error

    labels = None
    notice = ""
    if model := os.environ.get(_IMAGE_MODEL_ENV):
        from seekfolio.image_labels import classify_image
        from seekfolio.model_files import ModelError

        try:
            labels = classify_image(image, Path(model))
        except ModelError as error:
            notice = str(error)
    if labels_only:
        return ParsedDocument([], notice, labels)

    try:
        text = recognize_image(image)
    except OcrError as error:
        if labels is None:
            raise DocumentError(str(error)) from error
        return ParsedDocument([], str(error), labels)
    sections = _collect(iter((Section(f"图片{OCR_LOCATION_SUFFIX}", text),)))
    return ParsedDocument(sections, notice, labels)


def _xml(archive: ZipFile, part: str) -> Element:
    with archive.open(part) as stream:
        data = stream.read(MAX_XML_BYTES + 1)
    if len(data) > MAX_XML_BYTES:
        raise DocumentError("Office 文件的单个 XML 部件超过 8 MiB。")
    return fromstring(data, forbid_dtd=True)


def _part_path(base: str, target: str) -> str:
    url = urlsplit(target)
    target_path = unquote(url.path)
    if url.scheme or url.netloc or "\\" in target_path or not target_path:
        raise DocumentError("Office 文件包含无效的部件引用。")
    path = posixpath.normpath(
        target_path[1:] if target_path.startswith("/") else posixpath.join(base, target_path)
    )
    if path in (".", "..") or path.startswith(("../", "/")):
        raise DocumentError("Office 文件包含无效的部件引用。")
    return path


def _office_part(archive: ZipFile) -> str:
    for rel in _xml(archive, "_rels/.rels"):
        if rel.get("Type", "").endswith("/officeDocument") and rel.get("TargetMode") != "External":
            return _part_path("", rel.attrib["Target"])
    raise DocumentError("Office 文件缺少正文。")


def _local(element: Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _attribute(element: Element, name: str, default: str = "") -> str:
    return next((v for k, v in element.attrib.items() if k.rsplit("}", 1)[-1] == name), default)


def _paragraph_text(paragraph: Element) -> str:
    parts = []
    for element in paragraph.iter():
        name = _local(element)
        if name == "t":
            parts.append(element.text or "")
        elif name in ("br", "cr"):
            parts.append("\n")
        elif name == "tab":
            parts.append("\t")
    return "".join(parts)


def _word_blocks(container: Element) -> Iterator[Element]:
    for element in container:
        name = _local(element)
        if name in ("p", "tbl"):
            yield element
        elif name in ("sdt", "sdtContent", "customXml", "ins"):
            yield from _word_blocks(element)


def _word_sections(container: Element, prefix: str = "", heading: str = "") -> Iterator[Section]:
    paragraphs = tables = 0
    pending: list[tuple[int, str]] = []

    def flush() -> Iterator[Section]:
        yield from _row_sections(
            iter(pending),
            lambda first, last: _office_place(prefix, first, last, "段"),
            heading=heading,
        )
        pending.clear()

    for element in _word_blocks(container):
        if _local(element) == "p":
            paragraphs += 1
            style = element.find("{*}pPr/{*}pStyle")
            is_heading = style is not None and _attribute(style, "val").lower().startswith(
                ("heading", "title", "标题")
            )
            location = f"{prefix}第 {paragraphs} 段"
            value = _paragraph_text(element)
            if is_heading:
                yield from flush()
                yield Section(f"{location}（标题）", value)
                if value.strip():
                    heading = value.strip()
            elif value.strip():
                pending.append((paragraphs, value))
            continue

        yield from flush()
        tables += 1
        for row_number, row in enumerate(element.findall("{*}tr"), 1):
            column = 1
            cells = []
            for cell in row.findall("{*}tc"):
                place = f"{prefix}表 {tables} · 第 {row_number} 行第 {column} 列 · "
                cells.extend(
                    section
                    for section in _word_sections(cell, place, heading)
                    if section.text.strip()
                )
                span = cell.find("{*}tcPr/{*}gridSpan")
                column += max(1, int(_attribute(span, "val", "1"))) if span is not None else 1
            if (
                len(cells) > 1
                and sum(len(section.text) + 1 for section in cells) <= OFFICE_GROUP_CHARS
                and all("（标题）" not in section.location for section in cells)
            ):
                yield Section(
                    f"{prefix}表 {tables} · 第 {row_number} 行",
                    "\t".join(section.text for section in cells),
                    heading=heading,
                )
            else:
                yield from cells
    yield from flush()


def _slides(archive: ZipFile, part: str, root: Element) -> Iterator[Section]:
    slides = root.findall("{*}sldIdLst/{*}sldId")
    if not slides:
        return
    if len(slides) > MAX_PAGES:
        raise DocumentError("PPTX 超过 1000 张幻灯片。")
    base, filename = posixpath.split(part)
    rels = _xml(archive, posixpath.join(base, "_rels", f"{filename}.rels"))
    by_id = {
        rel.attrib["Id"]: rel.attrib["Target"]
        for rel in rels
        if rel.get("Type", "").endswith("/slide") and rel.get("TargetMode") != "External"
    }
    for number, slide in enumerate(slides, 1):
        rel_id = next(key for key in slide.attrib if key.endswith("}id"))
        content = _xml(archive, _part_path(base, by_id[slide.attrib[rel_id]]))
        shape_tree = content.find("{*}cSld/{*}spTree")
        if shape_tree is not None:
            paragraphs = [_paragraph_text(p) for p in shape_tree.iterfind(".//{*}p")]
            title = next(
                (line.strip()[:100] for line in paragraphs if 0 < len(line.strip()) <= 120),
                "",
            )
            yield Section(f"第 {number} 张幻灯片", "\n".join(paragraphs), heading=title)


def _office_sections(data: bytes, extension: str) -> Iterator[Section]:
    with ZipFile(BytesIO(data)) as archive:
        _check_office_parts(archive)
        part = _office_part(archive)
        root = _xml(archive, part)
        if extension in WORD_EXTENSIONS:
            body = root.find("{*}body")
            if body is None:
                raise DocumentError("DOCX 文件缺少正文。")
            yield from _word_sections(body)
        else:
            yield from _slides(archive, part, root)


def _check_office_parts(archive: ZipFile) -> None:
    entries = archive.infolist()
    if len(entries) > 5_000 or sum(entry.file_size for entry in entries) > MAX_ARCHIVE_BYTES:
        raise DocumentError("Office 文件的部件数量或解压体积超过上限。")


def _office_place(prefix: str, first: int, last: int, unit: str) -> str:
    number = str(first) if first == last else f"{first}–{last}"
    return f"{prefix}第 {number} {unit}"


def _row_sections(
    rows: Iterator[tuple[int, str]], locate: Callable[[int, int], str], *, heading: str = ""
) -> Iterator[Section]:
    pending: list[tuple[int, str]] = []

    def flush() -> Iterator[Section]:
        if pending:
            first, last = pending[0][0], pending[-1][0]
            yield Section(
                locate(first, last), "\n".join(text for _, text in pending), heading=heading
            )
            pending.clear()

    for number, value in rows:
        if pending and (
            number != pending[-1][0] + 1
            or len(value) + sum(len(text) + 1 for _, text in pending) > OFFICE_GROUP_CHARS
            or len(pending) >= 6
        ):
            yield from flush()
        pending.append((number, value))
    yield from flush()


def _sheet_sections(data: bytes) -> Iterator[Section]:
    from python_calamine import CalamineWorkbook

    if data.startswith(b"PK"):
        with ZipFile(BytesIO(data)) as archive:
            _check_office_parts(archive)
    with CalamineWorkbook.from_filelike(BytesIO(data)) as book:
        for name in book.sheet_names:
            sheet = book.get_sheet_by_name(name)
            if sheet.start is None:
                continue
            if sheet.width * sheet.height > 500_000:
                raise DocumentError("Excel 工作表的单元格范围超过解析上限。")
            rows = (
                (number, "\t".join(str(cell) for cell in cells if cell != ""))
                for number, cells in enumerate(sheet.to_python(), sheet.start[0] + 1)
            )
            yield from _row_sections(
                ((number, value) for number, value in rows if value),
                lambda first, last: _office_place(f"工作表「{name}」· ", first, last, "行"),
                heading=name,
            )


def _legacy_office_sections(data: bytes, extension: str) -> Iterator[tuple[int, str]]:
    if os.name != "nt":
        raise DocumentError("旧版 Word 或 PowerPoint 需要 Windows 文档筛选器。")
    if not data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise DocumentError("旧版 Office 文件缺少有效的复合文档头。")

    import pythoncom
    from win32com.ifilter import ifilter

    with tempfile.TemporaryDirectory(prefix="seekfolio-office-") as directory:
        snapshot = Path(directory) / f"source{extension}"
        snapshot.write_bytes(data)
        reader = None
        total = 0
        try:
            reader = ifilter.LoadIFilter(str(snapshot))
            reader.Init(
                ifilter.IFILTER_INIT_INDEXING_ONLY | ifilter.IFILTER_INIT_APPLY_INDEX_ATTRIBUTES
            )
            while True:
                try:
                    chunk, _, flags, *_ = reader.GetChunk()
                except pythoncom.com_error as error:
                    if error.hresult == ifilter.FILTER_E_END_OF_CHUNKS:
                        break
                    raise
                if not flags & ifilter.CHUNK_TEXT:
                    continue
                parts = []
                while True:
                    try:
                        part = reader.GetText(8192)
                    except pythoncom.com_error as error:
                        if error.hresult in (
                            ifilter.FILTER_E_NO_TEXT,
                            ifilter.FILTER_E_NO_MORE_TEXT,
                        ):
                            break
                        raise
                    if not part:
                        break
                    part = part.replace("\0", "")
                    total += len(part)
                    if total > MAX_TEXT_CHARS:
                        raise DocumentError("提取的文本超过 200 万字符。")
                    parts.append(part)
                if parts:
                    yield chunk, "".join(parts)
        except pythoncom.com_error as error:
            raise DocumentError("Windows 筛选器无法提取此旧版 Office 文件的正文。") from error
        finally:
            del reader


def _parse_result(data: bytes, extension: str) -> dict:
    try:
        if extension == _OCR_PAGES_REQUEST:
            if len(data) < _LENGTH.size:
                raise ValueError("Invalid OCR pages payload")
            (header_size,) = _LENGTH.unpack(data[: _LENGTH.size])
            if not 2 <= header_size <= 65_536 or len(data) < _LENGTH.size + header_size:
                raise ValueError("Invalid OCR pages header")
            pages = tuple(
                int(p) for p in json.loads(data[_LENGTH.size : _LENGTH.size + header_size])
            )
            pdf_bytes = data[_LENGTH.size + header_size :]
            if len(pdf_bytes) > MAX_FILE_BYTES:
                raise DocumentError("文件超过 32 MiB。")
            return asdict(_pdf_document(pdf_bytes, only_ocr_pages=pages))
        if len(data) > MAX_FILE_BYTES:
            raise DocumentError("文件超过 32 MiB。")
        if extension == ".pdf":
            return asdict(_pdf_document(data))
        if extension in IMAGE_EXTENSIONS:
            return asdict(_image_document(data))
        if extension == _LABEL_REQUEST:
            return asdict(_image_document(data, labels_only=True))
        if extension in SHEET_EXTENSIONS:
            sections = _sheet_sections(data)
        elif extension in LEGACY_OFFICE_EXTENSIONS:
            sections = _row_sections(
                _legacy_office_sections(data, extension),
                lambda first, last: (
                    f"正文片段 {first}" if first == last else f"正文片段 {first}–{last}"
                ),
            )
        else:
            sections = _office_sections(data, extension)
        result = {"sections": [asdict(item) for item in _collect(sections)]}
    except DocumentError as error:
        result = {"error": str(error)}
    except MemoryError:
        result = {"error": "文件解析超过内存上限。"}
    except Exception:
        result = {"error": "无法解析文件。请检查文件格式及完整性。"}
    return result


def _serve_batch(source: BinaryIO, sink: BinaryIO) -> None:
    encoder = json.JSONEncoder(ensure_ascii=True, separators=(",", ":"))
    for _ in range(PARSER_BATCH_SIZE):
        header = source.read(_REQUEST.size)
        if not header:
            return
        extension_size, data_size = _REQUEST.unpack(header)
        max_payload = MAX_FILE_BYTES + 65_536
        if not 1 <= extension_size <= 8 or data_size > max_payload:
            raise ValueError("Invalid parser request")
        extension = _read_exact(source, extension_size).decode("ascii")
        if extension not in _BATCH_EXTENSIONS and extension not in {
            _LABEL_REQUEST,
            _OCR_PAGES_REQUEST,
        }:
            raise ValueError("Invalid parser extension")
        data = _read_exact(source, data_size)
        result = bytearray()
        for part in encoder.iterencode(_parse_result(data, extension)):
            result.extend(part.encode("ascii"))
            if len(result) > MAX_RESULT_BYTES:
                result = json.dumps({"error": "解析结果超过 64 MiB。"}).encode("ascii")
                break
        sink.write(_LENGTH.pack(len(result)))
        sink.write(result)
        sink.flush()
        del data, result


def _parser_main() -> None:
    if os.name == "nt":
        from seekfolio.windows import limit_current_process_memory

        # Apply the limit in the interpreter that parses content, including when
        # the Windows virtual-environment launcher started this process.
        limit_current_process_memory(MAX_PARSER_MEMORY_BYTES)
    source, sink = sys.stdin.buffer, sys.stdout.buffer
    if sys.argv[1] == "--batch":
        _serve_batch(source, sink)
    else:
        data = source.read(MAX_FILE_BYTES + 1)
        sink.write(json.dumps(_parse_result(data, sys.argv[1]), ensure_ascii=True).encode("ascii"))


if __name__ == "__main__":
    _parser_main()
