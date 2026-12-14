"""SQLite migrations, library records and versioned passages."""

import hashlib
import json
import sqlite3
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from seekfolio.documents import (
    LEGACY_OFFICE_EXTENSIONS,
    SHEET_EXTENSIONS,
    WORD_EXTENSIONS,
    Section,
    file_extension,
)
from seekfolio.image_labels import image_label_keywords
from seekfolio.text_index import TextChunk, catalog_terms, significant_terms

SCHEMA_VERSION = 10
OFFICE_PARSER_VERSION = 1
RECHUNKED_EXTENSIONS = (*WORD_EXTENSIONS, *SHEET_EXTENSIONS, *LEGACY_OFFICE_EXTENSIONS)
_LIBRARY_SCHEMA = (
    """CREATE TABLE sources (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT NOT NULL,
        path_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'pending',
        reason TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_id INTEGER REFERENCES sources(id) ON DELETE CASCADE,
        relative_path TEXT NOT NULL,
        path_key TEXT NOT NULL,
        name TEXT NOT NULL,
        extension TEXT NOT NULL,
        import_from TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        reason TEXT NOT NULL DEFAULT '',
        sha256 TEXT,
        version INTEGER NOT NULL DEFAULT 0,
        size INTEGER,
        modified_ns INTEGER,
        changed_ns INTEGER
    )""",
    "CREATE UNIQUE INDEX managed_path ON files(path_key) WHERE source_id IS NULL",
    "CREATE UNIQUE INDEX linked_path ON files(source_id, path_key) WHERE source_id IS NOT NULL",
    """CREATE TABLE sections (
        id INTEGER PRIMARY KEY,
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        location TEXT NOT NULL,
        text TEXT NOT NULL
    )""",
    "CREATE INDEX sections_file ON sections(file_id)",
    """CREATE TABLE chunks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        section_id INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE,
        start INTEGER NOT NULL,
        end INTEGER NOT NULL,
        location TEXT NOT NULL,
        name_terms TEXT NOT NULL,
        body_terms TEXT NOT NULL,
        model_fingerprint TEXT,
        vector BLOB
    )""",
    "CREATE INDEX chunks_section ON chunks(section_id)",
)
_FILES = "FROM files f LEFT JOIN sources src ON src.id = f.source_id"
_ORGANIZATION_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS file_tags (
        file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        tags TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS organization_plans (
        id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        digest TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS organization_moves (
        plan_id TEXT NOT NULL REFERENCES organization_plans(id),
        position INTEGER NOT NULL,
        file_id INTEGER NOT NULL REFERENCES files(id),
        origin TEXT NOT NULL,
        destination TEXT NOT NULL,
        version INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        identity TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending',
        reason TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (plan_id, position)
    )""",
    """CREATE INDEX IF NOT EXISTS organization_inflight ON organization_moves(file_id)
    WHERE state IN ('moving', 'undoing')""",
)
_PASSAGES = """
    FROM chunks c JOIN sections s ON s.id = c.section_id
    JOIN files f ON f.id = s.file_id LEFT JOIN sources src ON src.id = f.source_id
"""
_PASSAGE_COLUMNS = """
    f.*, src.path AS source_path, c.id AS chunk_id, c.location AS chunk_location,
    c.start, c.end, s.text AS section_text
"""


class UnsupportedSchemaError(RuntimeError):
    """当前程序无法打开该数据库版本。"""


@dataclass(frozen=True, slots=True)
class StorageStatus:
    schema_version: int
    fts5_available: bool


@dataclass(frozen=True, slots=True)
class Source:
    id: int
    path: str
    status: str
    reason: str


@dataclass(frozen=True, slots=True)
class FileRecord:
    id: int
    source_id: int | None
    source_path: str | None
    relative_path: str
    name: str
    extension: str
    import_from: str | None
    status: str
    reason: str
    sha256: str | None
    version: int
    size: int | None
    modified_ns: int | None
    changed_ns: int | None
    identity: str | None = None
    parser_version: int = 0
    image_label_version: int = 0
    image_labels: str = ""
    ocr_pending_pages: str = ""


@dataclass(frozen=True, slots=True)
class MoveItem:
    position: int
    file_id: int
    origin: str
    destination: str
    version: int
    sha256: str
    identity: str
    state: str = "pending"
    reason: str = ""


@dataclass(frozen=True, slots=True)
class PlanSummary:
    id: str
    created_at: str
    total: int
    pending: int
    undoable: int
    interrupted: int


@dataclass(frozen=True, slots=True)
class MovePlan:
    id: str
    digest: str
    items: tuple[MoveItem, ...]


def move_digest(items: tuple[MoveItem, ...]) -> str:
    payload = [
        (i.position, i.file_id, i.origin, i.destination, i.version, i.sha256, i.identity)
        for i in items
    ]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


def _migrate_move_plans(connection: sqlite3.Connection) -> None:
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'move_plans'"
    ).fetchone():
        return
    for plan_id, digest, created_at, plan_state in connection.execute(
        "SELECT id, digest, created_at, state FROM move_plans ORDER BY rowid"
    ):
        rows = connection.execute(
            """SELECT m.position, m.file_id, m.source, m.target, m.version, m.size,
                m.sha256, m.identity, m.state, m.reason, f.id
            FROM move_items m LEFT JOIN files f ON m.file_id = f.id
            WHERE m.plan_id = ? ORDER BY m.position""",
            (plan_id,),
        ).fetchall()
        steps = [tuple(row)[:8] for row in rows]
        payload = json.dumps((plan_id, steps), separators=(",", ":"), ensure_ascii=False)
        if not rows or any(row[-1] is None for row in rows):
            continue
        if hashlib.sha256(payload.encode("utf-8")).hexdigest() != digest:
            continue
        items = []
        for (
            position,
            file_id,
            origin,
            target,
            version,
            _,
            sha256,
            identity,
            state,
            reason,
            _,
        ) in rows:
            if state == "planned":
                state = "pending" if plan_state == "preview" else "failed"
                if state == "failed":
                    reason = "操作中断，尚未执行。"
            else:
                state = {"skipped": "failed", "undo_conflict": "undo_failed"}.get(state, state)
            items.append(
                MoveItem(
                    position, file_id, origin, target, version, sha256, identity, state, reason
                )
            )
        connection.execute(
            "INSERT INTO organization_plans VALUES (?, ?, ?)",
            (plan_id, created_at, move_digest(tuple(items))),
        )
        connection.executemany(
            """INSERT INTO organization_moves
            (plan_id, position, file_id, origin, destination, version, sha256, identity, state, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                (
                    plan_id,
                    i.position,
                    i.file_id,
                    i.origin,
                    i.destination,
                    i.version,
                    i.sha256,
                    i.identity,
                    i.state,
                    i.reason,
                )
                for i in items
            ),
        )


@dataclass(frozen=True, slots=True)
class Passage:
    file: FileRecord
    chunk_id: int
    location: str
    section_text: str
    start: int
    end: int

    @property
    def text(self) -> str:
        return self.section_text[self.start : self.end]


@dataclass(frozen=True, slots=True)
class SearchScope:
    extension: str | None = None
    source: str | None = None
    file_ids: tuple[int, ...] | None = None
    content_only: bool = False
    source_id: int | None = None
    extensions: tuple[str, ...] = ()
    content_hash: str | None = None

    def clause(self, *, catalog: bool = False) -> tuple[str, list[str | int]]:
        if catalog:
            conditions = ["f.status != 'missing'"]
        elif self.content_only:
            conditions = ["f.status = 'ready'"]
        else:
            conditions = ["f.status IN ('ready', 'cataloged')"]
        parameters: list[str | int] = []
        if self.extension is not None:
            conditions.append("f.extension = ?")
            parameters.append(self.extension)
        if self.extensions:
            conditions.append(f"f.extension IN ({','.join('?' for _ in self.extensions)})")
            parameters.extend(self.extensions)
        if self.source == "managed":
            conditions.append("f.source_id IS NULL")
        elif self.source == "linked":
            conditions.append("f.source_id IS NOT NULL")
        if self.source_id is not None:
            conditions.append("f.source_id = ?")
            parameters.append(self.source_id)
        if self.content_hash is not None:
            conditions.extend(("f.sha256 = ?", "f.size > 0"))
            parameters.append(self.content_hash)
        if self.file_ids is not None:
            if self.file_ids:
                conditions.append(f"f.id IN ({','.join('?' for _ in self.file_ids)})")
                parameters.extend(self.file_ids)
            else:
                conditions.append("0")
        return " AND ".join(conditions), parameters


@dataclass(slots=True)
class _VectorChanges:
    deleted: bool = False
    updated: tuple[int, ...] = ()


def _file(row: sqlite3.Row) -> FileRecord:
    columns = set(row.keys())
    return FileRecord(
        **{name: row[name] for name in FileRecord.__dataclass_fields__ if name in columns}
    )


def _passage(row: sqlite3.Row) -> Passage:
    return Passage(
        _file(row),
        row["chunk_id"],
        row["chunk_location"],
        row["section_text"],
        row["start"],
        row["end"],
    )


class LocalStore:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path
        self.fts5_available = False
        self._change_lock = Lock()
        self.organization_lock = Lock()
        self._catalog_revision = 0
        self._vector_revision = 0
        self._vector_updates: deque[tuple[int, tuple[int, ...]]] = deque(maxlen=64)

    @property
    def catalog_revision(self) -> int:
        return self._catalog_revision

    @property
    def vector_revision(self) -> int:
        with self._change_lock:
            return self._vector_revision

    def vector_updates_since(self, revision: int) -> tuple[int, set[int] | None]:
        with self._change_lock:
            current = self._vector_revision
            if revision == current:
                return current, set()
            if not self._vector_updates or revision < self._vector_updates[0][0] - 1:
                return current, None
            return current, {
                chunk_id
                for committed, chunk_ids in self._vector_updates
                if committed > revision
                for chunk_id in chunk_ids
            }

    def initialize(self) -> StorageStatus:
        with self._session() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("BEGIN IMMEDIATE")
            schema_version = connection.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= schema_version <= SCHEMA_VERSION:
                raise UnsupportedSchemaError(
                    f"当前 SeekFolio 无法打开数据库结构版本 {schema_version}。"
                    "请使用与该数据匹配的应用版本。"
                )
            if schema_version == 0:
                connection.execute(
                    "CREATE TABLE preferences (name TEXT PRIMARY KEY, value TEXT NOT NULL)"
                )
            if schema_version < 2:
                for statement in _LIBRARY_SCHEMA:
                    connection.execute(statement)
            if schema_version < 3:
                connection.execute(
                    "CREATE INDEX files_display_order ON files(name COLLATE NOCASE, id)"
                )
                connection.execute("CREATE INDEX files_by_status ON files(status)")
            if schema_version < 4:
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS files_by_hash ON files(sha256) WHERE sha256 IS NOT NULL"
                )
                connection.execute(
                    "ALTER TABLE files ADD COLUMN parser_version INTEGER NOT NULL DEFAULT 0"
                )
                connection.execute(
                    "ALTER TABLE sections ADD COLUMN heading TEXT NOT NULL DEFAULT ''"
                )
            if schema_version < 8:
                old_tags = any(
                    column[1] == "tag"
                    for column in connection.execute("PRAGMA table_info(file_tags)")
                )
                if old_tags:
                    connection.execute("ALTER TABLE file_tags RENAME TO legacy_file_tags")
                for statement in _ORGANIZATION_SCHEMA:
                    connection.execute(statement)
                if old_tags:
                    rows = connection.execute(
                        """SELECT file_id, tag FROM legacy_file_tags
                        ORDER BY file_id, tag COLLATE NOCASE, tag"""
                    )
                    tags: dict[int, list[str]] = {}
                    for file_id, tag in rows:
                        tags.setdefault(file_id, []).append(tag)
                    connection.executemany(
                        "INSERT INTO file_tags(file_id, tags) VALUES (?, ?)",
                        (
                            (file_id, json.dumps(values, ensure_ascii=False))
                            for file_id, values in tags.items()
                        ),
                    )
                    connection.execute("DROP TABLE legacy_file_tags")
                _migrate_move_plans(connection)
            if schema_version < 9:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(files)")}
                if "image_label_version" not in columns:
                    connection.execute(
                        "ALTER TABLE files ADD COLUMN image_label_version INTEGER NOT NULL DEFAULT 0"
                    )
                if "image_labels" not in columns:
                    connection.execute(
                        "ALTER TABLE files ADD COLUMN image_labels TEXT NOT NULL DEFAULT ''"
                    )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS image_label_terms (
                        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                        term TEXT NOT NULL,
                        PRIMARY KEY (term, file_id)
                    ) WITHOUT ROWID"""
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS image_label_terms_by_file ON image_label_terms(file_id)"
                )
            if schema_version < 10:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(files)")}
                if "ocr_pending_pages" not in columns:
                    connection.execute(
                        "ALTER TABLE files ADD COLUMN ocr_pending_pages TEXT NOT NULL DEFAULT ''"
                    )
            if schema_version < SCHEMA_VERSION:
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            if not any(
                row[1] == "identity" for row in connection.execute("PRAGMA table_info(files)")
            ):
                connection.execute("ALTER TABLE files ADD COLUMN identity TEXT")
            connection.execute("CREATE INDEX IF NOT EXISTS files_by_source ON files(source_id, id)")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS chunks_pending_embedding ON chunks(id) WHERE vector IS NULL"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS chunks_by_embedding_model ON chunks(model_fingerprint, id)"
            )

            try:
                connection.execute("CREATE VIRTUAL TABLE temp.fts5_probe USING fts5(content)")
            except sqlite3.OperationalError as error:
                if str(error) != "no such module: fts5":
                    raise
                self.fts5_available = False
                return StorageStatus(SCHEMA_VERSION, fts5_available=False)

            has_fts = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'chunk_fts'"
            ).fetchone()
            dirty = connection.execute(
                "SELECT 1 FROM preferences WHERE name = 'fts5_dirty'"
            ).fetchone()
            if not has_fts or dirty:
                connection.execute("DROP TABLE IF EXISTS chunk_fts")
                connection.execute(
                    "CREATE VIRTUAL TABLE chunk_fts USING fts5(name_terms, body_terms)"
                )
                connection.execute(
                    "INSERT INTO chunk_fts(rowid, name_terms, body_terms) "
                    "SELECT id, name_terms, body_terms FROM chunks"
                )
                connection.execute("DELETE FROM preferences WHERE name = 'fts5_dirty'")
            has_catalog = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'file_catalog'"
            ).fetchone()
            if not has_catalog or dirty:
                connection.execute("DROP TABLE IF EXISTS file_catalog")
                connection.execute(
                    "CREATE VIRTUAL TABLE file_catalog USING fts5(name_terms, path_terms)"
                )
                connection.executemany(
                    "INSERT INTO file_catalog(rowid, name_terms, path_terms) VALUES (?, ?, ?)",
                    (
                        (
                            row[0],
                            catalog_terms(row[1]),
                            catalog_terms(row[2]) if row[3] is not None else "",
                        )
                        for row in connection.execute(
                            "SELECT id, name, relative_path, source_id FROM files"
                        )
                    ),
                )

        self.fts5_available = True
        return StorageStatus(SCHEMA_VERSION, fts5_available=True)

    def get_preference(self, name: str) -> str | None:
        with self._session() as connection:
            row = connection.execute(
                "SELECT value FROM preferences WHERE name = ?", (name,)
            ).fetchone()
        return row[0] if row else None

    def set_preference(self, name: str, value: str) -> None:
        with self._session() as connection:
            connection.execute(
                """
                INSERT INTO preferences (name, value) VALUES (?, ?)
                ON CONFLICT(name) DO UPDATE SET value = excluded.value
                """,
                (name, value),
            )

    def sources(self) -> list[Source]:
        with self._session() as connection:
            return [
                Source(*row)
                for row in connection.execute(
                    "SELECT id, path, status, reason FROM sources ORDER BY path"
                )
            ]

    def register_source(self, path: Path, path_key: str) -> int:
        with self._session(catalog_change=True) as connection:
            connection.execute(
                "INSERT INTO sources(path, path_key) VALUES (?, ?) ON CONFLICT DO NOTHING",
                (str(path), path_key),
            )
            return connection.execute(
                "SELECT id FROM sources WHERE path_key = ?", (path_key,)
            ).fetchone()[0]

    def update_source(self, source_id: int, status: str, reason: str = "") -> None:
        with self._session(catalog_change=True) as connection:
            connection.execute(
                "UPDATE sources SET status = ?, reason = ? WHERE id = ? AND (status IS NOT ? OR reason IS NOT ?)",
                (status, reason, source_id, status, reason),
            )

    def remove_source(self, source_id: int) -> None:
        changes = _VectorChanges()
        with self._session(catalog_change=True, vector_changes=changes) as connection:
            connection.execute("BEGIN IMMEDIATE")
            changes.deleted = self._has_vectors(
                connection, "SELECT id FROM files WHERE source_id = ?", (source_id,)
            )
            if self.fts5_available:
                connection.execute(
                    "DELETE FROM file_catalog WHERE rowid IN (SELECT id FROM files WHERE source_id = ?)",
                    (source_id,),
                )
                connection.execute(
                    """DELETE FROM chunk_fts WHERE rowid IN (
                    SELECT c.id FROM chunks c JOIN sections s ON s.id = c.section_id
                    JOIN files f ON f.id = s.file_id WHERE f.source_id = ?
                )""",
                    (source_id,),
                )
            else:
                connection.execute("INSERT OR IGNORE INTO preferences VALUES ('fts5_dirty', '1')")
            connection.execute("DELETE FROM sources WHERE id = ?", (source_id,))

    def remove_linked_files(self, file_ids: list[int]) -> None:
        if not file_ids:
            return
        changes = _VectorChanges()
        with self._session(catalog_change=True, vector_changes=changes) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("CREATE TEMP TABLE excluded_files (id INTEGER PRIMARY KEY)")
            connection.executemany(
                "INSERT INTO excluded_files SELECT id FROM files WHERE id = ? AND source_id IS NOT NULL",
                ((file_id,) for file_id in file_ids),
            )
            changes.deleted = self._has_vectors(connection, "SELECT id FROM excluded_files")
            if self.fts5_available:
                connection.execute("DELETE FROM file_catalog WHERE rowid IN excluded_files")
                connection.execute(
                    """DELETE FROM chunk_fts WHERE rowid IN (
                        SELECT c.id FROM sections s JOIN chunks c ON c.section_id = s.id
                        WHERE s.file_id IN excluded_files
                    )"""
                )
            else:
                connection.execute("INSERT OR IGNORE INTO preferences VALUES ('fts5_dirty', '1')")
            connection.execute("DELETE FROM files WHERE id IN excluded_files")

    def files(
        self, *, limit: int = -1, offset: int = 0, name: str = "", status: str | None = None
    ) -> list[FileRecord]:
        filters, values = [], []
        if name:
            filters.append(
                "(instr(lower(f.name), lower(?)) > 0 OR instr(lower(f.relative_path), lower(?)) > 0)"
            )
            values.extend((name, name))
        if status == "tasks":
            filters.append(
                "(f.status IN ('failed', 'ocr', 'empty', 'pending', 'missing') "
                "OR (f.status = 'ready' AND f.reason != ''))"
            )
        elif status == "searchable":
            filters.append("f.status NOT IN ('missing', 'failed')")
        where = f"WHERE {' AND '.join(filters)}" if filters else ""
        with self._session() as connection:
            rows = connection.execute(
                f"SELECT f.*, src.path AS source_path {_FILES} {where} "
                "ORDER BY f.name COLLATE NOCASE, f.id LIMIT ? OFFSET ?",
                (*values, limit, offset),
            )
            return [_file(row) for row in rows]

    def counts(self) -> tuple[int, int]:
        with self._session() as connection:
            return tuple(
                connection.execute(
                    "SELECT count(*), count(*) FILTER (WHERE status IN ('ready', 'cataloged')) FROM files"
                ).fetchone()
            )

    def source_files(self, source_id: int | None) -> dict[str, FileRecord]:
        with self._session() as connection:
            rows = connection.execute(
                f"SELECT f.*, src.path AS source_path {_FILES} WHERE f.source_id IS ?", (source_id,)
            )
            return {row["path_key"]: _file(row) for row in rows}

    def source_batch(self, source_id: int, after: int) -> list[FileRecord]:
        with self._session() as connection:
            rows = connection.execute(
                f"SELECT f.*, src.path AS source_path {_FILES} "
                "WHERE f.source_id = ? AND f.id > ? AND f.status != 'missing' ORDER BY f.id LIMIT 64",
                (source_id, after),
            )
            return [_file(row) for row in rows]

    def file_at(self, source_id: int | None, key: str) -> FileRecord | None:
        with self._session() as connection:
            row = connection.execute(
                f"SELECT f.*, src.path AS source_path {_FILES} WHERE f.source_id IS ? AND f.path_key = ?",
                (source_id, key),
            ).fetchone()
            return _file(row) if row else None

    def file(self, file_id: int) -> FileRecord | None:
        with self._session() as connection:
            row = connection.execute(
                f"SELECT f.*, src.path AS source_path {_FILES} WHERE f.id = ?", (file_id,)
            ).fetchone()
            return _file(row) if row else None

    def duplicate_candidates(self) -> list[FileRecord]:
        with self._session() as connection:
            rows = connection.execute(
                f"""SELECT f.*, src.path AS source_path {_FILES}
                WHERE f.import_from IS NULL AND f.status != 'missing' AND f.sha256 IN (
                    SELECT sha256 FROM files
                    WHERE sha256 IS NOT NULL AND import_from IS NULL AND status != 'missing'
                    GROUP BY sha256 HAVING count(*) > 1
                ) ORDER BY f.sha256, f.id"""
            )
            return [_file(row) for row in rows]

    def tags(self) -> dict[int, tuple[str, ...]]:
        with self._session() as connection:
            return {
                row[0]: tuple(json.loads(row[1]))
                for row in connection.execute("SELECT file_id, tags FROM file_tags")
            }

    def file_tags(self, file_id: int) -> tuple[str, ...]:
        with self._session() as connection:
            row = connection.execute(
                "SELECT tags FROM file_tags WHERE file_id = ?", (file_id,)
            ).fetchone()
            return tuple(json.loads(row[0])) if row else ()

    def save_tags(self, file_id: int, tags: tuple[str, ...]) -> bool:
        with self._session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if (
                connection.execute("SELECT 1 FROM files WHERE id = ?", (file_id,)).fetchone()
                is None
            ):
                return False
            if tags:
                connection.execute(
                    "INSERT INTO file_tags VALUES (?, ?) ON CONFLICT(file_id) "
                    "DO UPDATE SET tags = excluded.tags",
                    (file_id, json.dumps(tags, ensure_ascii=False)),
                )
            else:
                connection.execute("DELETE FROM file_tags WHERE file_id = ?", (file_id,))
        return True

    def save_move_plan(self, plan: MovePlan, created_at: str) -> None:
        with self._session() as connection:
            connection.execute(
                "INSERT INTO organization_plans VALUES (?, ?, ?)",
                (plan.id, created_at, plan.digest),
            )
            connection.executemany(
                """INSERT INTO organization_moves
                (plan_id, position, file_id, origin, destination, version, sha256, identity)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    (
                        plan.id,
                        item.position,
                        item.file_id,
                        item.origin,
                        item.destination,
                        item.version,
                        item.sha256,
                        item.identity,
                    )
                    for item in plan.items
                ),
            )

    def move_plans(self) -> list[PlanSummary]:
        with self._session() as connection:
            rows = connection.execute(
                """SELECT p.id, p.created_at, count(*),
                    count(*) FILTER (WHERE m.state = 'pending'),
                    count(*) FILTER (WHERE m.state IN ('moved', 'undo_failed')),
                    count(*) FILTER (WHERE m.state IN ('moving', 'undoing'))
                FROM organization_plans p JOIN organization_moves m ON p.id = m.plan_id
                GROUP BY p.id ORDER BY p.rowid DESC"""
            )
            return [PlanSummary(*row) for row in rows]

    def move_plan(self, plan_id: str) -> MovePlan | None:
        with self._session() as connection:
            row = connection.execute(
                "SELECT digest FROM organization_plans WHERE id = ?", (plan_id,)
            ).fetchone()
            if row is None:
                return None
            items = connection.execute(
                """SELECT position, file_id, origin, destination, version, sha256, identity,
                    state, reason FROM organization_moves WHERE plan_id = ? ORDER BY position""",
                (plan_id,),
            )
            return MovePlan(plan_id, row[0], tuple(MoveItem(*item) for item in items))

    def inflight_moves(self) -> list[tuple[str, MoveItem]]:
        with self._session() as connection:
            rows = connection.execute(
                """SELECT plan_id, position, file_id, origin, destination, version, sha256,
                    identity, state, reason FROM organization_moves
                    WHERE state IN ('moving', 'undoing')"""
            )
            return [(row[0], MoveItem(*tuple(row)[1:])) for row in rows]

    def record_move(
        self,
        plan_id: str,
        item: MoveItem,
        state: str,
        *,
        reason: str = "",
        new_path: tuple[Path, str] | None = None,
        fingerprint: tuple[int, int, int, str] | None = None,
    ) -> None:
        with self._session(catalog_change=new_path is not None) as connection:
            updated = connection.execute(
                """UPDATE organization_moves SET state = ?, reason = ?
                WHERE plan_id = ? AND position = ? AND state = ?""",
                (state, reason, plan_id, item.position, item.state),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Organization item changed during operation")
            if new_path is not None and fingerprint is not None:
                relative, key = new_path
                updated = connection.execute(
                    """UPDATE files SET relative_path = ?, path_key = ?, size = ?,
                        modified_ns = ?, changed_ns = ?, identity = ?
                    WHERE id = ? AND source_id IS NULL AND relative_path = ?
                        AND version = ? AND (sha256 = ? OR sha256 IS NULL)""",
                    (
                        str(relative),
                        key,
                        *fingerprint,
                        item.file_id,
                        item.origin if state == "moved" else item.destination,
                        item.version,
                        item.sha256,
                    ),
                )
                if updated.rowcount != 1:
                    raise RuntimeError("Managed file changed during organization")

    def files_by_id(self, file_ids: set[int]) -> dict[int, FileRecord]:
        ids = list(file_ids)
        result = {}
        with self._session() as connection:
            for start in range(0, len(ids), 500):
                batch = ids[start : start + 500]
                rows = connection.execute(
                    f"SELECT f.*, src.path AS source_path {_FILES} "
                    f"WHERE f.id IN ({','.join('?' for _ in batch)})",
                    batch,
                )
                result.update((row["id"], _file(row)) for row in rows)
        return result

    def copy_counts(self, hashes: set[str], scope: SearchScope) -> dict[str, int]:
        if not hashes:
            return {}
        clause, parameters = scope.clause()
        counts = {}
        ordered = sorted(hashes)
        with self._session() as connection:
            for start in range(0, len(ordered), 500):
                batch = ordered[start : start + 500]
                placeholders = ",".join("?" for _ in batch)
                counts.update(
                    connection.execute(
                        f"""SELECT f.sha256, count(*) FROM files f
                        WHERE f.sha256 IN ({placeholders}) AND f.size > 0 AND {clause}
                        GROUP BY f.sha256""",
                        (*batch, *parameters),
                    )
                )
        return counts

    def register_file(
        self, source_id: int | None, relative: Path, key: str, *, import_from: Path | None = None
    ) -> int:
        with self._session(catalog_change=True) as connection:
            self._register_file(connection, source_id, relative, key, import_from)
            return connection.execute(
                "SELECT id FROM files WHERE source_id IS ? AND path_key = ?", (source_id, key)
            ).fetchone()[0]

    def register_batch(self, source_id: int, batch: dict[str, Path]) -> None:
        with self._session(catalog_change=True) as connection:
            for key, relative in batch.items():
                self._register_file(connection, source_id, relative, key, None)

    def _register_file(
        self,
        connection: sqlite3.Connection,
        source_id: int | None,
        relative: Path,
        key: str,
        import_from: Path | None,
    ) -> None:
        inserted = connection.execute(
            """INSERT INTO files(source_id, relative_path, path_key, name, extension, import_from)
            VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
            (
                source_id,
                str(relative),
                key,
                relative.name,
                file_extension(relative),
                str(import_from) if import_from is not None else None,
            ),
        )
        if inserted.rowcount and self.fts5_available:
            connection.execute(
                "INSERT INTO file_catalog(rowid, name_terms, path_terms) VALUES (?, ?, ?)",
                (
                    inserted.lastrowid,
                    catalog_terms(relative.name),
                    catalog_terms(str(relative)) if source_id is not None else "",
                ),
            )
        elif inserted.rowcount:
            connection.execute("INSERT OR IGNORE INTO preferences VALUES ('fts5_dirty', '1')")

    def complete_import(self, file_id: int) -> None:
        with self._session(catalog_change=True) as connection:
            connection.execute(
                "UPDATE files SET import_from = NULL, status = 'pending', reason = '' WHERE id = ?",
                (file_id,),
            )

    def unavailable(self, file_id: int, status: str, reason: str) -> None:
        changes = _VectorChanges()
        with self._session(catalog_change=True, vector_changes=changes) as connection:
            connection.execute("BEGIN IMMEDIATE")
            changes.deleted = self._clear_content_index(connection, file_id)
            connection.execute(
                """UPDATE files SET status = ?, reason = ?, sha256 = NULL, size = NULL,
                modified_ns = NULL, changed_ns = NULL, identity = NULL,
                image_label_version = 0, image_labels = '' WHERE id = ?""",
                (status, reason, file_id),
            )

    def update_file_stat(self, file_id: int, fingerprint: tuple[int, int, int, str]) -> None:
        with self._session(catalog_change=True) as connection:
            connection.execute(
                "UPDATE files SET size = ?, modified_ns = ?, changed_ns = ?, identity = ? WHERE id = ?",
                (*fingerprint, file_id),
            )

    def begin_index(
        self,
        file_id: int,
        sha256: str | None,
        fingerprint: tuple[int, int, int, str],
        *,
        parser_version: int = 0,
    ) -> int:
        changes = _VectorChanges()
        with self._session(catalog_change=True, vector_changes=changes) as connection:
            connection.execute("BEGIN IMMEDIATE")
            changes.deleted = self._clear_content_index(connection, file_id)
            return connection.execute(
                """UPDATE files SET
                version = version + (sha256 IS NOT ? OR ? IS NULL OR parser_version != ?),
                sha256 = ?, parser_version = ?, size = ?, modified_ns = ?, changed_ns = ?,
                identity = ?, status = 'pending', reason = '', image_label_version = 0,
                image_labels = '', ocr_pending_pages = ''
                WHERE id = ? RETURNING version""",
                (sha256, sha256, parser_version, sha256, parser_version, *fingerprint, file_id),
            ).fetchone()[0]

    def finish_first_index(
        self,
        file_id: int,
        sha256: str | None,
        fingerprint: tuple[int, int, int, str],
        parser_version: int,
        status: str,
        reason: str,
        name_terms: str,
        sections: list[tuple[Section, list[TextChunk]]],
        *,
        ocr_pending_pages: str = "",
    ) -> None:
        with self._session(catalog_change=True) as connection:
            updated = connection.execute(
                """UPDATE files SET version = 1, sha256 = ?, parser_version = ?, size = ?,
                modified_ns = ?, changed_ns = ?, identity = ?, status = ?, reason = ?,
                ocr_pending_pages = ?
                WHERE id = ? AND version = 0 AND status = 'pending' AND sha256 IS NULL""",
                (sha256, parser_version, *fingerprint, status, reason, ocr_pending_pages, file_id),
            )
            if updated.rowcount:
                self._write_sections(connection, file_id, name_terms, sections)

    def finish_index(
        self,
        file_id: int,
        version: int,
        status: str,
        reason: str,
        name_terms: str,
        sections: list[tuple[Section, list[TextChunk]]],
        *,
        ocr_pending_pages: str = "",
    ) -> None:
        with self._session(catalog_change=True) as connection:
            updated = connection.execute(
                """UPDATE files SET status = ?, reason = ?, ocr_pending_pages = ?
                WHERE id = ? AND version = ? AND status = 'pending'""",
                (status, reason, ocr_pending_pages, file_id, version),
            )
            if updated.rowcount:
                self._write_sections(connection, file_id, name_terms, sections)

    def append_ocr_sections(
        self,
        file_id: int,
        version: int,
        sha256: str,
        status: str,
        reason: str,
        name_terms: str,
        sections: list[tuple[Section, list[TextChunk]]],
        ocr_pending_pages: str,
    ) -> None:
        with self._session(catalog_change=True) as connection:
            updated = connection.execute(
                """UPDATE files SET status = ?, reason = ?, ocr_pending_pages = ?
                WHERE id = ? AND version = ? AND sha256 = ? AND status IN ('ready', 'ocr')""",
                (status, reason, ocr_pending_pages, file_id, version, sha256),
            )
            if updated.rowcount and sections:
                self._write_sections(connection, file_id, name_terms, sections)

    def save_image_labels(
        self, file_id: int, version: int, sha256: str, label_version: int, labels: tuple[str, ...]
    ) -> None:
        terms = significant_terms(image_label_keywords(labels)) if labels else ()
        with self._session(catalog_change=True) as connection:
            updated = connection.execute(
                """UPDATE files SET image_label_version = ?, image_labels = ?
                WHERE id = ? AND version = ? AND sha256 = ? AND status IN ('ready', 'cataloged')""",
                (label_version, "、".join(labels), file_id, version, sha256),
            )
            if updated.rowcount:
                connection.execute("DELETE FROM image_label_terms WHERE file_id = ?", (file_id,))
                connection.executemany(
                    "INSERT INTO image_label_terms(term, file_id) VALUES (?, ?)",
                    ((term, file_id) for term in terms),
                )

    def _write_sections(
        self,
        connection: sqlite3.Connection,
        file_id: int,
        name_terms: str,
        sections: list[tuple[Section, list[TextChunk]]],
    ) -> None:
        if sections and not self.fts5_available:
            connection.execute("INSERT OR IGNORE INTO preferences VALUES ('fts5_dirty', '1')")
        for section, chunks in sections:
            section_id = connection.execute(
                "INSERT INTO sections(file_id, location, text, heading) VALUES (?, ?, ?, ?)",
                (file_id, section.location, section.text, section.heading),
            ).lastrowid
            for chunk in chunks:
                chunk_id = connection.execute(
                    """INSERT INTO chunks(section_id, start, end, location, name_terms, body_terms)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        section_id,
                        chunk.start,
                        chunk.end,
                        chunk.location,
                        name_terms,
                        chunk.terms,
                    ),
                ).lastrowid
                if self.fts5_available:
                    connection.execute(
                        "INSERT INTO chunk_fts(rowid, name_terms, body_terms) VALUES (?, ?, ?)",
                        (chunk_id, name_terms, chunk.terms),
                    )

    @staticmethod
    def _has_vectors(
        connection: sqlite3.Connection, file_ids_sql: str, parameters: tuple[int, ...] = ()
    ) -> bool:
        return (
            connection.execute(
                f"""SELECT 1 FROM sections s JOIN chunks c ON c.section_id = s.id
            WHERE s.file_id IN ({file_ids_sql}) AND c.vector IS NOT NULL LIMIT 1""",
                parameters,
            ).fetchone()
            is not None
        )

    def _clear_content_index(self, connection: sqlite3.Connection, file_id: int) -> bool:
        had_vectors = self._has_vectors(connection, "?", (file_id,))
        if self.fts5_available:
            connection.execute(
                """DELETE FROM chunk_fts WHERE rowid IN (
                    SELECT c.id FROM chunks c JOIN sections s ON s.id = c.section_id WHERE s.file_id = ?
                )""",
                (file_id,),
            )
        else:
            connection.execute("INSERT OR IGNORE INTO preferences VALUES ('fts5_dirty', '1')")
        connection.execute("DELETE FROM sections WHERE file_id = ?", (file_id,))
        connection.execute("DELETE FROM image_label_terms WHERE file_id = ?", (file_id,))
        return had_vectors

    def passage(self, chunk_id: int, version: int) -> Passage | None:
        with self._session() as connection:
            row = connection.execute(
                f"SELECT {_PASSAGE_COLUMNS} {_PASSAGES} "
                "WHERE c.id = ? AND f.version = ? AND f.status IN ('ready', 'cataloged')",
                (chunk_id, version),
            ).fetchone()
            return _passage(row) if row else None

    def first_passage(self, file_id: int) -> Passage | None:
        with self._session() as connection:
            row = connection.execute(
                f"SELECT {_PASSAGE_COLUMNS} {_PASSAGES} "
                "WHERE f.id = ? AND f.status IN ('ready', 'cataloged') ORDER BY c.id LIMIT 1",
                (file_id,),
            ).fetchone()
            return _passage(row) if row else None

    def passages(self, chunk_ids: list[int]) -> dict[int, Passage]:
        if not chunk_ids:
            return {}
        with self._session() as connection:
            rows = connection.execute(
                f"SELECT {_PASSAGE_COLUMNS} {_PASSAGES} "
                f"WHERE c.id IN ({','.join('?' for _ in chunk_ids)}) AND f.status IN ('ready', 'cataloged')",
                chunk_ids,
            )
            return {row["chunk_id"]: _passage(row) for row in rows}

    def valid_chunk_owners(
        self,
        chunk_ids: set[int],
        scope: SearchScope,
        cancelled: Callable[[], bool],
    ) -> dict[int, int]:
        if not chunk_ids:
            return {}
        clause, parameters = scope.clause()
        with self._session() as connection:
            connection.set_progress_handler(lambda: int(cancelled()), 1000)
            try:
                rows = connection.execute(
                    f"SELECT c.id, f.id {_PASSAGES} "
                    f"WHERE c.id IN (SELECT value FROM json_each(?)) AND {clause}",
                    (json.dumps(list(chunk_ids)), *parameters),
                )
                return {chunk_id: file_id for chunk_id, file_id in rows}
            except sqlite3.OperationalError:
                if not cancelled():
                    raise
                return {}
            finally:
                connection.set_progress_handler(None, 0)

    def keyword_ranks(
        self,
        query: str,
        scope: SearchScope,
        budget: int = 6000,
        *,
        terms: tuple[str, ...] = (),
        passages_per_file: int = 1,
        current: Callable[[FileRecord], bool] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[tuple[int, int]]:
        if not self.fts5_available or not query or budget <= 0:
            return []
        clause, parameters = scope.clause()
        ranked = f"""SELECT f.*, src.path AS source_path, c.id AS chunk_id,
            c.name_terms AS chunk_name_terms, c.body_terms AS chunk_body_terms,
            bm25(chunk_fts, 3.0, 1.0) AS score
            {_PASSAGES} JOIN chunk_fts ON chunk_fts.rowid = c.id
            WHERE chunk_fts MATCH ? AND {clause} ORDER BY score, c.id"""
        query_terms = set(terms)
        minimum = (len(query_terms) + 1) // 2
        groups: dict[str | int, tuple[int, int]] = {}
        rows: list[tuple[float, int, int]] = []
        unfinished = 0

        def enough_terms(row: sqlite3.Row) -> bool:
            return (
                not terms
                or len(
                    query_terms.intersection(
                        (row["chunk_name_terms"] + " " + row["chunk_body_terms"]).split()
                    )
                )
                >= minimum
            )

        with self._session() as connection:
            # A broad match may need to pass thousands of chunks from one file.
            # Let SQLite spill its sort to disk rather than keeping it all in RAM.
            connection.execute("PRAGMA temp_store = FILE")
            if cancelled is not None:
                connection.set_progress_handler(lambda: int(cancelled()), 1000)
            try:
                # Keep both passes on the same FTS and file snapshot.
                connection.execute("BEGIN")
                reached_budget = False
                for row in connection.execute(ranked, (query, *parameters)):
                    if cancelled is not None and cancelled():
                        break
                    if not enough_terms(row):
                        continue
                    file_id = row["id"]
                    key = row["sha256"] if row["sha256"] and row["size"] else file_id
                    group = groups.get(key)
                    if group is None:
                        if len(groups) >= budget or (
                            current is not None and not current(_file(row))
                        ):
                            continue
                        groups[key] = (file_id, 1)
                        unfinished += passages_per_file > 1
                        rows.append((row["score"], row["chunk_id"], file_id))
                    elif group[0] == file_id and group[1] < passages_per_file:
                        groups[key] = (file_id, group[1] + 1)
                        unfinished -= group[1] + 1 == passages_per_file
                        rows.append((row["score"], row["chunk_id"], file_id))
                    if len(groups) >= budget:
                        reached_budget = True
                        break

                if reached_budget and unfinished and not (cancelled and cancelled()):
                    missing = {
                        file_id: count
                        for file_id, count in groups.values()
                        if count < passages_per_file
                    }
                    seen = {chunk_id for _, chunk_id, _ in rows}
                    # FTS-first is significantly faster than repeated FTS seeks for
                    # common terms, and only returns rows from selected files.
                    followup = f"""SELECT f.id AS file_id, c.id AS chunk_id,
                        c.name_terms AS chunk_name_terms, c.body_terms AS chunk_body_terms,
                        bm25(chunk_fts, 3.0, 1.0) AS score
                        FROM chunk_fts JOIN chunks c ON c.id = chunk_fts.rowid
                        JOIN sections s ON s.id = c.section_id JOIN files f ON f.id = s.file_id
                        WHERE chunk_fts MATCH ? AND {clause}
                        AND f.id IN (SELECT value FROM json_each(?)) ORDER BY score, c.id"""
                    for row in connection.execute(
                        followup, (query, *parameters, json.dumps(list(missing)))
                    ):
                        if cancelled is not None and cancelled():
                            break
                        file_id, chunk_id = row["file_id"], row["chunk_id"]
                        if file_id not in missing or chunk_id in seen or not enough_terms(row):
                            continue
                        rows.append((row["score"], chunk_id, file_id))
                        missing[file_id] += 1
                        if missing[file_id] >= passages_per_file:
                            del missing[file_id]
                        if not missing:
                            break
            except sqlite3.OperationalError:
                if cancelled is None or not cancelled():
                    raise
            finally:
                connection.set_progress_handler(None, 0)
        return [(file_id, chunk_id) for _, chunk_id, file_id in sorted(rows)]

    def catalog_ranks(self, query: str, scope: SearchScope, budget: int = 600) -> list[int]:
        if not self.fts5_available or not query:
            return []
        clause, parameters = scope.clause(catalog=True)
        with self._session() as connection:
            return [
                row[0]
                for row in connection.execute(
                    "SELECT f.id FROM file_catalog JOIN files f ON f.id = file_catalog.rowid "
                    f"WHERE file_catalog MATCH ? AND {clause} ORDER BY bm25(file_catalog, 4.0, 1.0), f.id LIMIT ?",
                    (query, *parameters, budget),
                )
            ]

    def image_label_ranks(
        self, terms: tuple[str, ...], scope: SearchScope, budget: int = 600
    ) -> list[int]:
        if scope.content_only or not terms:
            return []
        clause, parameters = scope.clause()
        placeholders = ",".join("?" for _ in terms)
        with self._session() as connection:
            try:
                rows = connection.execute(
                    f"""SELECT f.id FROM image_label_terms labels
                    JOIN files f ON f.id = labels.file_id
                    WHERE labels.term IN ({placeholders}) AND {clause}
                    GROUP BY f.id ORDER BY count(*) DESC, f.id LIMIT ?""",
                    (*terms, *parameters, budget),
                )
            except sqlite3.OperationalError as error:
                # A read-only evaluation can open a pre-v9 library before migration.
                if str(error) == "no such table: image_label_terms":
                    return []
                raise
            return [row[0] for row in rows]

    def filename_ranks(self, query: str, scope: SearchScope, limit: int) -> list[int]:
        clause, parameters = scope.clause(catalog=True)
        with self._session() as connection:
            return [
                row[0]
                for row in connection.execute(
                    f"""SELECT f.id FROM files f WHERE {clause} AND (
                    instr(lower(f.name), lower(?)) > 0 OR instr(lower(f.relative_path), lower(?)) > 0
                ) ORDER BY (f.name = ? COLLATE NOCASE) DESC,
                    (instr(lower(f.name), lower(?)) = 1) DESC, length(f.name), f.id LIMIT ?""",
                    (*parameters, query, query.replace("/", "\\"), query, query, limit),
                )
            ]

    def embedding_inputs(
        self, fingerprint: str, scope: SearchScope, *, limit: int = 16
    ) -> list[tuple[int, str]]:
        clause, parameters = scope.clause()
        with self._session() as connection:
            pending = connection.execute(
                f"""SELECT c.id, s.text, c.start, c.end, f.name, f.parser_version, s.heading
                FROM chunks c INDEXED BY chunks_pending_embedding
                JOIN sections s ON s.id = c.section_id JOIN files f ON f.id = s.file_id
                WHERE c.vector IS NULL AND {clause} ORDER BY c.id LIMIT ?""",
                (*parameters, limit),
            ).fetchall()
            remaining = limit - len(pending)
            if remaining:
                pending.extend(
                    connection.execute(
                        f"""SELECT c.id, s.text, c.start, c.end, f.name, f.parser_version, s.heading
                        FROM chunks c INDEXED BY chunks_by_embedding_model
                    JOIN sections s ON s.id = c.section_id JOIN files f ON f.id = s.file_id
                    WHERE c.model_fingerprint IS NOT NULL AND c.model_fingerprint != ?
                      AND c.vector IS NOT NULL AND {clause} ORDER BY c.id LIMIT ?""",
                        (fingerprint, *parameters, remaining),
                    )
                )
            results: list[tuple[int, str]] = []
            for chunk_id, text, start, end, name, parser_version, heading in pending:
                body = text[start:end]
                head = heading.strip()[:100]
                include_name = (
                    parser_version == OFFICE_PARSER_VERSION
                    or start > 0
                    or any(ord(ch) > 127 for ch in name)
                )
                prefix_parts = []
                if include_name and name[:100]:
                    prefix_parts.append(name[:100])
                if head and head not in body[: len(head) + 12]:
                    prefix_parts.append(head)
                prefix = "\n".join(prefix_parts)
                results.append((chunk_id, f"{prefix}\n{body}" if prefix else body))
            return results

    def set_embeddings(self, fingerprint: str, vectors: list[tuple[bytes, int]]) -> None:
        changes = _VectorChanges(updated=tuple(chunk_id for _, chunk_id in vectors))
        with self._session(vector_changes=changes) as connection:
            connection.executemany(
                "UPDATE chunks SET model_fingerprint = ?, vector = ? WHERE id = ?",
                ((fingerprint, vector, chunk_id) for vector, chunk_id in vectors),
            )

    def reusable_vectors(self, fingerprint: str, chunk_ids: list[int]) -> dict[int, bytes]:
        if not chunk_ids:
            return {}
        placeholders = ",".join("?" for _ in chunk_ids)
        with self._session() as connection:
            rows = connection.execute(
                f"""SELECT p.id, (
                    SELECT c.vector
                    FROM files d INDEXED BY files_by_hash
                    JOIN sections s INDEXED BY sections_file ON s.file_id = d.id
                    JOIN chunks c INDEXED BY chunks_section ON c.section_id = s.id
                    WHERE d.sha256 IS NOT NULL AND d.sha256 = f.sha256 AND d.id != f.id
                      AND d.extension = f.extension AND d.parser_version = f.parser_version
                      AND (
                          d.name = f.name
                          OR (
                              f.parser_version != ?
                              AND p.start = 0
                              AND NOT (f.name GLOB '*[^ -~]*' OR d.name GLOB '*[^ -~]*')
                          )
                      )
                      AND s.location = original.location AND s.heading = original.heading
                      AND s.text = original.text AND c.start = p.start AND c.end = p.end
                      AND c.model_fingerprint = ? AND c.vector IS NOT NULL
                    LIMIT 1
                ) FROM chunks p JOIN sections original ON original.id = p.section_id
                JOIN files f ON f.id = original.file_id
                WHERE p.id IN ({placeholders}) AND f.sha256 IS NOT NULL""",
                (OFFICE_PARSER_VERSION, fingerprint, *chunk_ids),
            )
            return {chunk_id: vector for chunk_id, vector in rows if vector is not None}

    def embeddings(
        self,
        fingerprint: str | tuple[str, ...],
        scope: SearchScope,
        *,
        chunk_ids: list[int] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Iterator[tuple[int, int, bytes]]:
        clause, parameters = scope.clause()
        fingerprints = (fingerprint,) if isinstance(fingerprint, str) else fingerprint
        fp_placeholders = ",".join("?" for _ in fingerprints)
        if chunk_ids is not None:
            clause += " AND c.id IN (SELECT value FROM json_each(?))"
            parameters.append(json.dumps(chunk_ids))
        with self._session() as connection:
            if cancelled is not None:
                connection.set_progress_handler(lambda: int(cancelled()), 1000)
            try:
                if scope.content_hash is not None:
                    source = """FROM files f INDEXED BY files_by_hash
                        JOIN sections s INDEXED BY sections_file ON s.file_id = f.id
                        JOIN chunks c INDEXED BY chunks_section ON c.section_id = s.id"""
                    order = ""
                else:
                    source, order = _PASSAGES, "ORDER BY c.id"
                rows = connection.execute(
                    f"""SELECT f.id, c.id, c.vector {source}
                    WHERE c.model_fingerprint IN ({fp_placeholders}) AND c.vector IS NOT NULL
                      AND {clause} {order}""",
                    (*fingerprints, *parameters),
                )
                yield from map(tuple, rows)
            except sqlite3.OperationalError:
                if cancelled is None or not cancelled():
                    raise
            finally:
                connection.set_progress_handler(None, 0)

    @contextmanager
    def _session(
        self, *, catalog_change: bool = False, vector_changes: _VectorChanges | None = None
    ) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.database_path, timeout=3.0)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA temp_store = MEMORY")
            with connection:
                yield connection
                vectors_changed = vector_changes is not None and (
                    vector_changes.deleted or vector_changes.updated
                )
                if (catalog_change or vectors_changed) and connection.total_changes:
                    with self._change_lock:
                        connection.commit()
                        if catalog_change:
                            self._catalog_revision += 1
                        if vectors_changed and vector_changes is not None:
                            self._vector_revision += 1
                            if vector_changes.deleted:
                                self._vector_updates.clear()
                            else:
                                self._vector_updates.append(
                                    (self._vector_revision, vector_changes.updated)
                                )
