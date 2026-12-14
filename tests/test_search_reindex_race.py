from pathlib import Path
from threading import Event

import pytest

from seekfolio.library import Library
from seekfolio.storage import SearchScope
from tests.test_search_concurrent_copy import _prepared_search


def _reindex_after_first_rank(search, library, files, monkeypatch, mode, change, stop=None):
    monkeypatch.setattr(library, "metadata_current", Library.metadata_current.__get__(library))
    owner = search.semantic if mode == "semantic" else library.store
    name = "rank" if mode == "semantic" else "keyword_ranks"
    rank = getattr(owner, name)
    calls = []

    def wrapped(*args, **kwargs):
        calls.append(1)
        if stop is not None and len(calls) > 1:
            stop.set()
        rows = rank(*args, **kwargs)
        if len(calls) == 1:
            file = files["copy-a.txt"]
            if change:
                library.path_for(file).write_text("A different file", encoding="utf-8")
            library.retry(file.id)
        return rows

    monkeypatch.setattr(owner, name, wrapped)
    return calls


@pytest.mark.parametrize("mode", ["keyword", "semantic"])
@pytest.mark.parametrize("change", [False, True], ids=["same_content", "changed_content"])
def test_reindex_after_ranking_preserves_live_content_group(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, change: bool
) -> None:
    search, files = _prepared_search(library, tmp_path, monkeypatch)
    _reindex_after_first_rank(search, library, files, monkeypatch, mode, change)
    result = search.find("needle", mode, wait_for_vectors=False)
    names = {hit.file.name for hit in result.hits}
    assert "other.txt" in names
    assert names.intersection({"copy-a.txt", "copy-b.txt"})
    if mode == "semantic" or change:
        assert "copy-b.txt" in names
    for hit in result.hits:
        for passage in hit.passages:
            assert library.preview(passage.chunk_id, passage.file.version).text


@pytest.mark.parametrize("mode", ["keyword", "semantic"])
def test_reindexed_copy_retry_respects_file_scope(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    search, files = _prepared_search(library, tmp_path, monkeypatch)
    _reindex_after_first_rank(search, library, files, monkeypatch, mode, True)
    scope = SearchScope(file_ids=(files["copy-a.txt"].id, files["other.txt"].id))
    result = search.find("needle", mode, scope, wait_for_vectors=False)
    assert [hit.file.name for hit in result.hits] == ["other.txt"]


def test_semantic_reindexed_winner_refills_a_saturated_shortlist(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    search, files = _prepared_search(library, tmp_path, monkeypatch, include_fourth=True)
    _reindex_after_first_rank(search, library, files, monkeypatch, "semantic", True)
    monkeypatch.setattr("seekfolio.embeddings.RANK_LIMIT", 2)
    result = search.find("needle", "semantic", limit=2, wait_for_vectors=False)
    assert [hit.file.name for hit in result.hits] == ["other.txt", "fourth.txt"]


@pytest.mark.parametrize("mode", ["keyword", "semantic"])
def test_cancelling_reindex_recovery_stops_the_search(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    search, files = _prepared_search(library, tmp_path, monkeypatch)
    stop = Event()
    _reindex_after_first_rank(search, library, files, monkeypatch, mode, True, stop)
    result = search.find("needle", mode, cancelled=stop.is_set, wait_for_vectors=False)
    assert stop.is_set()
    assert not result.hits


def test_keyword_recovery_rechecks_all_terms_before_relaxing(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    search, files = _prepared_search(library, tmp_path, monkeypatch)
    monkeypatch.setattr(library, "metadata_current", Library.metadata_current.__get__(library))
    rank = library.store.keyword_ranks
    mutated = False

    def reindex_after_relaxed_query(query, *args, **kwargs):
        nonlocal mutated
        rows = rank(query, *args, **kwargs)
        if " OR " in query and not mutated:
            file = files["copy-a.txt"]
            library.path_for(file).write_text("semantic needle cobalt", encoding="utf-8")
            library.retry(file.id)
            mutated = True
        return rows

    monkeypatch.setattr(library.store, "keyword_ranks", reindex_after_relaxed_query)
    result = search.find("semantic needle cobalt", "keyword", SearchScope(content_only=True))
    assert mutated
    assert [hit.file.name for hit in result.hits] == ["copy-a.txt"]
