"""Measure file-level retrieval on a selected synthetic corpus."""

import argparse
import json
import platform
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

from samples.materialize import write_sample
from seekfolio.config import AppPaths, checkout_data_dir
from seekfolio.embeddings import MODEL_ID, MODEL_SHA256
from seekfolio.library import Library
from seekfolio.search import Search, SearchMode
from seekfolio.storage import LocalStore


def evaluate(search: Search, mode: SearchMode, queries: list, file_count: int) -> dict:
    started = time.perf_counter()
    warm = search.find("SeekFolio 评测预热", mode, limit=file_count)
    cold_ms = (time.perf_counter() - started) * 1_000
    if warm.mode != mode:
        return {"skipped": warm.notice}

    answered = []
    unanswerable = []
    latencies = []
    for question, expected in queries:
        started = time.perf_counter()
        result = search.find(question, mode, limit=file_count)
        elapsed = (time.perf_counter() - started) * 1_000
        if result.mode != mode:
            return {"skipped": result.notice}
        names = [hit.file.name for hit in result.hits]
        latencies.append(elapsed)
        if expected:
            rank = next((rank for rank, name in enumerate(names, 1) if name in expected), None)
            answered.append(
                {"query": question, "expected": expected, "rank": rank, "top5": names[:5]}
            )
        else:
            unanswerable.append({"query": question, "returned": len(names), "top5": names[:5]})

    ranks = [record["rank"] for record in answered]
    return {
        "hit_at_1": sum(rank == 1 for rank in ranks) / len(ranks) if ranks else None,
        "hit_at_5": (
            sum(rank is not None and rank <= 5 for rank in ranks) / len(ranks) if ranks else None
        ),
        "mrr": sum(1 / rank if rank is not None else 0 for rank in ranks) / len(ranks)
        if ranks
        else None,
        "no_answer_returned_rate": (
            sum(record["returned"] > 0 for record in unanswerable) / len(unanswerable)
            if unanswerable
            else None
        ),
        "latency_p50_ms": statistics.median(latencies) if latencies else None,
        "latency_p95_ms": (
            statistics.quantiles(latencies, n=100, method="inclusive")[94]
            if len(latencies) > 1
            else latencies[0]
            if latencies
            else None
        ),
        "first_query_ms": cold_ms,
        "answered": answered,
        "unanswerable": unanswerable,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, default=Path(__file__).with_name("corpus.json"))
    parser.add_argument("--model", type=Path, default=AppPaths.resolve().model)
    parser.add_argument("--output", type=Path, default=Path("data/evaluation.json"))
    parser.add_argument("--scratch-root", type=Path, help="评测用的隔离临时目录")
    args = parser.parse_args()
    corpus = json.loads(args.corpus.read_text(encoding="utf-8"))
    documents, queries = corpus["documents"], corpus["queries"]
    names = [name for name, _, _ in documents]
    if (
        not documents
        or not queries
        or len(names) != len(set(names))
        or any(Path(name).name != name or name in {".", ".."} for name in names)
        or any(not paragraphs for _, _, paragraphs in documents)
        or any(set(expected) - set(names) for _, expected in queries)
    ):
        raise ValueError("Invalid synthetic corpus: check document names, contents and labels")
    report = {
        "corpus": args.corpus.name,
        "corpus_description": corpus.get("description", ""),
        "files": len(documents),
        "queries": len(queries),
        "environment": {
            "platform": platform.platform(),
            "cpu": platform.processor(),
            "python": sys.version.split()[0],
        },
        "model": {"id": MODEL_ID, "sha256": MODEL_SHA256} if args.model.is_file() else None,
        "modes": {},
    }
    temporary = args.scratch_root or checkout_data_dir() / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="seekfolio-eval-", dir=temporary) as directory:
        root = Path(directory)
        inputs = root / "corpus"
        inputs.mkdir()
        paths = AppPaths.resolve(root / "app")
        paths.prepare()
        if args.model.is_file():
            paths.model.parent.mkdir()
            shutil.copyfile(args.model, paths.model)
        store = LocalStore(paths.database)
        store.initialize()
        library = Library(paths, store)
        library.project_data = None  # Only this isolated evaluator reads its generated corpus.
        files = []
        for name, title, paragraphs in documents:
            file = inputs / name
            write_sample(file, title, paragraphs)
            files.append(file)
        started = time.perf_counter()
        imported = library.import_files(files)
        report["import_index_ms"] = (time.perf_counter() - started) * 1_000
        failed = [file.name for file in store.files() if file.status != "ready"]
        if imported.count != len(files) or failed or not store.fts5_available:
            raise RuntimeError(f"Corpus indexing failed: {imported.skipped}, {failed}")
        search = Search(library)
        for mode in ("keyword", "semantic", "hybrid"):
            report["modes"][mode] = evaluate(search, mode, queries, len(files))

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for mode, metrics in report["modes"].items():
        if "skipped" in metrics:
            print(f"{mode}: skipped")
        else:

            def display(value):
                return "n/a" if value is None else f"{value:.3f}"

            print(
                f"{mode}: Hit@1={display(metrics['hit_at_1'])}, "
                f"Hit@5={display(metrics['hit_at_5'])}, MRR={display(metrics['mrr'])}, "
                f"no-answer returned={display(metrics['no_answer_returned_rate'])}, "
                f"p95={display(metrics['latency_p95_ms'])} ms"
            )


if __name__ == "__main__":
    main()
