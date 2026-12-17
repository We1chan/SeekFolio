from pathlib import Path

import pytest

from seekfolio.library import Library
from seekfolio.search import Search


def test_legacy_installed_application_data_is_excluded(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = tmp_path / "LocalAppData"
    legacy = local / "FileMind" / "workspace"
    legacy.mkdir(parents=True)
    (legacy / "old-notes.txt").write_text("LegacyPrivateIndexNeedle", encoding="utf-8")
    (local / "normal.txt").write_text("RegularFileIndexNeedle", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    updated = Library(library.paths, library.store)

    updated.link_directory(local)
    assert [file.name for file in updated.store.files()] == ["normal.txt"]
    assert Search(updated).find("RegularFileIndexNeedle", "keyword").hits
    assert not Search(updated).find("LegacyPrivateIndexNeedle", "keyword").hits
    assert (legacy / "old-notes.txt").is_file()
