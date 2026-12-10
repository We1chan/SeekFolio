"""应用数据路径。"""

import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Self

# 项目原名 FileMind，旧资料库仍使用这个数据库文件名。
LEGACY_DATABASE = "filemind.sqlite3"


class LegacyDatabaseInUse(OSError):
    def __init__(self) -> None:
        super().__init__(
            "无法把旧版 FileMind 的数据库改为新文件名。请先退出旧版 FileMind，再启动 SeekFolio。"
        )


def checkout_data_dir() -> Path | None:
    project = Path(__file__).resolve().parents[2]
    if (project / "pyproject.toml").is_file() and (project / "src" / "seekfolio").is_dir():
        return project / "data"
    return None


def installed_data_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    return Path(local_app_data) / "SeekFolio"


@dataclass(frozen=True, slots=True)
class AppPaths:
    root: Path

    @classmethod
    def resolve(cls, data_dir: Path | None = None) -> Self:
        if data_dir is None:
            checkout = checkout_data_dir()
            data_dir = checkout / "library" if checkout is not None else installed_data_dir()
        return cls(data_dir.expanduser().resolve())

    @property
    def database(self) -> Path:
        return self.root / "seekfolio.sqlite3"

    @property
    def workspace(self) -> Path:
        return self.root / "workspace"

    @property
    def model(self) -> Path:
        return self.root / "models" / "bge-small-zh-v1.5.onnx"

    @property
    def image_model(self) -> Path:
        return self.root / "models" / "mobilenetv3-small.onnx"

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
