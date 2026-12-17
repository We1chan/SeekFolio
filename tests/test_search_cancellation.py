from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from seekfolio.config import AppPaths
from seekfolio.search import Search


@pytest.mark.parametrize(
    ("stage", "mode", "expected"),
    [
        ("semantic", "hybrid", ["semantic"]),
        ("and", "keyword", ["and"]),
        ("or", "keyword", ["and", "or"]),
        ("image", "keyword", ["and", "or", "image"]),
        ("catalog", "keyword", ["and", "or", "image", "catalog"]),
        ("files", "keyword", ["and", "or", "image", "catalog", "files"]),
        ("passages", "keyword", ["and", "or", "image", "catalog", "files", "passages"]),
        ("filename", "filename", ["filename"]),
    ],
)
def test_cancellation_stops_later_search_stages(stage, mode, expected, tmp_path: Path) -> None:
    stop, calls = Event(), []

    def record(name):
        calls.append(name)
        if name == stage:
            stop.set()

    class Store:
        fts5_available = True

        def keyword_ranks(self, query, *_args, **_kwargs):
            record("or" if " OR " in query else "and")
            return []

        def image_label_ranks(self, *_args):
            record("image")
            return []

        def catalog_ranks(self, *_args):
            record("catalog")
            return []

        def filename_ranks(self, *_args):
            record("filename")
            return []

        def files_by_id(self, *_args):
            record("files")
            return {}

        def passages(self, *_args):
            record("passages")
            return {}

        def copy_counts(self, *_args):
            record("copies")
            return {}

    library = SimpleNamespace(
        store=Store(), paths=AppPaths(tmp_path / "app"), metadata_current=lambda _: True
    )
    search = Search(library)

    def semantic(*_args, **_kwargs):
        record("semantic")
        return []

    search.semantic.rank = semantic
    result = search.find("mercury nebula telescope", mode, cancelled=stop.is_set)
    assert result.hits == ()
    assert stop.is_set()
    assert calls == expected
