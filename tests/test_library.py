import os
import sqlite3
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from PIL import Image
from pypdf import PdfWriter

from samples.materialize import write_pdf, write_sample
from seekfolio.documents import (
    OCR_COMPATIBLE_PARSER_VERSION,
    OCR_PARSER_VERSION,
    DocumentError,
    DocumentParser,
    ParsedDocument,
    Section,
    _pdf_document,
)
from seekfolio.library import FileAccessError, Library
from seekfolio.qa import Questions
from seekfolio.search import Search
from seekfolio.storage import SearchScope
from seekfolio.text_index import (
    PASSAGE_TOKENS,
    bge_tokenizer,
    highlight_pattern,
    highlight_terms,
    matched_excerpt,
)


def test_batch_parser_reuses_process_and_recovers_after_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = tmp_path / "reference.pdf"
    sheet = tmp_path / "reference.docx"
    write_pdf(pdf, ["PDF scheduler"])
    write_sample(sheet, "Scheduler", ["Word scheduler"])
    with closing(DocumentParser(tmp_path / "parser")) as parser:
        expected = parser.parse(pdf.read_bytes(), ".pdf")
        process = parser._process
        assert process is not None and expected.sections[0].text.strip() == "PDF scheduler"

        with pytest.raises(DocumentError):
            parser.parse(b"invalid zip", ".docx")
        assert any(
            section.text == "Word scheduler"
            for section in parser.parse(sheet.read_bytes(), ".docx").sections
        )
        assert parser._process is process

        def wait_until_killed(child, _extension, _data):
            child.wait()
            return b""

        with monkeypatch.context() as patch:
            patch.setattr("seekfolio.documents.OCR_PARSE_TIMEOUT", 0.1)
            patch.setattr(parser, "_exchange", wait_until_killed)
            with pytest.raises(DocumentError, match="解析超过"):
                parser.parse(pdf.read_bytes(), ".pdf")
        assert process.poll() is not None
        assert parser.parse(pdf.read_bytes(), ".pdf") == expected
        assert parser._process is not process


def test_import_keeps_same_named_copies_and_special_terms(library: Library, tmp_path: Path) -> None:
    first = tmp_path / "first" / "实验.txt"
    second = tmp_path / "second" / "实验.txt"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_bytes("文法\r\n\r\nFIRST/FOLLOW、B+、C++ 和 .pdf\r\n".encode("utf-8"))
    second.write_text("FIRST FOLLOWS B C 资料。", encoding="utf-8")
    secret = tmp_path / "credentials.txt"
    secret.write_text("private", encoding="utf-8")
    inside = library.paths.root / "ignored.txt"
    inside.write_text("app data", encoding="utf-8")

    report = library.import_files([first, second, secret, inside])
    assert report.count == 2 and len(report.skipped) == 2
    copies = library.store.files()
    assert copies[0].name == copies[1].name == "实验.txt"
    assert library.path_for(copies[0]).read_bytes() == first.read_bytes()
    assert library.path_for(copies[1]).read_bytes() == second.read_bytes()
    search = Search(library)
    for term in ("FIRST/FOLLOW", "B+", "C++", ".pdf"):
        result = search.find(term, "keyword")
        assert [hit.file.id for hit in result.hits] == [copies[0].id]
        passage = result.hits[0].passages[0]
        assert passage.location == "第 1–3 行"
        assert term in library.preview(passage.chunk_id, passage.file.version).text
    fallback = search.find("C++", "semantic")
    assert fallback.mode == "keyword" and "语义检索未启用" in fallback.notice
    assert search.find("C++", scope=SearchScope(extension=".md")).hits == ()


