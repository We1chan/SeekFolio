import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Event

import numpy as np
import pytest

from seekfolio.embeddings import DIMENSIONS, FINGERPRINT
from seekfolio.library import Library
from seekfolio.search import Search
from seekfolio.storage import SearchScope


class _AxisModel:
    uses_gpu = False

    def embed(self, texts: list[str]) -> np.ndarray:
        vectors = np.zeros((len(texts), DIMENSIONS), dtype="<f4")
        vectors[:, 0] = 1
        return vectors


def _prepared_search(
    library: Library,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    remove_registration: bool = False,
    include_fourth: bool = False,
):
    root = tmp_path / "source"
    root.mkdir()
    first, copy, other = (root / "copy-a.txt", root / "copy-b.txt", root / "other.txt")
    first.write_text("Duplicate semantic needle", encoding="utf-8")
    copy.write_text("Duplicate semantic needle", encoding="utf-8")
    other.write_text("Another semantic needle", encoding="utf-8")
    if include_fourth:
        (root / "fourth.txt").write_text("Fourth semantic needle", encoding="utf-8")
    library.link_directory(root)
    files = {file.name: file for file in library.store.files()}
    scores = {first.name: 0.9, copy.name: 0.7, other.name: 0.8, "fourth.txt": 0.75}
    with closing(sqlite3.connect(library.store.database_path)) as connection:
        chunks = connection.execute(
            "SELECT f.name, c.id FROM chunks c JOIN sections s ON s.id=c.section_id "
            "JOIN files f ON f.id=s.file_id"
        ).fetchall()
    vectors = []
    for name, chunk in chunks:
        vector = np.zeros(DIMENSIONS, dtype="<f4")
        vector[0] = scores[name]
        vectors.append((vector.tobytes(), chunk))
    library.store.set_embeddings(FINGERPRINT, vectors)
    library.paths.model.parent.mkdir(parents=True, exist_ok=True)
    library.paths.model.touch()
    monkeypatch.setattr("seekfolio.embeddings.BgeModel", lambda _: _AxisModel())
    metadata_current = library.metadata_current
    removed = False

    def current(file):
        nonlocal removed
        result = metadata_current(file)
        if file.id == files[first.name].id and not removed:
            first.unlink()
            if remove_registration:
                library.store.remove_linked_files([file.id])
            removed = True
        return result

    monkeypatch.setattr(library, "metadata_current", current)
    return Search(library), files


def test_semantic_rechecks_winner_and_reranks_live_copy(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    search, files = _prepared_search(library, tmp_path, monkeypatch)
    result = search.find("needle", "semantic", passages_per_file=2, wait_for_vectors=False)
    assert [hit.file.name for hit in result.hits] == ["other.txt", "copy-b.txt"]
    assert "变更" in result.notice
    copy_hit = result.hits[1]
    assert copy_hit.file.id == files["copy-b.txt"].id
    assert (
        "Duplicate semantic needle"
        in library.preview(copy_hit.passages[0].chunk_id, copy_hit.file.version).text
    )


def test_semantic_replacement_never_escapes_file_scope(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    search, files = _prepared_search(library, tmp_path, monkeypatch)
    scope = SearchScope(file_ids=(files["copy-a.txt"].id, files["other.txt"].id))
    result = search.find("needle", "semantic", scope, wait_for_vectors=False)
    assert [hit.file.name for hit in result.hits] == ["other.txt"]


def test_semantic_finds_copy_after_winner_record_is_removed(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    search, _ = _prepared_search(library, tmp_path, monkeypatch, remove_registration=True)
    result = search.find("needle", "semantic", passages_per_file=2, wait_for_vectors=False)
    assert [hit.file.name for hit in result.hits] == ["other.txt", "copy-b.txt"]


def test_semantic_refills_saturated_shortlist_when_copy_ranks_lower(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    search, _ = _prepared_search(library, tmp_path, monkeypatch, include_fourth=True)
    monkeypatch.setattr("seekfolio.embeddings.RANK_LIMIT", 2)
    result = search.find("needle", "semantic", limit=2, wait_for_vectors=False)
    assert [hit.file.name for hit in result.hits] == ["other.txt", "fourth.txt"]


def test_semantic_current_candidates_do_not_trigger_retry(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    search, _ = _prepared_search(library, tmp_path, monkeypatch)
    monkeypatch.setattr(library, "metadata_current", Library.metadata_current.__get__(library))
    rank = search.semantic.rank
    calls = []

    def tracked(*args, **kwargs):
        calls.append((args[1].content_hash, kwargs.get("use_cache", True)))
        return rank(*args, **kwargs)

    monkeypatch.setattr(search.semantic, "rank", tracked)
    assert len(search.find("needle", "semantic", wait_for_vectors=False).hits) == 2
    assert calls == [(None, True)]


def test_semantic_cancel_during_copy_retry_returns_no_results(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    search, _ = _prepared_search(library, tmp_path, monkeypatch)
    stop = Event()
    rank = search.semantic.rank

    def cancel_retry(*args, **kwargs):
        if args[1].content_hash is not None:
            stop.set()
        return rank(*args, **kwargs)

    monkeypatch.setattr(search.semantic, "rank", cancel_retry)
    result = search.find("needle", "semantic", cancelled=stop.is_set, wait_for_vectors=False)
    assert stop.is_set() and not result.hits
