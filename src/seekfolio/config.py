"""应用数据路径。"""

import hashlib
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Self

LEGACY_DATABASE = "filemind.sqlite3"


class LegacyDatabaseInUse(OSError):
    def __init__(self) -> None:
        super().__init__(
            "无法把旧版 FileMind 的数据库改为新文件名。请先退出旧版 FileMind，再启动 SeekFolio。"
        )


def checkout_data_dir() -> Path | None:
    if getattr(sys, "frozen", False):
        return None
    project = Path(__file__).resolve().parents[2]
    if (project / "pyproject.toml").is_file() and (project / "src" / "seekfolio").is_dir():
        return project / "data"
    return None


def installed_data_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    return Path(local_app_data) / "SeekFolio"


def legacy_installed_data_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    return Path(local_app_data) / "FileMind"


class LibraryConflictError(OSError):
    """More than one existing library needs an explicit choice."""


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _has_database(root: Path) -> bool:
    return any(_present(root / name) for name in ("filemind.sqlite3", "seekfolio.sqlite3"))


def _model_digest(path: Path, signature: tuple[int, ...], digest: str) -> bool:
    try:
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            actual = (before.st_size, before.st_mtime_ns, before.st_ino)
            if actual != (signature[0], signature[1], signature[3]):
                return False
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                return False
            # Recheck the bytes after hashing: on filesystems with coarse clock
            # resolution, a same-size rewrite can leave every timestamp unchanged.
            stream.seek(0)
            valid = hashlib.file_digest(stream, "sha256").hexdigest() == digest
            after = os.fstat(stream.fileno())
            current = path.stat()
            if (
                (after.st_size, after.st_mtime_ns, after.st_ino) != actual
                or not os.path.samestat(after, current)
                or (signature[-1] and _change_time(path) != signature[-1])
            ):
                return False
            return valid
    except OSError:
        return False


def _change_time(path: Path) -> int | None:
    if os.name != "nt":
        return path.stat().st_ctime_ns
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class FileBasicInfo(ctypes.Structure):
        _fields_ = [
            ("creation", ctypes.c_longlong),
            ("access", ctypes.c_longlong),
            ("write", ctypes.c_longlong),
            ("change", ctypes.c_longlong),
            ("attributes", wintypes.DWORD),
        ]

    # Windows st_ctime is creation time. FileBasicInfo includes metadata change
    # time even when a writer restores last-write time after replacing content.
    # https://learn.microsoft.com/windows/win32/api/winbase/ns-winbase-file_basic_info
    try:
        with path.open("rb") as stream:
            info = FileBasicInfo()
            get_info = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
            get_info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            get_info.restype = wintypes.BOOL
            if not get_info(
                msvcrt.get_osfhandle(stream.fileno()), 0, ctypes.byref(info), ctypes.sizeof(info)
            ):
                return None
            return info.change or None
    except OSError:
        return None


def _valid_model_file(path: Path, size: int, digest: str) -> bool:
    try:
        stat = path.stat()
        if stat.st_size != size:
            return False
        change_time = _change_time(path)
        signature = (
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
            stat.st_ino,
            change_time or 0,
        )
        # Filesystems can assign the same change time to consecutive writes, so
        # even a complete metadata match cannot validate cached file contents.
        return _model_digest(path, signature, digest)
    except OSError:
        return False


def check_default_library() -> None:
    if (
        checkout_data_dir() is None
        and _has_database(installed_data_dir())
        and _has_database(legacy_installed_data_dir())
    ):
        raise LibraryConflictError(
            "FileMind 和 SeekFolio 的默认目录都包含资料库。"
            "请先备份并核对两个目录，再使用 --data-dir 指定要打开的资料库。"
        )


