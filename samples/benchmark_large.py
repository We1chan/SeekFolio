"""Build isolated synthetic libraries for SeekFolio performance measurements."""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import platform as platform_info
import shutil
import sqlite3
import stat
import statistics
import sys
import tempfile
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import numpy as np

from seekfolio.config import AppPaths
from seekfolio.embeddings import (
    DIMENSIONS,
    FINGERPRINT,
    MODEL_BYTES,
    MODEL_ID,
    MODEL_SHA256,
    VECTOR_CACHE_BYTES,
    BgeModel,
)
from seekfolio.library import Library
from seekfolio.search import Search
from seekfolio.storage import LocalStore, SearchScope
from seekfolio.text_index import bge_tokenizer, catalog_terms, keyword_terms


@dataclass(frozen=True, slots=True)
class Topic:
    query: str
    body: str


TOPICS = (
    Topic("进程调度", "进程调度使用时间片轮转，分析响应时间与优先级队列。"),
    Topic("图书续借", "图书续借需要检查预约状态和归还期限。"),
    Topic("实验安全", "实验安全包括检查防护眼镜和化学品存储。"),
    Topic("校园交通", "校园交通方案记录自行车停车和接驳车时间。"),
    Topic("论文引用", "论文引用要求核对作者、出版年份及原文出处。"),
    Topic("会议预算", "会议预算包含场地租赁、交通票据和餐饮支出。"),
    Topic("软件测试", "软件测试检查输入边界、异常处理与回归结果。"),
    Topic("图像识别", "图像识别需要检测图片中的文字和物体。"),
    Topic("环境监测", "环境监测记录空气质量、温度和二氧化碳浓度。"),
    Topic("食品保存", "食品保存说明冷藏温度、过期日期和容器清洁。"),
    Topic("登山安全", "登山安全要求携带急救包并留意天气变化。"),
    Topic("音乐排练", "音乐排练安排合唱团成员、地点和乐器。"),
    Topic("数据库事务", "数据库事务使用日志保证提交和故障恢复。"),
    Topic("网络协议", "网络协议说明连接、数据传输与超时处理。"),
    Topic("奖学金申请", "奖学金申请需要准备成绩单和导师签字。"),
    Topic("志愿服务", "志愿服务记录活动时间、岗位和联系人。"),
)


@dataclass(frozen=True, slots=True)
class Scenario:
    files: int
    chunks_per_file: int


SCENARIOS = {
    "design": Scenario(files=1_000, chunks_per_file=24),
    "large": Scenario(files=10_000, chunks_per_file=40),
}


@dataclass(slots=True)
class Fixture:
    paths: AppPaths
    store: LocalStore
    library: Library
    file_count: int
    chunk_count: int
    vector_bytes: int
    source_bytes: int
    database_bytes: int
    file_creation_seconds: float
    index_creation_seconds: float


def summarize_timings(values: list[float]) -> dict[str, float | int]:
    if not values:
        raise ValueError("At least one timing is required")
    return {
        "count": len(values),
        "p50_ms": statistics.median(values),
        "p95_ms": statistics.quantiles(values, n=100, method="inclusive")[94]
        if len(values) > 1
        else values[0],
    }


