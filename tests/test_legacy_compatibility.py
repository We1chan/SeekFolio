import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QLockFile

from seekfolio.config import AppPaths
from seekfolio.storage import LocalStore


def _check(data_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "seekfolio", "--check", "--data-dir", str(data_dir)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        timeout=20,
    )


def _create_store(path: Path, marker: str) -> LocalStore:
    path.parent.mkdir(parents=True, exist_ok=True)
    store = LocalStore(path)
    store.initialize()
    store.set_preference("compatibility-test", marker)
    return store


def test_old_database_with_open_wal_waits_then_migrates_safely(tmp_path: Path) -> None:
    root = tmp_path / "library"
    old = root / "filemind.sqlite3"
    store = _create_store(old, "old data")
    with closing(sqlite3.connect(old)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            "UPDATE preferences SET value = ? WHERE name = ?", ("wal data", "compatibility-test")
        )
        connection.commit()
        assert (root / "filemind.sqlite3-wal").exists()
        result = _check(root)
        assert result.returncode != 0
        assert old.exists()
        assert not (root / "seekfolio.sqlite3").exists()
        assert store.get_preference("compatibility-test") == "wal data"

    result = _check(root)
    assert result.returncode == 0, result.stderr
    assert not old.exists()
    migrated = LocalStore(root / "seekfolio.sqlite3")
    assert migrated.get_preference("compatibility-test") == "wal data"


def test_two_database_names_are_reported_without_opening_either(tmp_path: Path) -> None:
    root = tmp_path / "library"
    old = _create_store(root / "filemind.sqlite3", "old data")
    new = _create_store(root / "seekfolio.sqlite3", "new data")
    result = _check(root)
    assert result.returncode != 0
    assert "filemind.sqlite3" in result.stderr and "seekfolio.sqlite3" in result.stderr
    assert old.get_preference("compatibility-test") == "old data"
    assert new.get_preference("compatibility-test") == "new data"
    assert not (root / "filemind.lock").exists()
    assert not (root / "seekfolio.lock").exists()


def test_old_application_lock_blocks_diagnostic_database_writes(tmp_path: Path) -> None:
    root = tmp_path / "library"
    root.mkdir()
    old_lock = QLockFile(str(root / "filemind.lock"))
    assert old_lock.tryLock(0)
    try:
        result = _check(root)
        assert result.returncode != 0
        assert "FileMind" in result.stderr
        assert not (root / "seekfolio.sqlite3").exists()
        assert (root / "filemind.lock").exists()
    finally:
        old_lock.unlock()


def test_installed_default_uses_legacy_directory_when_only_old_library_exists(
    tmp_path: Path, monkeypatch
) -> None:
    import seekfolio.config as config

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(config, "checkout_data_dir", lambda: None)
    old_root = tmp_path / "FileMind"
    old_root.mkdir()
    (old_root / "filemind.sqlite3").touch()
    assert AppPaths.resolve().root == old_root.resolve()


def test_ambiguous_installed_defaults_require_an_explicit_directory(tmp_path: Path) -> None:
    old_root = tmp_path / "FileMind"
    new_root = tmp_path / "SeekFolio"
    _create_store(old_root / "filemind.sqlite3", "old data")
    _create_store(new_root / "seekfolio.sqlite3", "new data")
    program = (
        "import seekfolio.config as c; c.checkout_data_dir = lambda: None; "
        "from seekfolio.__main__ import main; raise SystemExit(main(['--check']))"
    )
    result = subprocess.run(
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=dict(os.environ, LOCALAPPDATA=str(tmp_path), PYTHONIOENCODING="utf-8"),
        timeout=20,
    )
    assert result.returncode != 0
    assert "--data-dir" in result.stderr

    # An explicit choice remains usable even while both default libraries exist.
    program = (
        "import seekfolio.config as c; c.checkout_data_dir = lambda: None; "
        "from seekfolio.__main__ import main; "
        "import sys; raise SystemExit(main(['--check', '--data-dir', sys.argv[1]]))"
    )
    chosen = subprocess.run(
        [sys.executable, "-c", program, str(old_root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=dict(os.environ, LOCALAPPDATA=str(tmp_path), PYTHONIOENCODING="utf-8"),
        timeout=20,
    )
    assert chosen.returncode == 0, chosen.stderr
    assert (old_root / "seekfolio.sqlite3").is_file()
    assert not (old_root / "filemind.sqlite3").exists()


def test_disabling_login_startup_is_allowed_when_default_libraries_conflict(monkeypatch) -> None:
    from seekfolio import __main__ as entry
    from seekfolio.config import LibraryConflictError

    def conflict():
        raise LibraryConflictError("two default libraries")

    calls = []
    monkeypatch.setattr(entry, "check_default_library", conflict)
    monkeypatch.setattr(entry, "set_startup", calls.append)
    assert entry.main(["--disable-startup"]) == 0
    assert calls == [False]


@pytest.mark.skipif(os.name != "nt", reason="Windows login startup")
@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ('"C:\\Program Files\\Python\\pythonw.exe" -m filemind --tray', True),
        ('"C:\\Program Files\\Python\\pythonw.exe" -m seekfolio --tray', False),
        ('"C:\\Program Files\\Python\\pythonw.exe" -m filemind2 --tray', False),
        ('"C:\\Program Files\\Python\\pythonw.exe" -m filemind', False),
    ],
)
def test_detects_only_legacy_background_startup_command(
    monkeypatch, command: str, expected: bool
) -> None:
    import seekfolio.windows as windows

    class Key:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    fake = SimpleNamespace(
        HKEY_CURRENT_USER=1,
        OpenKey=lambda *_: Key(),
        QueryValueEx=lambda _, name: (command, 1) if name == "FileMind" else ("", 1),
    )
    monkeypatch.setitem(sys.modules, "winreg", fake)
    assert windows.legacy_startup_registered() is expected