@dataclass(frozen=True, slots=True)
class AppPaths:
    root: Path

    @classmethod
    def resolve(cls, data_dir: Path | None = None) -> Self:
        if data_dir is None:
            checkout = checkout_data_dir()
            if checkout is not None:
                data_dir = checkout / "library"
            else:
                data_dir = installed_data_dir()
                legacy = legacy_installed_data_dir()
                if not _has_database(data_dir) and _has_database(legacy):
                    data_dir = legacy
        return cls(data_dir.expanduser().resolve())

    @property
    def database(self) -> Path:
        current = self.root / "seekfolio.sqlite3"
        legacy = self.root / "filemind.sqlite3"
        if _present(current) and _present(legacy):
            raise LibraryConflictError(
                f"数据目录 {self.root} 同时包含 filemind.sqlite3 和 seekfolio.sqlite3。"
                "请先备份并核对两个数据库，再将不使用的数据库及其 WAL 文件移至安全位置。"
            )
        return current

    @property
    def workspace(self) -> Path:
        return self.root / "workspace"

    @property
    def local_model(self) -> Path:
        return self.root / "models" / "bge-small-zh-v1.5.onnx"

    @property
    def local_image_model(self) -> Path:
        return self.root / "models" / "mobilenetv3-small.onnx"

    def _model_selection(
        self, local: Path, files: tuple[tuple[str, int, str], ...], label: str
    ) -> tuple[Path, str, bool | None]:
        if not getattr(sys, "frozen", False):
            return local, "", None
        bundled = Path(sys._MEIPASS) / "seekfolio" / "resources" / "models" / local.name

        def valid(base: Path) -> bool:
            return all(
                _valid_model_file(base.with_suffix(suffix), size, digest)
                for suffix, size, digest in files
            )

        if valid(local):
            return local, "", True
        if valid(bundled):
            notice = f"本地{label}未通过校验，已使用内置模型" if _present(local) else ""
            return bundled, notice, True
        present = _present(local) or _present(bundled)
        return local, f"{label}未通过校验或不可用" if present else "", False

    def model_selection(self) -> tuple[Path, str, bool | None]:
        from seekfolio.embeddings import MODEL_BYTES, MODEL_SHA256

        return self._model_selection(
            self.local_model, ((".onnx", MODEL_BYTES, MODEL_SHA256),), "语义模型"
        )

    def image_model_selection(self) -> tuple[Path, str, bool | None]:
        from seekfolio.image_labels import (
            _CONFIG_BYTES,
            _CONFIG_SHA256,
            _MODEL_BYTES,
            _MODEL_SHA256,
        )

        return self._model_selection(
            self.local_image_model,
            ((".onnx", _MODEL_BYTES, _MODEL_SHA256), (".json", _CONFIG_BYTES, _CONFIG_SHA256)),
            "图片模型",
        )

    @property
    def model(self) -> Path:
        return self.model_selection()[0]

    @property
    def model_notice(self) -> str:
        return self.model_selection()[1]

    @property
    def model_valid(self) -> bool | None:
        return self.model_selection()[2]

    @property
    def image_model(self) -> Path:
        return self.image_model_selection()[0]

    @property
    def image_model_notice(self) -> str:
        return self.image_model_selection()[1]

    @property
    def image_model_valid(self) -> bool | None:
        return self.image_model_selection()[2]

    @property
    def temporary(self) -> Path:
        return self.root / "tmp"

    @property
    def bytecode(self) -> Path:
        return (checkout_data_dir() or self.root) / "cache" / "python"

    def prepare(self) -> None:
        self.workspace.mkdir(parents=True, exist_ok=True)

    def adopt_legacy_database(self) -> None:
        """没有其他连接时，把旧版数据库改为当前文件名。"""
        legacy = self.root / LEGACY_DATABASE
        if self.database.exists() or not legacy.is_file():
            return
        try:
            # 最后一个连接关闭时，SQLite 会合并并删除 -wal 和 -shm。
            with closing(sqlite3.connect(legacy)) as connection:
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            busy = any(legacy.with_name(legacy.name + end).exists() for end in ("-wal", "-shm"))
            if not busy:
                legacy.rename(self.database)
        except (OSError, sqlite3.Error) as error:
            raise LegacyDatabaseInUse from error
        if busy:
            raise LegacyDatabaseInUse

    def use_local_temp(self) -> None:
        self.temporary.mkdir(parents=True, exist_ok=True)
        directory = str(self.temporary)
        os.environ.update(TEMP=directory, TMP=directory, TMPDIR=directory)
        tempfile.tempdir = directory
        cache = str(self.bytecode)
        os.environ["PYTHONPYCACHEPREFIX"] = cache
        sys.pycache_prefix = cache
