from dataclasses import replace
from pathlib import Path

import pytest

from samples.materialize import write_pdf
from seekfolio.library import FileAccessError, Library


@pytest.mark.parametrize("extension", [".txt", ".pdf"])
@pytest.mark.parametrize(
    "entry", ["preview", "preview_file", "preview_source", "preview_file_source"]
)
def test_preview_rejects_reindexed_passage_during_file_read(
    library: Library,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extension: str,
    entry: str,
) -> None:
    path = tmp_path / ("source" + extension)
    if extension == ".pdf":
        write_pdf(path, ["Reference text"])
    else:
        path.write_text("Reference text", encoding="utf-8")
    library.import_files([path])
    file = library.store.files()[0]
    passage = library.store.first_passage(file.id)
    assert passage is not None
    method = (
        "pdf_snapshot" if extension == ".pdf" and entry.endswith("source") else "_preview_current"
    )
    original = getattr(library, method)

    def reindex_after_read(record):
        value = original(record)
        library.retry(file.id)
        assert library.store.passage(passage.chunk_id, file.version) is None
        return value

    monkeypatch.setattr(library, method, reindex_after_read)
    with pytest.raises(FileAccessError, match="刷新"):
        if entry == "preview":
            library.preview(passage.chunk_id, file.version)
        elif entry == "preview_file":
            library.preview_file(file.id)
        elif entry == "preview_source":
            library.preview_source(passage.chunk_id, file.version)
        else:
            library.preview_file_source(file.id)


@pytest.mark.parametrize(
    "field", ["chunk_id", "file_id", "version", "text", "start", "end", "location"]
)
def test_preview_rejects_changed_passage_fields(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    path = tmp_path / "source.txt"
    path.write_text("Reference text with extra context", encoding="utf-8")
    library.import_files([path])
    file = library.store.files()[0]
    original = library.store.first_passage(file.id)
    assert original is not None
    changed = {
        "chunk_id": lambda: replace(original, chunk_id=original.chunk_id + 1),
        "file_id": lambda: replace(original, file=replace(file, id=file.id + 1)),
        "version": lambda: replace(original, file=replace(file, version=file.version + 1)),
        "text": lambda: replace(original, section_text=original.section_text + " changed"),
        "start": lambda: replace(original, start=original.start + 1),
        "end": lambda: replace(original, end=original.end - 1),
        "location": lambda: replace(original, location="another location"),
    }[field]()
    calls = 0

    def passage(_chunk_id, _version):
        nonlocal calls
        calls += 1
        return original if calls == 1 else changed

    monkeypatch.setattr(library.store, "passage", passage)
    with pytest.raises(FileAccessError, match="刷新"):
        library.preview_source(original.chunk_id, file.version)