def build_fixture(root: Path, *, files: int, chunks_per_file: int, vectors: np.ndarray) -> Fixture:
    """Create new files and a synthetic, application-readable SQLite index.

    The index is inserted in batches rather than produced by the document parser.
    Each chunk has the exact same text as the corresponding topic's model input;
    the final unindexed line in each file makes its SHA-256 unique.
    """
    if files < 1 or chunks_per_file < 1:
        raise ValueError("File and chunk counts must be positive")
    vectors = np.asarray(vectors, dtype="<f4")
    if (
        vectors.shape != (len(TOPICS), DIMENSIONS)
        or not np.isfinite(vectors).all()
        or not np.allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-4)
    ):
        raise ValueError("One normalized 512-dimensional vector is required per topic")

    root.mkdir(parents=False, exist_ok=False)
    paths = AppPaths.resolve(root / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    if not store.initialize().fts5_available:
        raise RuntimeError("SQLite FTS5 is unavailable")
    library = Library(paths, store)
    sections = [topic.body + "\n" * 48 for topic in TOPICS]
    body_terms = [" ".join(keyword_terms(section)) for section in sections]
    vector_bytes = [np.ascontiguousarray(vector, dtype="<f4").tobytes() for vector in vectors]

    started = time.perf_counter()
    records = []
    source_bytes = 0
    for index in range(files):
        name = f"document-{index:07d}.txt"
        content = sections[index % len(TOPICS)] * chunks_per_file + f"Synthetic ID {index}\n"
        encoded = content.encode("utf-8")
        file = paths.workspace / name
        file.write_bytes(encoded)
        stat = file.stat()
        source_bytes += len(encoded)
        records.append(
            (
                index + 1,
                name,
                os.path.normcase(name),
                hashlib.sha256(encoded).hexdigest(),
                stat.st_size,
                stat.st_mtime_ns,
                stat.st_ctime_ns,
                f"{stat.st_dev}:{stat.st_ino}",
            )
        )
        if files >= 1_000 and (index + 1) % 1_000 == 0:
            print(f"  synthetic files: {index + 1}/{files}", flush=True)
    file_seconds = time.perf_counter() - started

    started = time.perf_counter()
    with closing(sqlite3.connect(paths.database)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        for start in range(0, files, 64):
            subset = records[start : start + 64]
            file_rows = []
            catalog_rows = []
            section_rows = []
            chunk_rows = []
            fts_rows = []
            for file_id, name, key, digest, size, modified, changed, identity in subset:
                index = file_id - 1
                topic_index = index % len(TOPICS)
                text = sections[topic_index]
                terms = body_terms[topic_index]
                name_terms = " ".join(keyword_terms(name))
                file_rows.append(
                    (file_id, name, key, name, digest, size, modified, changed, identity)
                )
                catalog_rows.append((file_id, catalog_terms(name), ""))
                for chunk_index in range(chunks_per_file):
                    chunk_id = index * chunks_per_file + chunk_index + 1
                    first, last = chunk_index * 48 + 1, (chunk_index + 1) * 48
                    section_location = f"第 {first}–{last} 行"
                    chunk_location = f"第 {first} 行"
                    section_rows.append((chunk_id, file_id, section_location, text, ""))
                    chunk_rows.append(
                        (
                            chunk_id,
                            chunk_id,
                            0,
                            len(text),
                            chunk_location,
                            name_terms,
                            terms,
                            FINGERPRINT,
                            vector_bytes[topic_index],
                        )
                    )
                    fts_rows.append((chunk_id, name_terms, terms))
            with connection:
                connection.executemany(
                    """INSERT INTO files(id, relative_path, path_key, name, extension, status,
                    sha256, version, size, modified_ns, changed_ns, identity)
                    VALUES (?, ?, ?, ?, '.txt', 'ready', ?, 1, ?, ?, ?, ?)""",
                    file_rows,
                )
                connection.executemany(
                    "INSERT INTO file_catalog(rowid, name_terms, path_terms) VALUES (?, ?, ?)",
                    catalog_rows,
                )
                connection.executemany(
                    "INSERT INTO sections(id, file_id, location, text, heading) VALUES (?, ?, ?, ?, ?)",
                    section_rows,
                )
                connection.executemany(
                    """INSERT INTO chunks(id, section_id, start, end, location, name_terms,
                    body_terms, model_fingerprint, vector) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    chunk_rows,
                )
                connection.executemany(
                    "INSERT INTO chunk_fts(rowid, name_terms, body_terms) VALUES (?, ?, ?)",
                    fts_rows,
                )
            if files >= 1_000 and (
                start + len(subset) == files or start // 1_024 != (start + len(subset)) // 1_024
            ):
                print(f"  indexed synthetic files: {start + len(subset)}/{files}", flush=True)
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        file_count = connection.execute("SELECT count(*) FROM files").fetchone()[0]
        chunk_count, actual_vector_bytes = connection.execute(
            "SELECT count(*), coalesce(sum(length(vector)), 0) FROM chunks WHERE vector IS NOT NULL"
        ).fetchone()
    index_seconds = time.perf_counter() - started
    if file_count != files or chunk_count != files * chunks_per_file:
        raise RuntimeError("Synthetic index counts did not match the requested scenario")
    return Fixture(
        paths,
        store,
        library,
        file_count,
        chunk_count,
        actual_vector_bytes,
        source_bytes,
        paths.database.stat().st_size,
        file_seconds,
        index_seconds,
    )


def measure_actual_import(root: Path, fixture: Fixture, *, limit: int = 100) -> dict:
    """Measure actual app parsing/indexing separately, without embedding generation."""
    if limit < 1:
        raise ValueError("Import sample size must be positive")
    sample = root / "actual-import"
    sample.mkdir(exist_ok=False)
    inputs = sample / "input"
    inputs.mkdir()
    files = []
    for index in range(min(limit, fixture.file_count)):
        name = f"document-{index:07d}.txt"
        destination = inputs / name
        shutil.copyfile(fixture.paths.workspace / name, destination)
        files.append(destination)
    paths = AppPaths.resolve(sample / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    store.initialize()
    library = Library(paths, store)
    # The caller created this isolated synthetic root; never use a real library.
    library.project_data = None
    bge_tokenizer()
    started = time.perf_counter()
    result = library.import_files(files)
    seconds = time.perf_counter() - started
    with closing(sqlite3.connect(paths.database)) as connection:
        chunks, vectors = connection.execute(
            "SELECT count(*), count(vector) FROM chunks"
        ).fetchone()
    if result.count != len(files) or result.skipped:
        raise RuntimeError(f"Actual import failed: {result.skipped}")
    if not all(file.status == "ready" for file in store.files()):
        raise RuntimeError("Actual import did not index all sample files")
    return {
        "file_count": len(files),
        "chunk_count": chunks,
        "vector_count": vectors,
        "seconds": seconds,
        "files_per_second": len(files) / seconds,
        "chunks_per_second": chunks / seconds,
        "includes_embedding_generation": False,
    }


def _working_set() -> tuple[int, int] | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(Counters),
        wintypes.DWORD,
    ]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    value = Counters()
    value.cb = ctypes.sizeof(value)
    if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(value), value.cb):
        raise OSError(ctypes.get_last_error(), "GetProcessMemoryInfo failed")
    return int(value.WorkingSetSize), int(value.PeakWorkingSetSize)


class MemorySampler:
    """Sample this process's Windows working set while a measurement runs."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.samples: list[int] = []
        self.process_peak = None

    def _sample(self) -> None:
        memory = _working_set()
        if memory is not None:
            current, self.process_peak = memory
            self.samples.append(current)

    def _run(self) -> None:
        while not self._stop.wait(0.05):
            self._sample()

    def __enter__(self) -> MemorySampler:
        self._sample()
        self._thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self._stop.set()
        self._thread.join()
        self._sample()

    def result(self) -> dict:
        return {
            "sample_interval_ms": 50,
            "start_working_set_bytes": self.samples[0] if self.samples else None,
            "sampled_peak_working_set_bytes": max(self.samples) if self.samples else None,
            "end_working_set_bytes": self.samples[-1] if self.samples else None,
            "process_lifetime_peak_working_set_bytes": self.process_peak,
        }


def _topic_match(result, expected: int, limit: int) -> bool:
    for hit in result.hits[:limit]:
        name = Path(hit.file.name).stem
        try:
            index = int(name.removeprefix("document-"))
        except ValueError:
            continue
        if index % len(TOPICS) == expected:
            return True
    return False


def measure_services(fixture: Fixture, model: Path, *, samples: int) -> dict:
    """Time first and subsequent file-level searches on the same fixture."""
    if samples < 1:
        raise ValueError("At least one warm query is required")
    available_topics = min(fixture.file_count, len(TOPICS))
    reports = {}
    for mode in ("keyword", "semantic", "hybrid"):
        print(f"  {mode}: first query...", flush=True)
        search = Search(fixture.library)
        search.semantic.path = model
        scope = SearchScope(content_only=True)
        with MemorySampler() as cold_memory:
            cold_started = time.perf_counter()
            first = search.find(TOPICS[0].query, mode, scope, wait_for_vectors=False)
            cold_ms = (time.perf_counter() - cold_started) * 1_000
        if first.mode != mode:
            raise RuntimeError(f"{mode} search unavailable: {first.notice}")
        times = []
        warm_queries = []
        first_hits = 0
        top_hits = 0
        with MemorySampler() as memory:
            for index in range(samples):
                topic_index = index % available_topics
                started = time.perf_counter()
                result = search.find(TOPICS[topic_index].query, mode, scope, wait_for_vectors=False)
                elapsed = (time.perf_counter() - started) * 1_000
                times.append(elapsed)
                if result.mode != mode:
                    raise RuntimeError(f"{mode} search unavailable: {result.notice}")
                first_hit = _topic_match(result, topic_index, 1)
                top_hit = _topic_match(result, topic_index, 5)
                first_hits += first_hit
                top_hits += top_hit
                warm_queries.append(
                    {
                        "query": TOPICS[topic_index].query,
                        "elapsed_ms": elapsed,
                        "topic_hit_at_1": first_hit,
                        "topic_hit_at_5": top_hit,
                        "result_count": len(result.hits),
                    }
                )
                if (index + 1) % 4 == 0 or index + 1 == samples:
                    print(f"  {mode}: warm {index + 1}/{samples}", flush=True)
        reports[mode] = {
            "scope": "indexed document content only",
            "wait_for_vectors": False,
            "cold_ms": cold_ms,
            "cold_topic_hit_at_5": _topic_match(first, 0, 5),
            "cold_memory": cold_memory.result(),
            "warm": summarize_timings(times),
            "warm_queries": warm_queries,
            "topic_hit_at_1": first_hits / samples,
            "topic_hit_at_5": top_hits / samples,
            "memory": memory.result(),
            "device": ("gpu" if search.semantic.uses_gpu else "cpu") if mode != "keyword" else None,
        }
    return reports


def measure_desktop(
    fixture: Fixture,
    model: Path,
    *,
    samples: int,
    platform: str = "offscreen",
    background_files: int = 0,
) -> dict:
    """Measure input-to-rendered-results using the real Qt window and event loop."""
    if samples < 1 or background_files < 0:
        raise ValueError("Invalid desktop measurement size")
    os.environ.setdefault("QT_QPA_PLATFORM", platform)
    from PySide6.QtCore import QEvent, QEventLoop, Qt, QTimer
    from PySide6.QtWidgets import QApplication

    from seekfolio.ui.window import MainWindow

    background_root = fixture.paths.root.parent / "background-input"
    if background_files:
        background_root.mkdir(exist_ok=False)
        for index in range(background_files):
            (background_root / f"background-{index:06d}.txt").write_text(
                f"后台增量文档 {index}。同步更新并检索课程资料。\n", encoding="utf-8"
            )
        fixture.library.register_directory(background_root)

    app = QApplication.instance() or QApplication([])
    actual_platform = app.platformName()
    status = fixture.store.initialize()
    # Keep the real window/event loop and monitoring service without displaying
    # a tray icon or stealing focus from the user during a benchmark.
    with patch.object(MainWindow, "_setup_tray"):
        window = MainWindow(fixture.paths, fixture.store, status, monitor=bool(background_files))
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    window.search.semantic.path = model
    page = window.search_page
    captured = []
    original_show = page.show_search

    def show_result(result, *args, **kwargs):
        original_show(result, *args, **kwargs)
        captured.append((time.perf_counter(), result, fixture.store.catalog_revision))

    page.show_search = show_result

    def wait_until(predicate, description: str, timeout: float = 180.0) -> None:
        if predicate():
            return
        loop = QEventLoop()
        poll = QTimer()
        deadline = QTimer()
        deadline.setSingleShot(True)
        poll.timeout.connect(lambda: loop.quit() if predicate() else None)
        deadline.timeout.connect(loop.quit)
        poll.start(20)
        deadline.start(round(timeout * 1_000))
        try:
            # A native Qt event loop releases the GIL while waiting. Repeated
            # Python calls to QTest.qWait starve the Python worker and distort timing.
            loop.exec()
        finally:
            poll.stop()
            deadline.stop()
        if not predicate():
            raise TimeoutError(description)

    def pending_background() -> bool:
        monitor = window.monitor
        return monitor is not None and (monitor._writer.locked() or bool(monitor._jobs))

    def run_query(topic_index: int) -> tuple[float, bool, bool, int]:
        wait_until(
            lambda: window.task is None and not window.search_tasks,
            "Previous desktop task did not finish",
        )
        before = len(captured)
        overlap = pending_background()
        revision = fixture.store.catalog_revision
        started = time.perf_counter()
        page.query.setText(TOPICS[topic_index].query)
        page.find_button.click()
        if not window.search_tasks:
            raise RuntimeError("Desktop search did not start")
        wait_until(
            lambda: len(captured) > before or not window.search_tasks,
            "Desktop search did not display results",
        )
        if len(captured) == before:
            raise RuntimeError(f"Desktop search failed: {window.statusBar().currentMessage()}")
        completed, result, final_revision = captured[-1]
        if result.mode != "hybrid":
            raise RuntimeError(f"Desktop hybrid search unavailable: {result.notice}")
        return (
            (completed - started) * 1_000,
            _topic_match(result, topic_index, 5),
            overlap,
            max(0, final_revision - revision),
        )

    try:
        window.show()
        native_window_visible = None
        if sys.platform == "win32" and actual_platform == "windows":
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            native_window_visible = bool(user32.IsWindowVisible(int(window.winId())))
            if native_window_visible:
                raise RuntimeError("Refusing to benchmark a window visible on the user's desktop")
        window.navigation.setCurrentRow(1)
        page.mode.setCurrentIndex(0)
        if background_files:
            # Record actual overlap; if indexing has already finished we do not claim concurrency.
            def background_ready() -> bool:
                if pending_background():
                    return True
                sources = fixture.store.sources()
                return bool(sources and sources[-1].status == "ready")

            wait_until(background_ready, "Background indexing did not start", timeout=30)
        with MemorySampler() as cold_memory:
            cold_ms, cold_hit, cold_overlap, cold_revisions = run_query(0)
        print("  desktop: first query complete", flush=True)
        times = []
        warm_queries = []
        hits = 0
        overlaps = 0
        changing_queries = 0
        revision_changes = 0
        with MemorySampler() as memory:
            for index in range(samples):
                topic_index = index % min(fixture.file_count, len(TOPICS))
                elapsed, hit, overlap, revisions = run_query(topic_index)
                times.append(elapsed)
                hits += hit
                overlaps += overlap
                changing_queries += revisions > 0
                revision_changes += revisions
                warm_queries.append(
                    {
                        "query": TOPICS[topic_index].query,
                        "elapsed_ms": elapsed,
                        "topic_hit_at_5": hit,
                        "background_pending_at_submit": overlap,
                        "catalog_revisions_during_query": revisions,
                    }
                )
                if (index + 1) % 4 == 0 or index + 1 == samples:
                    print(f"  desktop: warm {index + 1}/{samples}", flush=True)
        return {
            "platform": actual_platform,
            "mode": "hybrid",
            "dont_show_on_screen": window.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen),
            "native_window_visible": native_window_visible,
            "tray_suppressed": window.tray is None,
            "scope": "all file sources and content",
            "wait_for_vectors": not bool(background_files),
            "latency_end": "result list updated; final screen paint not measured",
            "cold_ms": cold_ms,
            "cold_topic_hit_at_5": cold_hit,
            "cold_background_pending_at_submit": cold_overlap,
            "cold_catalog_revisions_during_query": cold_revisions,
            "cold_memory": cold_memory.result(),
            "warm": summarize_timings(times),
            "warm_queries": warm_queries,
            "topic_hit_at_5": hits / samples,
            "background_files": background_files,
            "warm_background_pending_at_submit": overlaps,
            "warm_queries_with_catalog_changes": changing_queries,
            "warm_catalog_revision_increase": revision_changes,
            "memory": memory.result(),
        }
    finally:
        window.shutdown()
        window.monitor = None
        window.close()
        window.deleteLater()
        app.sendPostedEvents(window, QEvent.Type.DeferredDelete)


def run_scenario(
    root: Path,
    model_path: Path,
    *,
    scenario_name: str,
    files: int,
    chunks_per_file: int,
    samples: int,
    ui_samples: int,
    background_files: int,
    qt_platform: str,
    import_sample: int,
    skip_ui: bool,
) -> dict:
    """Run one isolated scenario; caller owns and cleans the new root directory."""
    print("Loading and verifying the real BGE model...", flush=True)
    with MemorySampler() as model_memory:
        started = time.perf_counter()
        model = BgeModel(model_path)
        load_seconds = time.perf_counter() - started
        started = time.perf_counter()
        vectors = model.embed([topic.body + "\n" * 48 for topic in TOPICS])
        embed_seconds = time.perf_counter() - started
        device = "gpu" if model.uses_gpu else "cpu"
    del model
    gc.collect()

    print(
        f"Building synthetic index: {files} files, {files * chunks_per_file} chunks...", flush=True
    )
    with MemorySampler() as build_memory:
        fixture = build_fixture(
            root / "fixture", files=files, chunks_per_file=chunks_per_file, vectors=vectors
        )
    print("Measuring actual application import on a separate sample...", flush=True)
    with MemorySampler() as import_memory:
        real_import = measure_actual_import(root, fixture, limit=import_sample)
    print("Measuring service keyword, semantic and hybrid search...", flush=True)
    services = measure_services(fixture, model_path, samples=samples)

    desktop = None
    if not skip_ui:
        print("Measuring Qt desktop search without background indexing...", flush=True)
        idle = measure_desktop(fixture, model_path, samples=ui_samples, platform=qt_platform)
        print("Measuring Qt desktop search with background indexing...", flush=True)
        concurrent = measure_desktop(
            fixture,
            model_path,
            samples=ui_samples,
            platform=qt_platform,
            background_files=background_files,
        )
        desktop = {"idle": idle, "background_indexing": concurrent}

    return {
        "scenario": scenario_name,
        "environment": {
            "platform": platform_info.platform(),
            "processor": platform_info.processor(),
            "logical_cpus": os.cpu_count(),
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "execution": "source checkout through Python; installed executable is not benchmarked",
        },
        "model": {
            "id": MODEL_ID,
            "sha256": MODEL_SHA256,
            "bytes": MODEL_BYTES,
            "device": device,
            "distinct_topic_vectors": len(TOPICS),
            "load_seconds": load_seconds,
            "encoding_seconds": embed_seconds,
            "memory": model_memory.result(),
        },
        "dataset": {
            "file_count": fixture.file_count,
            "chunk_count": fixture.chunk_count,
            "vector_count": fixture.chunk_count,
            "vector_bytes": fixture.vector_bytes,
            "vector_cache_limit_bytes": VECTOR_CACHE_BYTES,
            "vector_bytes_exceed_cache": fixture.vector_bytes > VECTOR_CACHE_BYTES,
            "source_bytes": fixture.source_bytes,
            "database_bytes": fixture.database_bytes,
            "file_creation_seconds": fixture.file_creation_seconds,
            "direct_sql_index_creation_seconds": fixture.index_creation_seconds,
            "fixture_build_memory": build_memory.result(),
            "method": (
                "Synthetic managed TXT files with valid SHA-256 and file identities. "
                "One BGE vector is computed for each topic and reused for all matching chunks; "
                "the SQLite/FTS rows and vectors are inserted directly rather than parsed by the app. "
                "A final unindexed identifier line makes each file's content hash unique."
            ),
        },
        "actual_import_sample": {**real_import, "memory": import_memory.result()},
        "services": services,
        "desktop": desktop,
        "measurement_notes": [
            "Cold means a fresh in-process Search or Qt window, not a flushed operating-system file cache.",
            "Service measurements use content-only scope and do not populate vectors; desktop uses its default all-file scope.",
            "Warm p50 and p95 use inclusive percentiles; sample counts are recorded for each mode.",
            "Desktop input sets the full query and clicks the button programmatically; human typing and final screen paint are not timed.",
            "Desktop windows use WA_DontShowOnScreen and the tray is suppressed; onscreen Windows painting is not measured.",
            "Topic hit checks whether a top result belongs to the expected synthetic topic, not exact-answer accuracy.",
            "All files, passages and vectors are generated; repeated topic vectors do not model real user content.",
            "The actual import sample measures TXT parsing/indexing and excludes vector generation.",
            "Background overlap counts queries submitted while the index writer was locked or indexing jobs were queued.",
            "Catalog revisions during the query identify actual background database changes; one revision is not necessarily one file.",
            "The background scenario uses the same base index plus newly generated linked TXT files.",
            "Working-set peaks are sampled at 50 ms and may miss shorter spikes.",
        ],
    }


def remove_synthetic_workspace(root: Path, scratch: Path) -> None:
    """Remove only a verified direct child created for this benchmark."""
    base = scratch.resolve(strict=True)
    actual = root.resolve(strict=True)
    info = root.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
    )
    if (
        actual.parent != base
        or not actual.name.startswith("seekfolio-large-benchmark-")
        or not stat.S_ISDIR(info.st_mode)
        or root.is_symlink()
        or reparse
    ):
        raise ValueError("Refusing to remove an unexpected benchmark directory")
    shutil.rmtree(actual)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=tuple(SCENARIOS), default="design")
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--scratch-root", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--files", type=int)
    parser.add_argument("--chunks-per-file", type=int)
    parser.add_argument("--samples", type=int, default=12)
    parser.add_argument("--ui-samples", type=int, default=10)
    parser.add_argument("--background-files", type=int, default=500)
    parser.add_argument("--import-sample", type=int, default=100)
    parser.add_argument("--device", choices=("cpu", "auto"), default="cpu")
    parser.add_argument(
        "--qt-platform",
        choices=("windows", "offscreen"),
        default="windows" if os.name == "nt" else "offscreen",
    )
    parser.add_argument("--skip-ui", action="store_true")
    args = parser.parse_args()
    if not args.model.is_file():
        parser.error("A verified local BGE model file is required")
    if not args.scratch_root.is_dir():
        parser.error("The scratch root must be an existing directory")
    if args.output.exists() or not args.output.parent.is_dir():
        parser.error("The output must be a new file in an existing directory")
    scenario = SCENARIOS[args.scenario]
    files = args.files if args.files is not None else scenario.files
    chunks = args.chunks_per_file if args.chunks_per_file is not None else scenario.chunks_per_file
    if min(files, chunks, args.samples, args.ui_samples, args.import_sample) < 1:
        parser.error("File, chunk and sample counts must be positive")
    if args.background_files < 0:
        parser.error("Background file count cannot be negative")
    scratch = args.scratch_root.resolve(strict=True)
    required_bytes = max(64 * 1024 * 1024, files * chunks * 4096 * 2 + files * 32768)
    free_bytes = shutil.disk_usage(scratch).free
    if free_bytes < required_bytes:
        parser.error(f"Insufficient scratch space: need at least {required_bytes} bytes")
    os.environ["SEEKFOLIO_EMBED_DEVICE"] = args.device
    os.environ["QT_QPA_PLATFORM"] = args.qt_platform
    directory = Path(tempfile.mkdtemp(prefix="seekfolio-large-benchmark-", dir=scratch))
    try:
        root = directory.resolve(strict=True)
        if root.parent != scratch or not root.name.startswith("seekfolio-large-benchmark-"):
            raise RuntimeError("Refusing to use an unexpected temporary benchmark directory")
        print(f"Temporary synthetic workspace: {root}", flush=True)
        report = run_scenario(
            root,
            args.model.resolve(strict=True),
            scenario_name=args.scenario,
            files=files,
            chunks_per_file=chunks,
            samples=args.samples,
            ui_samples=args.ui_samples,
            background_files=args.background_files,
            qt_platform=args.qt_platform,
            import_sample=args.import_sample,
            skip_ui=args.skip_ui,
        )
    finally:
        remove_synthetic_workspace(directory, scratch)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(f"Report written to {args.output}", flush=True)


if __name__ == "__main__":
    main()