def test_binary_locations_and_ocr(library: Library, tmp_path: Path) -> None:
    pdf = tmp_path / "manual.pdf"
    docx = tmp_path / "table.docx"
    pptx = tmp_path / "slides.pptx"
    blank = tmp_path / "scan.pdf"
    write_pdf(pdf, ["", "PageUniqueWord"])
    write_pdf(blank, [""])
    write_sample(docx, "HeadingUniqueWord", ["ParagraphUniqueWord", "TableUniqueWord"])
    write_sample(pptx, "演示", ["slide number one", "SlideUniqueWord"])
    library.import_files([pdf, docx, pptx, blank])
    assert {file.name: file.status for file in library.store.files()} == {
        "manual.pdf": "ready",
        "scan.pdf": "ocr",
        "slides.pptx": "ready",
        "table.docx": "ready",
    }
    search = Search(library)
    for term, location in {
        "PageUniqueWord": "第 2 页",
        "HeadingUniqueWord": "第 1 段（标题）",
        "ParagraphUniqueWord": "第 2 段",
        "TableUniqueWord": "表 1 · 第 1 行",
        "SlideUniqueWord": "第 2 张幻灯片",
    }.items():
        passage = search.find(term, "keyword").hits[0].passages[0]
        assert passage.location == location
        assert term in passage.text


def test_ocr_indexes_an_image_and_reindexes_an_existing_scanned_pdf(
    library: Library, tmp_path: Path, scanned_page: Image.Image
) -> None:
    screenshot = tmp_path / "screenshot.png"
    scanned_page.save(screenshot)
    assert library.import_files([screenshot]).count == 1

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    scanned = inbox / "attachment.pdf"
    raster = BytesIO()
    scanned_page.save(raster, format="PDF")
    with PdfWriter() as writer:
        writer.add_blank_page(width=200, height=200)
        writer.append(BytesIO(raster.getvalue()))
        writer.write(scanned)

    library.register_directory(inbox)
    library.scan(library.store.sources()[0], lambda: False, catalog_only=True)
    old = next(file for file in library.store.files() if file.name == scanned.name)
    info = scanned.stat()
    fingerprint = (info.st_size, info.st_mtime_ns, info.st_ctime_ns, f"{info.st_dev}:{info.st_ino}")
    digest = sha256(scanned.read_bytes()).hexdigest()
    library.store.finish_first_index(old.id, digest, fingerprint, 0, "ocr", "需要 OCR", "", [])
    library.refresh(verify=False)

    updated = library.store.file(old.id)
    assert updated is not None and updated.status == "ready"
    assert (updated.version, updated.parser_version, updated.sha256) == (
        2,
        OCR_PARSER_VERSION,
        digest,
    )
    search = Search(library)
    for extension, location in ((".png", "图片 · OCR"), (".pdf", "第 2 页 · OCR")):
        scope = SearchScope(extension=extension, content_only=True)
        passages = search.find("SATURN TRANSIT", "keyword", scope).hits[0].passages
        passage = library.preview(passages[0].chunk_id, passages[0].file.version)
        assert passage.location == location and "SATURN TRANSIT" in passage.text


def test_pdf_ocr_limit_retains_native_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scanned_page: Image.Image
) -> None:
    native = tmp_path / "native.pdf"
    write_pdf(native, ["Native searchable heading"])
    raster, mixed = BytesIO(), BytesIO()
    scanned_page.save(raster, format="PDF")
    with PdfWriter() as writer:
        writer.append(native)
        writer.append(BytesIO(raster.getvalue()))
        writer.write(mixed)

    monkeypatch.setattr("seekfolio.documents.PDF_OCR_SECONDS", 0)
    parsed = _pdf_document(mixed.getvalue())
    assert [section.location for section in parsed.sections] == ["第 1 页"]
    assert "Native searchable heading" in parsed.sections[0].text
    assert "有 1 页未完成 OCR" in parsed.notice


