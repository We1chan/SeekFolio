import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from seekfolio.config import AppPaths
from seekfolio.documents import Section
from seekfolio.library import FileAccessError, Library, suggested_tags
from seekfolio.search import Search
from seekfolio.storage import SCHEMA_VERSION, LocalStore, UnsupportedSchemaError
from seekfolio.text_index import TextChunk


def test_initialization_and_preferences_survive_reopen(tmp_path: Path) -> None:
    paths = AppPaths.resolve(tmp_path / "资料库")
    paths.prepare()
    first_store = LocalStore(paths.database)

    status = first_store.initialize()
    assert status.schema_version == SCHEMA_VERSION
    assert status.fts5_available
    assert paths.workspace.is_dir()
    assert first_store.get_preference("last_page") is None
    first_store.set_preference("last_page", "library")
    first_store.set_preference("last_page", "search")

    reopened = LocalStore(paths.database)
    assert reopened.initialize() == status
    assert reopened.get_preference("last_page") == "search"


def test_first_index_commits_file_and_passages_together(library: Library) -> None:
    store = library.store
    file_id = store.register_file(None, Path("notes.txt"), "notes.txt")
    sections = [(Section("第 1 行", "note"), [TextChunk(0, 4, "第 1 行", "t6e6f7465")])]
    args = (file_id, "initial", (4, 1, 1, "identity"), 0, "ready", "", "", sections)
    with closing(sqlite3.connect(store.database_path)) as connection, connection:
        connection.execute(
            """CREATE TRIGGER reject_first_chunk BEFORE INSERT ON chunks
            BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="simulated write failure"):
        store.finish_first_index(*args)

    record = store.file(file_id)
    assert record is not None and record.version == 0 and record.status == "pending"
    assert store.first_passage(file_id) is None
    with closing(sqlite3.connect(store.database_path)) as connection, connection:
        connection.execute("DROP TRIGGER reject_first_chunk")
    store.finish_first_index(*args)
    passage = store.first_passage(file_id)
    assert passage is not None and passage.file.version == 1 and passage.text == "note"
    store.finish_first_index(*args)
    assert store.first_passage(file_id) == passage
    with closing(sqlite3.connect(store.database_path)) as connection:
        assert connection.execute("SELECT count(*) FROM sections").fetchone() == (1,)


def test_newer_schema_is_rejected_without_changing_data(tmp_path: Path) -> None:
    database = tmp_path / "seekfolio.sqlite3"
    newer_version = SCHEMA_VERSION + 1
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE saved_data (content TEXT NOT NULL)")
        connection.execute("INSERT INTO saved_data VALUES ('keep')")
        connection.execute(f"PRAGMA user_version = {newer_version}")

    with pytest.raises(UnsupportedSchemaError, match=str(newer_version)):
        LocalStore(database).initialize()

    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (newer_version,)
        assert connection.execute("SELECT content FROM saved_data").fetchall() == [("keep",)]


def test_migrates_foundation_database_with_existing_preference(tmp_path: Path) -> None:
    database = tmp_path / "seekfolio.sqlite3"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE preferences (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute("INSERT INTO preferences VALUES ('last_page', 'search')")
        connection.execute("PRAGMA user_version = 1")

    store = LocalStore(database)
    assert store.initialize().schema_version == SCHEMA_VERSION
    assert store.get_preference("last_page") == "search"
    assert store.files() == []


def test_rebuilds_filename_index_for_version_two_library(tmp_path: Path) -> None:
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    store.initialize()
    note = tmp_path / "known_notes.txt"
    note.write_text("PreservedCitationNeedle", encoding="utf-8")
    library = Library(paths, store)
    library.import_files([note])
    original = library.preview_file(store.files()[0].id)
    with closing(sqlite3.connect(paths.database)) as connection, connection:
        connection.execute("DROP TABLE file_catalog")
        connection.execute("DROP INDEX files_display_order")
        connection.execute("DROP INDEX files_by_status")
        connection.execute("DROP INDEX files_by_source")
        connection.execute("ALTER TABLE files DROP COLUMN identity")
        connection.execute("ALTER TABLE files DROP COLUMN parser_version")
        connection.execute("ALTER TABLE sections DROP COLUMN heading")
        connection.execute("PRAGMA user_version = 2")

    reopened = LocalStore(paths.database)
    assert reopened.initialize().schema_version == SCHEMA_VERSION
    migrated = Library(paths, reopened)
    preserved = migrated.preview(original.chunk_id, original.file.version)
    assert (preserved.file.id, preserved.file.version, preserved.text) == (
        original.file.id,
        original.file.version,
        original.text,
    )
    hits = Search(migrated).find("known notes", "keyword").hits
    assert [hit.file.id for hit in hits] == [original.file.id]


def test_version_three_library_gets_hash_index_without_changing_references(
    library: Library,
) -> None:
    note = library.paths.root.parent / "notes.txt"
    note.write_text("MigrationReferenceNeedle", encoding="utf-8")
    library.import_files([note])
    passage = library.preview_file(library.store.files()[0].id)
    with closing(sqlite3.connect(library.paths.database)) as connection, connection:
        connection.execute("DROP INDEX files_by_hash")
        connection.execute("ALTER TABLE files DROP COLUMN parser_version")
        connection.execute("ALTER TABLE sections DROP COLUMN heading")
        connection.execute("PRAGMA user_version = 3")

    assert library.store.initialize().schema_version == SCHEMA_VERSION
    assert library.preview(passage.chunk_id, passage.file.version) == passage
    with closing(sqlite3.connect(library.paths.database)) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE name = 'files_by_hash'"
        ).fetchone() == ("files_by_hash",)


def test_version_four_library_keeps_file_ids_and_gains_organization(library: Library) -> None:
    note = library.paths.root.parent / "notes.txt"
    note.write_text("OrganizationMigrationNeedle", encoding="utf-8")
    library.import_files([note])
    passage = library.preview_file(library.store.files()[0].id)
    with closing(sqlite3.connect(library.paths.database)) as connection, connection:
        connection.execute("DROP TABLE organization_moves")
        connection.execute("DROP TABLE organization_plans")
        connection.execute("DROP TABLE file_tags")
        connection.execute("PRAGMA user_version = 4")

    reopened = LocalStore(library.paths.database)
    assert reopened.initialize().schema_version == SCHEMA_VERSION
    migrated = Library(library.paths, reopened)
    assert migrated.preview(passage.chunk_id, passage.file.version) == passage
    migrated.organizer.edit_tags(passage.file.id, "旧资料")
    plan = migrated.organizer.preview([passage.file.id])
    assert reopened.tags() == {passage.file.id: ("旧资料",)}
    assert reopened.move_plan(plan.id) == plan


def test_migrates_legacy_tags_and_persists_by_file_id(library: Library, tmp_path: Path) -> None:
    source = tmp_path / "课程资料"
    source.mkdir()
    note = source / "实验笔记.txt"
    note.write_text("VersionFourCitationNeedle", encoding="utf-8")
    source_id = library.link_directory(source)
    file = library.store.files()[0]
    passage = library.preview_file(file.id)
    with closing(sqlite3.connect(library.paths.database)) as connection, connection:
        connection.execute("DROP TABLE file_tags")
        connection.execute(
            """CREATE TABLE file_tags (
                file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                tag TEXT NOT NULL, PRIMARY KEY (file_id, tag)
            )"""
        )
        connection.execute("INSERT INTO file_tags VALUES (?, ?)", (file.id, "原有标签"))
        connection.execute("PRAGMA user_version = 5")

    store = LocalStore(library.paths.database)
    assert store.initialize().schema_version == SCHEMA_VERSION
    migrated = Library(library.paths, store)
    assert migrated.preview(passage.chunk_id, file.version) == passage
    assert store.file_tags(file.id) == ("原有标签",)
    assert suggested_tags(file) == ("文档", "实验", "笔记")
    assert store.file_tags(file.id) == ("原有标签",)

    migrated.set_file_tags(file.id, [" 课程 ", "", "CS", "cs"])
    reopened = LocalStore(library.paths.database)
    reopened.initialize()
    assert reopened.file_tags(file.id) == ("课程", "CS")
    assert migrated.preview(passage.chunk_id, file.version) == passage
    assert note.read_text(encoding="utf-8") == "VersionFourCitationNeedle"

    note.write_text("NewFileContent", encoding="utf-8")
    migrated.retry(file.id)
    assert reopened.file_tags(file.id) == ("课程", "CS")
    migrated.set_file_tags(file.id, [])
    assert reopened.file_tags(file.id) == ()
    migrated.set_file_tags(file.id, ["实验"])
    reopened.remove_source(source_id)
    assert reopened.file_tags(file.id) == ()
    with pytest.raises(FileAccessError, match="已从资料库移除"):
        migrated.set_file_tags(file.id, ["课程"])
