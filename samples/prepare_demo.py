"""Create a separate, offline classroom library without touching an existing one."""

import argparse
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageDraw, ImageFont

from samples.materialize import write_sample
from seekfolio.config import AppPaths
from seekfolio.embeddings import MODEL_BYTES, MODEL_SHA256
from seekfolio.library import Library
from seekfolio.model_files import verified_bytes
from seekfolio.search import Search
from seekfolio.storage import LocalStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data/classroom"))
    parser.add_argument("--bge", type=Path, default=AppPaths.resolve().model)
    args = parser.parse_args()
    paths = AppPaths.resolve(args.output)
    if paths.root.exists():
        parser.error("演示目录已存在。请直接打开，或用 --output 选择一个新目录。")
    weights = args.bge if args.bge.is_file() else None
    if weights:
        verified_bytes(weights, MODEL_BYTES, MODEL_SHA256)
    paths.root.mkdir(parents=True, exist_ok=False)
    paths.prepare()
    if weights:
        paths.model.parent.mkdir()
        shutil.copyfile(weights, paths.model)
    db = LocalStore(paths.database)
    db.initialize()
    library = Library(paths, db)
    docs = json.loads(Path(__file__).with_name("corpus.json").read_text(encoding="utf8"))
    with TemporaryDirectory(dir=paths.root.parent) as directory:
        # Only the synthetic inputs generated here are imported from the checkout.
        library.project_data = None
        root = Path(directory)
        for name, title, paragraphs in docs["documents"]:
            write_sample(root / name, title, paragraphs)
        note = root / "download-01.md"
        note.write_text("# 数据库事务复习笔记\n事务的原子性、隔离性和日志恢复。", encoding="utf8")
        shutil.copyfile(note, root / "download-02.md")
        image = Image.new("RGB", (1100, 400), "white")
        ImageDraw.Draw(image).text(
            (70, 112), "PROJECT NOTES 2026", font=ImageFont.load_default(size=72), fill="black"
        )
        image.save(root / "scan.png")
        report = library.import_files(sorted(root.iterdir()))
        if report.skipped or report.count != len(docs["documents"]) + 3:
            raise RuntimeError(report)
    search = Search(library)
    result = search.find("C++ RAII", "hybrid" if weights else "keyword")
    if not result.hits or result.hits[0].file.name != "cpp_ownership.txt":
        raise RuntimeError("无法检索演示文档")
    if weights and result.mode != "hybrid":
        raise RuntimeError(result.notice)
    print(paths.root, db.task_counts(), result.mode)


if __name__ == "__main__":
    main()