def test_ocr_refresh_recovers_thin_png_timeout_and_keeps_prior_passages(
    library: Library, tmp_path: Path, scanned_page: Image.Image
) -> None:
    source = tmp_path / "inbox"
    source.mkdir()
    screenshot = source / "a-screenshot.png"
    scanned_page.save(screenshot)
    for name, size in (("b-vertical.png", (1, 400)), ("c-horizontal.png", (2000, 1))):
        Image.new("RGB", size, "white").save(source / name)
    library.register_directory(source)
    library.scan(library.store.sources()[0], lambda: False, catalog_only=True)

    files = {file.name: file for file in library.store.files()}
    screenshot_id = files[screenshot.name].id
    library.retry(screenshot_id)
    kept = library.preview_file(screenshot_id)
    with closing(sqlite3.connect(library.paths.database)) as connection, connection:
        connection.execute(
            "UPDATE files SET parser_version = ? WHERE id = ?",
            (OCR_COMPATIBLE_PARSER_VERSION, screenshot_id),
        )

    thin_names = ("b-vertical.png", "c-horizontal.png")
    for name in thin_names:
        path = source / name
        info = path.stat()
        fingerprint = (
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
            f"{info.st_dev}:{info.st_ino}",
        )
        library.store.finish_first_index(
            files[name].id,
            sha256(path.read_bytes()).hexdigest(),
            fingerprint,
            OCR_COMPATIBLE_PARSER_VERSION,
            "failed",
            "解析超过 75 秒。",
            "",
            [],
        )

    library.refresh(verify=False)
    files = {file.name: file for file in library.store.files()}
    for name in thin_names:
        assert (files[name].status, files[name].version, files[name].parser_version) == (
            "cataloged",
            2,
            OCR_PARSER_VERSION,
        )
    assert files[screenshot.name].parser_version == OCR_COMPATIBLE_PARSER_VERSION
    assert "SATURN TRANSIT" in library.preview(kept.chunk_id, kept.file.version).text


def test_image_labels_backfill_preserves_ocr_and_replaces_stale_labels(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scanned_page: Image.Image
) -> None:
    source = tmp_path / "photos"
    source.mkdir()
    picture = source / "asset.png"
    scanned_page.save(picture)
    source_id = library.link_directory(source)
    original = library.preview_file(library.store.files()[0].id)
    library.set_file_tags(original.file.id, ("手工标签",))
    with closing(sqlite3.connect(library.paths.database)) as connection, connection:
        connection.execute("DROP TABLE image_label_terms")
        connection.execute("ALTER TABLE files DROP COLUMN image_label_version")
        connection.execute("ALTER TABLE files DROP COLUMN image_labels")
        connection.execute("PRAGMA user_version = 8")
    library.store.initialize()

    monkeypatch.setattr("seekfolio.library.image_model_installed", lambda _: True)
    calls = []

    def labels_only(parser: DocumentParser, data: bytes) -> ParsedDocument:
        calls.append(len(data))
        return ParsedDocument([], image_labels=("自行车",))

    monkeypatch.setattr(DocumentParser, "label_image", labels_only)
    library.refresh(verify=False)
    library.refresh(verify=False)
    assert len(calls) == 1
    preserved = library.preview(original.chunk_id, original.file.version)
    assert preserved.file.id == original.file.id and preserved.text == original.text
    assert preserved.file.image_labels == "自行车"
    assert library.store.file_tags(original.file.id) == ("手工标签",)

    search = Search(library)
    query = "哪张照片里有单车"
    hit = search.find(query, "keyword").hits[0]
    assert hit.file.id == original.file.id and hit.passages == ()
    assert search.find(query, "filename").hits == ()
    assert Questions(search).ask(query, "keyword").citations == ()
    assert not search.find(query, "keyword", SearchScope(extension=".pdf")).hits

    Image.new("RGB", (300, 300), "black").save(picture)
    assert search.find(query, "keyword").hits == ()

    def updated_image(parser: DocumentParser, data: bytes, extension: str) -> ParsedDocument:
        return ParsedDocument([Section("图片 · OCR", "Updated text")], image_labels=("键盘",))

    monkeypatch.setattr(DocumentParser, "parse", updated_image)
    library.refresh(verify=False)
    keyboard = search.find("键盘", "keyword").hits[0]
    assert keyboard.file.id == original.file.id
    assert keyboard.file.version == original.file.version + 1
    assert keyboard.file.image_labels == "键盘"
    assert search.find(query, "keyword").hits == ()
    assert search.find("Updated text", "keyword").hits[0].passages[0].text == "Updated text"
    library.store.remove_source(source_id)
    assert library.store.image_label_ranks(("t" + "键盘".encode().hex(),), SearchScope()) == []


def test_pdf_with_invalid_font_unicode_remains_searchable(library: Library, tmp_path: Path) -> None:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    source = tmp_path / "invalid-font.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(300, 300)
    cmap = DecodedStreamObject()
    cmap.set_data(b"1 beginbfchar\n<41> <D800>\nendbfchar")
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
            NameObject("/ToUnicode"): cmap,
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        }
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 20 230 Td (A uniquePDFtext) Tj ET")
    page.replace_contents(stream)
    writer.write(source)

    library.import_files([source])
    passage = Search(library).find("uniquePDFtext", "keyword").hits[0].passages[0]
    assert passage.location == "第 1 页"
    assert passage.text == "\ufffd uniquePDFtext"


