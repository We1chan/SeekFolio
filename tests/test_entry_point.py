import io
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from time import monotonic, sleep

import pytest
from PySide6.QtCore import QLockFile

from seekfolio import __version__, windows
from seekfolio.config import LEGACY_DATABASE, AppPaths, LegacyDatabaseInUse
from seekfolio.storage import SCHEMA_VERSION, LocalStore


def test_console_messages_survive_non_chinese_encoding(tmp_path: Path, monkeypatch) -> None:
    from seekfolio import __main__ as entry

    output = io.BytesIO()
    errors = io.BytesIO()
    stdout = io.TextIOWrapper(output, encoding="cp1252", write_through=True)
    stderr = io.TextIOWrapper(errors, encoding="cp1252", write_through=True)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setattr(entry, "install_model", lambda _: None)

    assert entry.main(["--install-model", "--data-dir", str(tmp_path)]) == 0
    assert entry.report_startup_error(None, "无法启动") == 1
    assert b"\\u" in output.getvalue()
    assert b"\\u" in errors.getvalue()


def test_startup_check_reports_initialized_local_database(tmp_path: Path) -> None:
    data_dir = tmp_path / "诊断 数据"
    process = subprocess.run(
        [sys.executable, "-m", "seekfolio", "--check", "--data-dir", str(data_dir)],
        capture_output=True,
        check=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )

    assert json.loads(process.stdout) == {
        "version": __version__,
        "sqlite_version": sqlite3.sqlite_version,
        "schema_version": SCHEMA_VERSION,
        "fts5_available": True,
    }
    assert (data_dir / "seekfolio.sqlite3").is_file()
    assert (data_dir / "workspace").is_dir()


def test_startup_adopts_the_legacy_database(tmp_path: Path) -> None:
    data_dir = tmp_path / "旧版 资料库"
    data_dir.mkdir()
    legacy = data_dir / LEGACY_DATABASE
    LocalStore(legacy).initialize()
    with closing(sqlite3.connect(legacy)) as connection, connection:
        connection.execute("CREATE TABLE legacy_marker (value TEXT)")
        connection.execute("INSERT INTO legacy_marker VALUES ('保留')")

    subprocess.run(
        [sys.executable, "-m", "seekfolio", "--check", "--data-dir", str(data_dir)],
        capture_output=True,
        check=True,
        timeout=15,
    )

    assert not legacy.exists()
    with closing(sqlite3.connect(data_dir / "seekfolio.sqlite3")) as connection:
        assert connection.execute("SELECT value FROM legacy_marker").fetchall() == [("保留",)]


def test_legacy_database_in_use_is_left_in_place(tmp_path: Path) -> None:
    paths = AppPaths(tmp_path)
    legacy = tmp_path / LEGACY_DATABASE
    LocalStore(legacy).initialize()
    with closing(sqlite3.connect(legacy)) as holder:
        holder.execute("SELECT count(*) FROM sqlite_master").fetchone()
        with pytest.raises(LegacyDatabaseInUse):
            paths.adopt_legacy_database()

    assert legacy.is_file()
    assert not paths.database.exists()


class FakeRegistry:
    HKEY_CURRENT_USER = object()
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self, values: dict[str, str]) -> None:
        self.values = dict(values)

    @contextmanager
    def OpenKey(self, root: object, path: str, *_: object, **__: object) -> Iterator[None]:
        yield None

    CreateKeyEx = OpenKey

    def QueryValueEx(self, key: None, name: str) -> tuple[str, int]:
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name], self.REG_SZ

    def SetValueEx(self, key: None, name: str, reserved: int, kind: int, value: str) -> None:
        self.values[name] = value

    def DeleteValue(self, key: None, name: str) -> None:
        if name not in self.values:
            raise FileNotFoundError(name)
        del self.values[name]


@pytest.mark.skipif(os.name != "nt", reason="登录启动项只适用于 Windows")
def test_legacy_startup_entry_is_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = FakeRegistry({"FileMind": "pythonw.exe -m filemind --tray", "Other": "其他"})
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(windows, "startup_command", lambda: "pythonw.exe -m seekfolio --tray")

    windows.replace_legacy_startup()
    assert registry.values == {"SeekFolio": "pythonw.exe -m seekfolio --tray", "Other": "其他"}

    windows.replace_legacy_startup()
    assert registry.values == {"SeekFolio": "pythonw.exe -m seekfolio --tray", "Other": "其他"}

    windows.set_startup(False)
    assert registry.values == {"Other": "其他"}


def test_second_launch_is_accepted_while_library_opens(tmp_path: Path) -> None:
    program = """
import sys
from pathlib import Path
from time import monotonic, sleep

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QSystemTrayIcon

from seekfolio import __main__ as entry

root = Path(sys.argv[1])
primary = sys.argv[2] == 'primary'
if primary:
    initialize = entry.LocalStore.initialize

    def slow_initialize(store):
        (root / 'opening').touch()
        deadline = monotonic() + 30
        while not (root / 'continue').exists():
            if monotonic() >= deadline:
                raise TimeoutError('test did not release startup')
            sleep(0.02)
        return initialize(store)

    reveal = entry.MainWindow.reveal

    def record_reveal(window):
        result = reveal(window)
        (root / 'revealed').write_text(str(result), encoding='ascii')
        QTimer.singleShot(0, window.quit)
        return result

    entry.LocalStore.initialize = slow_initialize
    entry.MainWindow.reveal = record_reveal
    QSystemTrayIcon.isSystemTrayAvailable = staticmethod(lambda: True)
    QSystemTrayIcon.show = lambda _: None

def report_error(app, message):
    print(message, file=sys.stderr)
    return 1

entry.report_startup_error = report_error
args = ['--data-dir', str(root / 'library')]
if primary:
    args.append('--tray')
raise SystemExit(entry.main(args))
"""
    command = [sys.executable, "-c", program, str(tmp_path)]
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8")
    with subprocess.Popen(
        [*command, "primary"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env
    ) as primary:
        try:
            deadline = monotonic() + 20
            while not (tmp_path / "opening").exists() and primary.poll() is None:
                assert monotonic() < deadline, "First launch did not begin opening the library"
                sleep(0.025)
            assert (tmp_path / "opening").exists()

            old_lock = QLockFile(str(tmp_path / "library" / "filemind.lock"))
            assert not old_lock.tryLock(0)

            second = subprocess.run(
                [*command, "secondary"], capture_output=True, timeout=12, env=env
            )
            assert second.returncode == 0, second.stderr.decode("utf-8", errors="replace")
            assert not (tmp_path / "revealed").exists()

            (tmp_path / "continue").touch()
            _, errors = primary.communicate(timeout=20)
            assert primary.returncode == 0, errors.decode("utf-8", errors="replace")
            assert (tmp_path / "revealed").read_text(encoding="ascii") == "True"
            assert not (tmp_path / "library" / "seekfolio.lock").exists()
            assert not (tmp_path / "library" / "filemind.lock").exists()
        finally:
            if primary.poll() is None:
                primary.kill()
                primary.communicate()
