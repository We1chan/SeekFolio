import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from seekfolio.embeddings import DIMENSIONS
from seekfolio.library import Library
from seekfolio.search import Search
from seekfolio.storage import LocalStore, SearchScope
from seekfolio.text_index import significant_terms


class _ConstantModel:
    uses_gpu = False

    def embed(self, texts: list[str]) -> np.ndarray:
        return np.full((len(texts), DIMENSIONS), DIMENSIONS**-0.5, dtype="<f4")


def _enable_model(library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    library.paths.model.parent.mkdir(parents=True, exist_ok=True)
    library.paths.model.touch()
    monkeypatch.setattr("seekfolio.embeddings.BgeModel", lambda _: _ConstantModel())
    monkeypatch.setattr("seekfolio.embeddings.RANK_LIMIT", 3)


def test_semantic_many_passages_do_not_hide_other_files(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_model(library, monkeypatch)
    long_file = tmp_path / "long.txt"
    other = tmp_path / "other.txt"
    long_file.write_text(
        "".join(f"Needle {index}\n" + "\n" * 47 for index in range(6)), encoding="utf-8"
    )
    other.write_text("Needle second result", encoding="utf-8")
    library.import_files([long_file, other])

    search = Search(library)
    hits = search.find(
        "Needle", "semantic", SearchScope(content_only=True), passages_per_file=2
    ).hits
    assert {hit.file.name for hit in hits} == {long_file.name, other.name}
    assert len(next(hit for hit in hits if hit.file.name == long_file.name).passages) == 2
    other_id = next(file.id for file in library.store.files() if file.name == other.name)
    scoped = search.find("Needle", "semantic", SearchScope(file_ids=(other_id,))).hits
    assert [hit.file.id for hit in scoped] == [other_id]


def test_semantic_duplicate_stale_files_do_not_hide_current_results(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_model(library, monkeypatch)
    root = tmp_path / "source"
    root.mkdir()
    copies = [root / f"copy-{i}.txt" for i in range(7)]
    for path in copies:
        path.write_text("Same unique needle", encoding="utf-8")
    other = root / "other.txt"
    other.write_text("Other unique needle", encoding="utf-8")
    library.link_directory(root)
    search = Search(library)
    search.semantic.populate_batch(batches=2)
    for path in copies[:-1]:
        path.unlink()

    hits = search.find("needle", "semantic", wait_for_vectors=False).hits
    assert {hit.file.name for hit in hits} == {copies[-1].name, other.name}
    assert all(library.preview(hit.passages[0].chunk_id, hit.file.version) for hit in hits)


def test_keyword_many_passages_do_not_hide_other_files(library: Library, tmp_path: Path) -> None:
    long_file = tmp_path / "long.txt"
    other = tmp_path / "other.txt"
    long_file.write_text(("needle\n" + "\n" * 47) * 6001, encoding="utf-8")
    other.write_text("needle", encoding="utf-8")
    library.import_files([long_file, other])

    hits = (
        Search(library)
        .find("needle", "keyword", SearchScope(content_only=True), passages_per_file=2)
        .hits
    )
    assert {hit.file.name for hit in hits} == {long_file.name, other.name}
    assert len(next(hit for hit in hits if hit.file.name == long_file.name).passages) == 2


def test_keyword_budget_counts_contents_instead_of_duplicate_copies(
    library: Library, tmp_path: Path
) -> None:
    copies = [tmp_path / f"copy-{i}.txt" for i in range(7)]
    for path in copies:
        path.write_text("needle repeated copy", encoding="utf-8")
    other = tmp_path / "other.txt"
    other.write_text("needle unrelated content", encoding="utf-8")
    library.import_files([*copies, other])
    records = {file.id: file for file in library.store.files()}

    ranked = library.store.keyword_ranks(
        significant_terms("needle")[0], SearchScope(content_only=True), budget=3
    )
    assert {records[file_id].sha256 for file_id, _ in ranked} == {
        records[file_id].sha256 for file_id in records
    }


def test_keyword_second_passages_do_not_scan_all_unselected_files(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "catalog.sqlite3")
    store.initialize()
    total, budget = 5000, 25
    with closing(sqlite3.connect(store.database_path)) as connection, connection:
        connection.executemany(
            """INSERT INTO files(id,relative_path,path_key,name,extension,status,sha256,version,size)
            VALUES (?,?,?,?,?,'ready',?,1,10)""",
            ((i, str(i), str(i), f"{i}.txt", ".txt", str(i)) for i in range(1, total + 1)),
        )
        connection.executemany(
            "INSERT INTO sections(id,file_id,location,text) VALUES (?,?,'line','needle')",
            ((i, i) for i in range(1, total + 1)),
        )
        connection.executemany(
            """INSERT INTO chunks(id,section_id,start,end,location,name_terms,body_terms)
            VALUES (?, ?, 0, 6, 'line', '', 'needle')""",
            ((i, i) for i in range(1, total + 1)),
        )
        connection.execute(
            """INSERT INTO chunks(id,section_id,start,end,location,name_terms,body_terms)
            VALUES (?, 1, 0, 6, 'line', '', 'needle')""",
            (total + 1,),
        )
        connection.executemany(
            "INSERT INTO chunk_fts(rowid,name_terms,body_terms) VALUES (?, '', 'needle')",
            ((i,) for i in range(1, total + 2)),
        )
    checks = 0

    def keep_running() -> bool:
        nonlocal checks
        checks += 1
        return False

    ranked = store.keyword_ranks(
        "needle",
        SearchScope(content_only=True),
        budget=budget,
        passages_per_file=2,
        cancelled=keep_running,
    )
    assert {file_id for file_id, _ in ranked} == set(range(1, budget + 1))
    assert [chunk_id for file_id, chunk_id in ranked if file_id == 1] == [1, total + 1]
    assert checks < 1500
