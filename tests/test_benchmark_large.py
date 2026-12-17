import hashlib
import os
import sqlite3
import subprocess
import sys
import textwrap
from contextlib import closing

import numpy as np
import pytest

from seekfolio.embeddings import DIMENSIONS, FINGERPRINT, VECTOR_CACHE_BYTES
from seekfolio.search import Search
from seekfolio.storage import SearchScope


def _vectors(count: int) -> np.ndarray:
    vectors = np.zeros((count, DIMENSIONS), dtype="<f4")
    for index in range(count):
        vectors[index, index] = 1.0
    return vectors


def test_fixture_uses_distinct_real_files_valid_passages_and_exact_vector_bytes(tmp_path):
    from samples import benchmark_large

    root = tmp_path / "synthetic"
    vectors = _vectors(len(benchmark_large.TOPICS))
    fixture = benchmark_large.build_fixture(root, files=3, chunks_per_file=2, vectors=vectors)
    assert fixture.file_count == 3
    assert fixture.chunk_count == 6
    assert fixture.vector_bytes == 6 * DIMENSIONS * 4
    with closing(sqlite3.connect(fixture.paths.database)) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT count(*) FROM chunk_fts").fetchone()[0] == 6
        fingerprints = connection.execute(
            "SELECT count(*), sum(length(vector)), count(DISTINCT model_fingerprint) FROM chunks"
        ).fetchone()
        assert fingerprints == (6, fixture.vector_bytes, 1)
        assert connection.execute("SELECT model_fingerprint FROM chunks LIMIT 1").fetchone()[0] == (
            FINGERPRINT
        )

    records = fixture.store.files()
    assert len({record.sha256 for record in records}) == 3
    for record in records:
        path = fixture.library.path_for(record)
        assert path.is_file()
        assert hashlib.sha256(path.read_bytes()).hexdigest() == record.sha256
        assert fixture.library.metadata_current(record)

    topic = benchmark_large.TOPICS[0]
    result = Search(fixture.library).find(topic.query, "keyword", SearchScope(content_only=True))
    assert result.hits
    passage = result.hits[0].passages[0]
    assert fixture.library.preview(passage.chunk_id, passage.file.version).text == passage.text
    assert passage.location == "第 1 行"
    assert (
        passage.text.strip()
        == fixture.library.path_for(passage.file).read_text(encoding="utf-8").splitlines()[0]
    )


def test_fixture_refuses_an_existing_directory_without_changing_it(tmp_path):
    from samples import benchmark_large

    root = tmp_path / "existing"
    root.mkdir()
    sentinel = root / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError):
        benchmark_large.build_fixture(
            root, files=1, chunks_per_file=1, vectors=_vectors(len(benchmark_large.TOPICS))
        )
    assert sentinel.read_text(encoding="utf-8") == "keep"


def test_default_scenarios_straddle_the_real_vector_cache_limit():
    from samples import benchmark_large

    design, large = benchmark_large.SCENARIOS["design"], benchmark_large.SCENARIOS["large"]
    assert design.files == 1_000
    assert design.files * design.chunks_per_file * DIMENSIONS * 4 < VECTOR_CACHE_BYTES
    assert large.files * large.chunks_per_file * DIMENSIONS * 4 > VECTOR_CACHE_BYTES


def test_latency_summary_counts_samples_and_requires_nonempty_timings():
    from samples import benchmark_large

    summary = benchmark_large.summarize_timings([1.0, 2.0, 3.0, 4.0, 5.0])
    assert summary["count"] == 5
    assert summary["p50_ms"] == 3.0
    assert summary["p95_ms"] == pytest.approx(4.8)
    with pytest.raises(ValueError):
        benchmark_large.summarize_timings([])


def test_actual_import_is_measured_separately_from_synthetic_index(tmp_path):
    from samples import benchmark_large

    root = tmp_path / "synthetic"
    fixture = benchmark_large.build_fixture(
        root, files=4, chunks_per_file=2, vectors=_vectors(len(benchmark_large.TOPICS))
    )
    result = benchmark_large.measure_actual_import(root, fixture, limit=3)
    assert result["file_count"] == 3
    assert result["chunk_count"] >= 6
    assert result["vector_count"] == 0
    assert result["seconds"] > 0