def test_linked_refresh_checks_content_and_defers_missing_cleanup(
    library: Library,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "课程目录"
    root.mkdir()
    note = root / "笔记.md"
    note.write_text("FIRST/FOLLOW", encoding="utf-8")
    private = root / ".env.txt"
    private.write_text("private", encoding="utf-8")
    old_stat = note.stat()
    source_id = library.link_directory(root)
    search = Search(library)
    scope = SearchScope(source="linked")
    first = search.find("FIRST/FOLLOW", "keyword", scope).hits[0].passages[0]
    assert len(library.store.files()) == 1 and not any(library.paths.workspace.iterdir())
    assert note.read_text(encoding="utf-8") == "FIRST/FOLLOW"

    note.write_text("replacement!", encoding="utf-8")
    os.utime(note, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    with pytest.raises(FileAccessError, match="原文已变化"):
        library.preview(first.chunk_id, first.file.version)
    library.refresh()
    second = search.find("replacement", "keyword", scope).hits[0].passages[0]
    assert second.file.id == first.file.id and second.file.version == first.file.version + 1
    assert library.store.passage(first.chunk_id, first.file.version) is None
    assert search.find("FIRST/FOLLOW", "keyword", scope).hits == ()

    note.unlink()
    with monkeypatch.context() as patched:
        patched.setattr(library, "_discover", lambda *_: ({}, "部分目录无法访问。"))
        library.refresh()
    assert library.store.passage(second.chunk_id, second.file.version) is not None
    assert library.store.sources()[0].status == "failed"
    assert not search.find("replacement", "keyword", scope).hits
    library.refresh()
    assert library.store.files()[0].status == "missing"
    assert library.store.passage(second.chunk_id, second.file.version) is None
    note.write_text("restored linked note", encoding="utf-8")
    library.refresh()
    assert library.store.files()[0].status == "ready"
    library.store.remove_source(source_id)
    assert not library.store.files()
    assert note.read_text(encoding="utf-8") == "restored linked note"
    assert private.read_text(encoding="utf-8") == "private"


def test_linked_exclusions_prune_existing_records_and_keep_shared_documents(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from seekfolio import library as library_module

    root = tmp_path / "Drive"
    cache = root / "Tool" / "CACHE"
    shared = root / "ProgramFiles" / "WeChat" / "xwechat_files" / "msg" / "file"
    unwanted = root / "custom"
    for directory in (cache, shared, unwanted):
        directory.mkdir(parents=True)
    generated = cache / "generated.txt"
    license_file = root / "LICENSE.txt"
    user_file = unwanted / "sample.txt"
    lecture = shared / "lecture.txt"
    for file in (generated, license_file, user_file, lecture):
        file.write_text(f"indexseed {file.stem}", encoding="utf-8")
    with monkeypatch.context() as patched:
        patched.setattr(library_module, "_noise_path", lambda *_: False)
        source_id = library.link_directory(root)
    ids = {file.name: file.id for file in library.store.files()}
    assert set(ids) == {file.name for file in (generated, license_file, user_file, lecture)}

    library.set_excluded_directories([unwanted])
    reopened = Library(library.paths, library.store)
    assert reopened.excluded_directories == (unwanted,)
    with monkeypatch.context() as patched:
        discover = reopened._discover

        def warn(*args):
            found, _ = discover(*args)
            return found, "部分文件或子目录无法访问。"

        patched.setattr(reopened, "_discover", warn)
        reopened.refresh()
    assert [file.name for file in library.store.files()] == [lecture.name]
    assert [hit.file.id for hit in Search(reopened).find("indexseed", "keyword").hits] == [
        ids[lecture.name]
    ]
    assert all(file.is_file() for file in (generated, license_file, user_file, lecture))
    reopened.set_excluded_directories([])
    reopened.refresh()
    assert {file.name for file in library.store.source_files(source_id).values()} == {
        lecture.name,
        user_file.name,
    }


def test_linked_presets_keep_user_documents_and_chat_originals(library, tmp_path):
    root = tmp_path / "drive"
    unwanted = {
        "ai": [
            "Coding/CodexTemp/2026-01-02/chat/work/project",
            "Codex/2026-03-04/chat/work",
            "projects/MODEL-AGENT-20261216/Skills/references",
            "projects/modelagent/skills",
            "operator/local_validation/run",
            "ascends10/op/outputs/candidate_v1",
        ],
        "chat": [
            "QQ/nt_qq/nt_temp/task/tile_files",
            "QQ/nt_qq/nt_data/Pic/2026-01/Thumb",
            "QQ/nt_qq/nt_data/File/Thumb",
            "QQ/nt_qq/global/nt_data/VasUpdateSystem",
            "QQ/nt_qq/nt_data/Emoji/emoji-resource",
        ],
        "apps": [
            "QQ/versions/1.0/resources",
            "TencentMeeting/WeMeet/1.2.3.4",
            "MAA/resource/template",
            "test-output/browser-chrome-sample",
        ],
    }
    for key, directories in unwanted.items():
        for directory in directories:
            folder = root / directory
            assert library.excluded(folder, root, directory=True)
            assert library.excluded(folder / "file.txt", root)
            assert not library.excluded(folder / "file.txt")
        library.set_excluded_directories([], presets=set(unwanted) - {key})
        restored = Library(library.paths, library.store)
        assert not restored.excluded(root / directories[0] / "file.txt", root)
        library.set_excluded_directories([], presets=unwanted)
    for file in [
        "QQ/nt_qq/nt_data/Pic/2026-01/Ori/photo.jpg",
        "QQ/nt_qq/nt_data/File/lecture.pdf",
        "QQ/nt_qq/nt_data/Emoji/personal_emoji/Ori/art.png",
        "xwechat_files/profile/msg/file/notes_thumb.jpg",
        "xwechat_files/profile/msg/video/2026-09/other.jpg",
        "xwechat_files/profile/msg/attach/image.jpg",
        "CodexTemp/2026-10-12/chat/outputs/result.docx",
        "course/skills/references/note.md",
        "course/resources/images/Thumb/photo.png",
        "course/outputs/123/answer.txt",
        "course/work/figures.png",
        "report/ai.txt",
    ]:
        assert not library.excluded(root / file, root)
    assert library.excluded(root / "xwechat_files/user/msg/video/2026-09/a_thumb.jpg", root)


def test_preset_changes_prune_existing_indexes_and_skip_new_events(library, tmp_path):
    root = tmp_path / "linked"
    unwanted = root / "model-agent" / "skills" / "test.txt"
    wanted = root / "course.txt"
    unwanted.parent.mkdir(parents=True)
    unwanted.write_text("discardmarker", encoding="utf8")
    wanted.write_text("survivormarker", encoding="utf8")
    library.set_excluded_directories([], presets=[])
    library.link_directory(root)
    source = library.store.sources()[0]
    search = Search(library)
    query = SearchScope(source="linked")
    assert search.find("discardmarker", "keyword", query).hits
    assert library.import_files([unwanted]).count == 1
    library.set_excluded_directories([], presets=["ai"])
    library.prune_excluded(source)
    library.update_paths(source, {unwanted}, lambda: False)
    assert not search.find("discardmarker", "keyword", query).hits
    assert not search.find("test.txt", "filename", query).hits
    assert search.find("discardmarker", "keyword", SearchScope(source="managed")).hits
    assert search.find("survivormarker", "keyword", query).hits
    assert unwanted.read_text(encoding="utf8") == "discardmarker"
    library.set_excluded_directories([], presets=[])
    library.refresh()
    assert search.find("discardmarker", "keyword", query).hits


def test_search_folds_identical_content_within_scope_and_keeps_a_current_preview(
    library: Library, tmp_path: Path
) -> None:
    notes = tmp_path / "source"
    notes.mkdir()
    first, second = notes / "copy-a.txt", notes / "copy-b.txt"
    for path in (first, second):
        path.write_text("uniqueDuplicateNeedle", encoding="utf-8")
    library.link_directory(notes)
    search = Search(library)
    hits = search.find("uniqueDuplicateNeedle", "keyword").hits
    assert len(hits) == 1 and hits[0].copies == 2
    names = search.find("copy-", "filename").hits
    assert {hit.file.name for hit in names} == {first.name, second.name}
    assert all(hit.copies == 1 for hit in names)
    records = {file.name: file for file in library.store.files()}
    second_id = records[second.name].id
    scoped = search.find(
        "uniqueDuplicateNeedle", "keyword", SearchScope(file_ids=(second_id,))
    ).hits[0]
    assert scoped.file.id == second_id and scoped.copies == 1
    first.unlink()
    current = search.find("uniqueDuplicateNeedle", "keyword").hits[0]
    assert current.file.id == second_id
    passage = current.passages[0]
    assert library.preview(passage.chunk_id, current.file.version).text == "uniqueDuplicateNeedle"


def test_duplicate_scan_groups_current_contents_and_keeps_each_path(
    library: Library, tmp_path: Path
) -> None:
    original = tmp_path / "实验.txt"
    original.write_bytes(b"first note")
    assert library.import_files([original]).count == 1
    managed = library.path_for(library.store.files()[0])

    source = tmp_path / "linked"
    source.mkdir()
    same_name, same_content = source / original.name, source / "备份.txt"
    same_name.write_bytes(b"other note")
    same_content.write_bytes(original.read_bytes())
    first_zip, second_zip = source / "资料.zip", source / "存档.zip"
    with ZipFile(first_zip, "w") as archive:
        archive.writestr("notes.txt", "archived contents")
    second_zip.write_bytes(first_zip.read_bytes())
    empty_a, empty_b = source / "empty_a.txt", source / "empty_b.txt"
    empty_a.touch()
    empty_b.touch()
    library.link_directory(source)
    assert all(file.sha256 is None for file in library.store.files() if file.extension == ".zip")

    report = library.find_duplicates()
    assert report is not None and report.skipped == 0
    assert {
        frozenset(library.path_for(file) for file in group.files) for group in report.groups
    } == {
        frozenset((managed, same_content)),
        frozenset((first_zip, second_zip)),
        frozenset((empty_a, empty_b)),
    }

    before = same_content.stat()
    same_content.write_bytes(same_name.read_bytes())
    os.utime(same_content, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    second_zip.unlink()
    report = library.find_duplicates()
    assert report is not None and report.skipped == 1
    assert {
        frozenset(library.path_for(file) for file in group.files) for group in report.groups
    } == {frozenset((same_name, same_content)), frozenset((empty_a, empty_b))}
    assert managed.read_bytes() == original.read_bytes()


@pytest.mark.parametrize("mode", ["filename", "keyword"])
def test_search_lists_empty_files_separately(library: Library, tmp_path: Path, mode: str) -> None:
    first, second = tmp_path / "todo-a.txt", tmp_path / "todo-b.txt"
    for path in (first, second):
        path.touch()
    library.import_files([first, second])
    records = library.store.files()
    assert all(file.size == 0 for file in records) and records[0].sha256 == records[1].sha256

    hits = Search(library).find("todo", mode).hits
    assert {hit.file.name for hit in hits} == {first.name, second.name}
    assert all(hit.copies == 1 for hit in hits)


def test_keyword_relaxation_requires_enough_terms_in_one_passage(
    library: Library, tmp_path: Path
) -> None:
    weak, relevant = tmp_path / "weak.txt", tmp_path / "relevant.txt"
    weak.write_text("alpha bravo", encoding="utf-8")
    relevant.write_text("alpha bravo charlie", encoding="utf-8")
    library.import_files([weak, relevant])

    search = Search(library)
    assert not search.find("alpha bravo delta echo foxtrot", "keyword").hits
    assert not search.find("alpha delta", "keyword").hits
    hits = search.find("alpha bravo charlie delta echo", "keyword").hits
    assert [hit.file.name for hit in hits] == [relevant.name]


def test_retries_a_failed_parse_and_uses_actual_wordpiece_boundaries(
    library: Library, tmp_path: Path
) -> None:
    source = tmp_path / "failure.pdf"
    source.write_bytes(b"invalid PDF")
    library.import_files([source])
    broken = library.store.files()[0]
    assert broken.status == "failed" and broken.reason
    write_pdf(library.path_for(broken), ["FixedUniquePDF"])
    library.retry(broken.id)
    assert library.preview_file(broken.id).text.strip() == "FixedUniquePDF"

    text = "实验段落" * 230 + "unique_tail"
    note = tmp_path / "long.txt"
    note.write_text(text, encoding="utf-8")
    library.import_files([note])
    search = Search(library)
    tail = search.find("unique_tail", "keyword").hits[0].passages[0]
    assert tail.location == "第 1 行" and tail.text.endswith("unique_tail")
    assert tail.section_text == text and tail.start > 0
    assert len(bge_tokenizer().encode(tail.text, add_special_tokens=False).ids) <= PASSAGE_TOKENS


def test_real_model_supports_semantic_and_hybrid_search(library: Library, tmp_path: Path) -> None:
    model_path = os.environ.get("SEEKFOLIO_TEST_MODEL")
    if not model_path:
        pytest.skip("Set SEEKFOLIO_TEST_MODEL to the verified BGE ONNX model")
    expected, other = tmp_path / "books.txt", tmp_path / "sports.txt"
    expected.write_text("其他读者预约的图书不可延长借期。", encoding="utf-8")
    other.write_text("五人制足球每队有一名守门员。", encoding="utf-8")
    library.import_files([expected, other])
    search = Search(library)
    search.semantic.path = Path(model_path)
    query = "预订过的书还能续借吗"
    for mode in ("semantic", "hybrid"):
        result = search.find(query, mode, SearchScope(extensions=(".txt", ".md")))
        assert result.mode == mode and result.hits[0].file.name == expected.name
        assert not search.find(query, mode, SearchScope(extensions=(".pdf", ".docx"))).hits


def test_highlight_terms_and_matched_excerpt_window() -> None:
    terms = highlight_terms("如何 构造 FIRST/FOLLOW 和 C++ 预测分析表")
    assert all(not term.startswith("t") or any(ch > "f" for ch in term[1:]) for term in terms)
    pattern = highlight_pattern("如何 构造 FIRST/FOLLOW 和 C++ 预测分析表")
    assert pattern is not None
    assert pattern.search("这里使用 FIRST/FOLLOW 构造") is not None
    assert pattern.search("支持 C++ 模板") is not None
    assert pattern.search("预测分析表") is not None

    body = "前置背景说明。" * 45 + "关键结论：用 FIRST/FOLLOW 构造预测分析表。" + "后续补充。" * 30
    excerpt = matched_excerpt(body, pattern, max_chars=120)
    assert excerpt in body
    assert "FIRST/FOLLOW" in excerpt
    assert "预测分析表" in excerpt


def test_preview_snapshot_reads_pdf_once(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import seekfolio.library as library_module

    source = tmp_path / "single-read.pdf"
    write_pdf(source, ["SingleReadPage"])
    library.import_files([source])
    passage = library.store.first_passage(library.store.files()[0].id)
    assert passage is not None

    reads = 0
    original_read = library_module._read

    def counted_read(path: Path, info: os.stat_result) -> bytes:
        nonlocal reads
        reads += 1
        return original_read(path, info)

    monkeypatch.setattr(library_module, "_read", counted_read)
    verified, pdf_data = library.preview_snapshot(passage.chunk_id, passage.file.version)
    assert verified.chunk_id == passage.chunk_id
    assert pdf_data is not None and pdf_data.startswith(b"%PDF")
    assert reads == 1


def test_ocr_filters_low_confidence_noise_and_merges_same_line_boxes() -> None:
    from seekfolio.ocr import _clean_ocr_output

    txts = ("右栏正文", "左栏标题", "|||", "x", "噪声乱码", "第二行说明")
    scores = (0.95, 0.96, 0.99, 0.60, 0.35, 0.91)
    boxes = (
        [[220, 12], [380, 12], [380, 38], [220, 38]],
        [[20, 10], [160, 10], [160, 36], [20, 36]],
        [[400, 10], [420, 10], [420, 30], [400, 30]],
        [[430, 10], [445, 10], [445, 30], [430, 30]],
        [[20, 45], [120, 45], [120, 70], [20, 70]],
        [[20, 90], [200, 90], [200, 120], [20, 120]],
    )
    cleaned = _clean_ocr_output(txts, scores, boxes)
    assert cleaned == "左栏标题\t右栏正文\n第二行说明"


def test_pdf_ocr_handles_watermarked_scan_and_resumes_pending_pages(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scanned_page: Image.Image
) -> None:
    from pypdf import PdfReader

    native = tmp_path / "native.pdf"
    write_pdf(native, ["Native searchable page one content with plenty of real text"])
    watermark = tmp_path / "watermark.pdf"
    write_pdf(watermark, ["Page 2"])
    raster = BytesIO()
    scanned_page.save(raster, format="PDF")

    combo = tmp_path / "resumable.pdf"
    with PdfWriter() as writer:
        writer.append(native)
        merged_page = writer.add_page(PdfReader(BytesIO(raster.getvalue())).pages[0])
        merged_page.merge_page(PdfReader(watermark).pages[0])
        writer.append(BytesIO(raster.getvalue()))
        writer.write(combo)

    monkeypatch.setattr("seekfolio.documents.PDF_OCR_SECONDS", 0)
    partial = _pdf_document(combo.read_bytes())
    assert partial.pending_ocr_pages == (2, 3)
    assert "有 2 页未完成 OCR" in partial.notice
    assert [section.location for section in partial.sections] == ["第 1 页", "第 2 页"]

    monkeypatch.setattr("seekfolio.documents.PDF_OCR_SECONDS", 55)
    real_parse = DocumentParser.parse
    first_call = True

    def simulated_timeout_once(self: DocumentParser, data: bytes, extension: str) -> ParsedDocument:
        nonlocal first_call
        if first_call and extension == ".pdf":
            first_call = False
            return partial
        return real_parse(self, data, extension)

    monkeypatch.setattr(DocumentParser, "parse", simulated_timeout_once)
    library.import_files([combo])
    record = library.store.files()[0]
    assert record.status == "ready"
    assert record.ocr_pending_pages == "2,3"
    assert "未完成 OCR" in record.reason
    first_passage = library.store.first_passage(record.id)
    assert first_passage is not None

    library.retry(record.id)
    resumed = library.store.file(record.id)
    assert resumed is not None
    assert resumed.version == record.version
    assert resumed.ocr_pending_pages == ""
    assert resumed.reason == ""
    assert library.store.passage(first_passage.chunk_id, resumed.version) is not None
    hits = Search(library).find("SATURN TRANSIT", "keyword").hits
    assert len(hits) == 1 and hits[0].file.id == record.id
    with closing(sqlite3.connect(library.paths.database)) as connection:
        locations = [
            row[0]
            for row in connection.execute(
                "SELECT location FROM sections WHERE file_id = ? ORDER BY id", (record.id,)
            )
        ]
    assert "第 2 页 · OCR" in locations and "第 3 页 · OCR" in locations


def test_embedding_inputs_include_headings_and_read_legacy_v1_vectors(
    library: Library, tmp_path: Path
) -> None:
    from seekfolio.embeddings import DIMENSIONS, FINGERPRINT, LEGACY_FINGERPRINT, READ_FINGERPRINTS

    note = tmp_path / "课程笔记.md"
    note.write_text("# 第一章 进程调度\n\n" + "正文说明。" * 80, encoding="utf-8")
    library.import_files([note])
    scope = SearchScope(content_only=True)
    inputs = library.store.embedding_inputs(FINGERPRINT, scope, limit=10)
    assert inputs and "课程笔记.md" in inputs[0][1]
    assert inputs[0][1].count("第一章 进程调度") == 1

    chunk_id = inputs[0][0]
    dummy = b"\x00\x00\x80\x3f" * DIMENSIONS
    library.store.set_embeddings(LEGACY_FINGERPRINT, [(dummy, chunk_id)])
    rows = list(library.store.embeddings(READ_FINGERPRINTS, scope))
    assert len(rows) == 1 and rows[0][1] == chunk_id
    # Legacy v1 vector is still queued for background upgrade to v2.
    assert any(cid == chunk_id for cid, _ in library.store.embedding_inputs(FINGERPRINT, scope))
