"""Exercise the packaged application against an explicitly empty synthetic directory."""

import argparse
import json
from pathlib import Path

from seekfolio.config import AppPaths
from seekfolio.library import Library
from seekfolio.search import Search
from seekfolio.storage import LocalStore


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    root = parser.parse_args().directory.resolve()
    if not root.is_dir() or any(root.iterdir()):
        raise ValueError("The packaging probe requires an explicitly empty directory")
    source = root / "合成笔记.txt"
    source.write_text("其他读者预约的图书不可延长借期。\n", encoding="utf-8")
    paths = AppPaths(root / "library")
    paths.prepare()
    paths.use_local_temp()
    store = LocalStore(paths.database)
    status = store.initialize()
    library = Library(paths, store)
    imported = library.import_files([source])
    search = Search(library)
    keyword = search.find("预约", "keyword")
    semantic = search.find("预订过的书还能续借吗", "semantic")
    if (
        not status.fts5_available
        or imported.count != 1
        or not keyword.hits
        or semantic.mode != "semantic"
        or not semantic.hits
        or not semantic.hits[0].passages
    ):
        raise RuntimeError("The packaged application did not pass import and search checks")
    preview = library.preview(semantic.hits[0].passages[0].chunk_id, semantic.hits[0].file.version)
    original = keyword.hits[0].file
    organizer = library.organizer
    plan = organizer.preview([original.id])
    moved = organizer.run(plan.id, plan.digest, lambda: False)
    if len(moved.items) != 1 or moved.items[0].state != "moved":
        raise RuntimeError("The packaged application did not move the managed test file")
    after_move = store.file(original.id)
    if after_move is None or after_move.relative_path != moved.items[0].destination:
        raise RuntimeError("The packaged application did not preserve the moved file identity")
    undone = organizer.run(plan.id, plan.digest, lambda: False, undo=True)
    restored = store.file(original.id)
    if (
        len(undone.items) != 1
        or undone.items[0].state != "undone"
        or restored is None
        or restored.relative_path != original.relative_path
        or library.path_for(restored).read_bytes() != source.read_bytes()
    ):
        raise RuntimeError("The packaged application did not restore the managed test file")
    print(
        json.dumps(
            {
                "fts5": status.fts5_available,
                "imported": imported.count,
                "keyword_file": keyword.hits[0].file.name,
                "semantic_file": semantic.hits[0].file.name,
                "preview": preview.text,
                "model": str(search.semantic.path),
                "organization": "moved and undone",
            },
            ensure_ascii=True,
        )
    )
    return 0