def test_service_measurement_records_timings_and_topic_hits(tmp_path, monkeypatch):
    from samples import benchmark_large

    root = tmp_path / "synthetic"
    fixture = benchmark_large.build_fixture(
        root, files=4, chunks_per_file=2, vectors=_vectors(len(benchmark_large.TOPICS))
    )
    model = tmp_path / "test-only-model.onnx"
    model.touch()

    class TestModel:
        uses_gpu = False

        def __init__(self, _path):
            pass

        def embed(self, texts):
            result = np.zeros((len(texts), DIMENSIONS), dtype="<f4")
            for row, text in enumerate(texts):
                index = next(
                    i for i, topic in enumerate(benchmark_large.TOPICS) if topic.query in text
                )
                result[row, index] = 1
            return result

    monkeypatch.setattr("seekfolio.embeddings.BgeModel", TestModel)
    results = benchmark_large.measure_services(fixture, model, samples=4)
    assert set(results) == {"keyword", "semantic", "hybrid"}
    for result in results.values():
        assert result["cold_ms"] > 0
        assert result["warm"]["count"] == 4
        assert len(result["warm_queries"]) == 4
        assert all(sample["elapsed_ms"] >= 0 for sample in result["warm_queries"])
        assert result["warm"]["p95_ms"] >= result["warm"]["p50_ms"] >= 0
        assert result["topic_hit_at_5"] == 1


def test_desktop_measurement_exercises_a_qt_window_in_a_separate_process(tmp_path):
    program = textwrap.dedent(
        """
        import sys
        from pathlib import Path
        import numpy as np
        import seekfolio.embeddings as embeddings
        import seekfolio.library as library_module
        from samples import benchmark_large as bench

        class TestModel:
            uses_gpu = False
            def __init__(self, _path): pass
            def embed(self, texts):
                result = np.zeros((len(texts), embeddings.DIMENSIONS), dtype='<f4')
                for row, text in enumerate(texts):
                    index = next((i for i, topic in enumerate(bench.TOPICS) if topic.query in text), 0)
                    result[row, index] = 1
                return result

        root = Path(sys.argv[1])
        vectors = np.zeros((len(bench.TOPICS), embeddings.DIMENSIONS), dtype='<f4')
        for i in range(len(bench.TOPICS)): vectors[i, i] = 1
        fixture = bench.build_fixture(root, files=2, chunks_per_file=2, vectors=vectors)
        model = root / 'test-model.onnx'
        model.touch()
        library_module.checkout_data_dir = lambda: None
        fixture.library.project_data = None
        embeddings.BgeModel = TestModel
        result = bench.measure_desktop(
            fixture, model, samples=2, platform='offscreen', background_files=8
        )
        assert result['platform'] == 'offscreen'
        assert result['dont_show_on_screen'] is True
        assert result['tray_suppressed'] is True
        assert result['cold_ms'] > 0 and result['warm']['count'] == 2
        assert result['topic_hit_at_5'] == 1
        assert result['background_files'] == 8
        assert len(result['warm_queries']) == 2
        assert result['cold_catalog_revisions_during_query'] >= 0
        assert result['warm_queries_with_catalog_changes'] >= 0
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path / "ui-fixture")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8"),
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_cli_rejects_missing_model_without_creating_a_report(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "samples.benchmark_large",
            "--model",
            str(tmp_path / "missing.onnx"),
            "--scratch-root",
            str(tmp_path),
            "--output",
            str(tmp_path / "result.json"),
            "--files",
            "1",
            "--chunks-per-file",
            "1",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode != 0
    assert not (tmp_path / "result.json").exists()
    assert list(tmp_path.iterdir()) == []


def test_cli_never_overwrites_an_existing_report(tmp_path):
    model = tmp_path / "placeholder.onnx"
    model.touch()
    output = tmp_path / "result.json"
    output.write_text("keep existing report", encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "samples.benchmark_large",
            "--model",
            str(model),
            "--scratch-root",
            str(tmp_path),
            "--output",
            str(output),
            "--files",
            "1",
            "--chunks-per-file",
            "1",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode != 0
    assert output.read_text(encoding="utf-8") == "keep existing report"


def test_cleanup_only_removes_a_named_direct_child_of_the_scratch_root(tmp_path):
    from samples import benchmark_large

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    generated = scratch / "seekfolio-large-benchmark-test"
    generated.mkdir()
    (generated / "created.txt").write_text("generated", encoding="utf-8")
    benchmark_large.remove_synthetic_workspace(generated, scratch)
    assert not generated.exists()

    other = scratch / "my-data"
    other.mkdir()
    sentinel = other / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError):
        benchmark_large.remove_synthetic_workspace(other, scratch)
    assert sentinel.read_text(encoding="utf-8") == "keep"

    outside = tmp_path / "seekfolio-large-benchmark-outside"
    outside.mkdir()
    with pytest.raises(ValueError):
        benchmark_large.remove_synthetic_workspace(outside, scratch)
    assert outside.is_dir()
