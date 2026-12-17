import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from samples.evaluate import evaluate
from samples.materialize import write_sample
from seekfolio.library import Library
from seekfolio.search import Search
from seekfolio.text_index import PASSAGE_TOKENS, bge_tokenizer


class _RankedSearch:
    def find(self, query, mode, *, limit):
        names = {
            "first": ["expected-a", "noise"],
            "third": ["noise-a", "noise-b", "expected-b"],
            "miss": ["noise"],
            "negative-hit": ["noise"],
            "negative-empty": [],
        }.get(query, [])
        return SimpleNamespace(
            mode=mode,
            notice="",
            hits=[SimpleNamespace(file=SimpleNamespace(name=name)) for name in names],
        )


def test_evaluation_reports_rank_and_negative_metrics() -> None:
    queries = [
        ("first", ["expected-a"]),
        ("third", ["expected-b"]),
        ("miss", ["not-found"]),
        ("negative-hit", []),
        ("negative-empty", []),
    ]
    metrics = evaluate(_RankedSearch(), "keyword", queries, file_count=3)
    assert metrics["hit_at_1"] == pytest.approx(1 / 3)
    assert metrics["hit_at_5"] == pytest.approx(2 / 3)
    assert metrics["mrr"] == pytest.approx((1 + 1 / 3) / 3)
    assert metrics["no_answer_returned_rate"] == pytest.approx(1 / 2)
    assert metrics["latency_p95_ms"] >= metrics["latency_p50_ms"] >= 0


def test_evaluation_handles_missing_answer_and_single_query() -> None:
    metrics = evaluate(_RankedSearch(), "keyword", [("negative-empty", [])], file_count=1)
    assert metrics["hit_at_1"] is None
    assert metrics["hit_at_5"] is None
    assert metrics["mrr"] is None
    assert metrics["no_answer_returned_rate"] == 0
    assert metrics["latency_p95_ms"] == metrics["latency_p50_ms"]


def test_evaluator_accepts_an_independent_corpus(tmp_path: Path) -> None:
    corpus = {
        "documents": [["entry.txt", "Synthetic", ["TangerineUnique phrase"]]],
        "queries": [["TangerineUnique", ["entry.txt"]], ["absent-identifier", []]],
        "description": "Synthetic isolated fixture",
    }
    path, output = tmp_path / "independent.json", tmp_path / "result.json"
    path.write_text(json.dumps(corpus), encoding="utf-8")
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "samples.evaluate",
            "--corpus",
            str(path),
            "--model",
            str(tmp_path / "missing.onnx"),
            "--output",
            str(output),
            "--scratch-root",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        timeout=60,
    )
    assert process.returncode == 0, process.stderr
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["corpus"] == path.name
    assert report["files"] == 1 and report["queries"] == 2
    assert report["modes"]["keyword"]["hit_at_1"] == 1
    assert "skipped" in report["modes"]["semantic"]


def test_generated_png_is_searchable_via_local_ocr(library: Library, tmp_path: Path) -> None:
    image = tmp_path / "ocr.png"
    write_sample(image, "Synthetic notice", ["ORBITAL SAPPHIRE 4196"])
    assert image.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert library.import_files([image]).count == 1
    hits = Search(library).find("ORBITAL SAPPHIRE 4196", "keyword").hits
    assert len(hits) == 1 and hits[0].file.name == image.name
    assert "OCR" in hits[0].passages[0].location


def test_holdout_contains_identical_copies_and_a_multichunk_document(tmp_path: Path) -> None:
    path = Path(__file__).resolve().parents[1] / "samples" / "holdout_synthetic.json"
    corpus = json.loads(path.read_text(encoding="utf-8"))
    documents = {name: (title, paragraphs) for name, title, paragraphs in corpus["documents"]}
    assert "synthetic_notice.png" in documents
    copies = ("archive_copy_a.txt", "archive_copy_b.txt")
    hashes = []
    for name in copies:
        title, paragraphs = documents[name]
        file = tmp_path / name
        write_sample(file, title, paragraphs)
        hashes.append(hashlib.sha256(file.read_bytes()).hexdigest())
    assert hashes[0] == hashes[1]
    text = "\n".join(documents["long_maintenance.txt"][1])
    assert len(bge_tokenizer().encode(text, add_special_tokens=False).ids) > 2 * PASSAGE_TOKENS
    labels = [expected for _, expected in corpus["queries"]]
    assert any("synthetic_notice.png" in expected for expected in labels)
    assert any(set(copies).issubset(expected) for expected in labels)
    assert any("long_maintenance.txt" in expected for expected in labels)
