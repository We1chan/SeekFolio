import json
import os
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep

import pytest
from PIL import Image
from pypdf import PdfWriter
from PySide6.QtCore import QEvent, QEventLoop, QPoint, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QSystemTrayIcon,
    QWidget,
)

from seekfolio.config import AppPaths
from seekfolio.library import FileAccessError
from seekfolio.qa import Answer
from seekfolio.search import SearchResult
from seekfolio.storage import LocalStore
from seekfolio.ui.organization import TagDialog
from seekfolio.ui.pages import PAGE_COUNT_ROLE, ROLE
from seekfolio.ui.tray import TrayMenu
from seekfolio.ui.window import MainWindow, Task


@pytest.fixture(scope="module")
def app() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication([])


def click_navigation(window: MainWindow, index: int) -> None:
    item = window.navigation.item(index)
    rect = window.navigation.visualItemRect(item)
    QTest.mouseClick(window.navigation.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())


def test_switching_pages_and_reopening_window(app: QApplication, tmp_path: Path) -> None:
    paths = AppPaths.resolve(tmp_path)
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    window.show()
    app.processEvents()

    try:
        expected = [
            ("文件库", "文件详情"),
            ("智能检索", "原文与引用"),
            ("智能整理", "计划详情"),
            ("设置与任务", "任务详情"),
        ]
        for index, (title, detail) in enumerate(expected):
            click_navigation(window, index)
            heading = window.pages.currentWidget().findChild(QLabel, "PageTitle")
            assert heading is not None and heading.text() == title
            assert window.detail_title.text() == detail
    finally:
        close_window(window)

    reopened_store = LocalStore(paths.database)
    reopened = MainWindow(paths, reopened_store, reopened_store.initialize())
    try:
        assert reopened.navigation.currentItem().text() == "设置与任务"
        assert reopened.detail_title.text() == "任务详情"
    finally:
        close_window(reopened)


def test_settings_opens_the_configured_data_directory(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Path] = []

    def open_url(url: QUrl) -> bool:
        opened.append(Path(url.toLocalFile()))
        return True

    monkeypatch.setattr(QDesktopServices, "openUrl", staticmethod(open_url))
    paths = AppPaths.resolve(tmp_path / "本地 数据")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    window.show()
    app.processEvents()

    try:
        click_navigation(window, 3)
        button = window.pages.currentWidget().findChild(QPushButton, "OpenData")
        assert button is not None and button.isVisible()
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        assert opened == [paths.root]
    finally:
        close_window(window)


def wait_for_task(window: MainWindow) -> None:
    def busy() -> bool:
        return (
            window.task is not None
            or bool(window.search_tasks)
            or window._pending_search is not None
            or window.catalog_task is not None
            or window.preview_task is not None
            or window._preview_pending is not None
            or window.organization_task is not None
            or window._organization_pending_task is not None
        )

    if not busy():
        return
    loop = QEventLoop()
    poll = QTimer()

    def check() -> None:
        if not busy():
            loop.quit()

    poll.timeout.connect(check)
    poll.start(20)
    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(loop.quit)
    timeout.start(10_000)
    loop.exec()
    assert not busy(), "SeekFolio background task did not finish"


def close_window(window: MainWindow) -> None:
    window.close()
    wait_for_task(window)
    window.deleteLater()
    QApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)


def test_cancellation_before_thread_start_is_visible_to_the_operation(app: QApplication) -> None:
    parent = QWidget()
    task = Task(parent, lambda stopped: stopped(), lambda _: None)
    try:
        task.interrupt()
        task.start()
        assert task.wait(5000)
        assert task.result is True
    finally:
        task.wait()
        task.deleteLater()
        parent.deleteLater()


@pytest.mark.parametrize("ask", [False, True], ids=["search", "question"])
def test_search_or_question_can_be_cancelled_without_showing_a_late_result(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ask: bool
) -> None:
    started, release = Event(), Event()
    saw_cancel = []
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    window.show()
    try:
        wait_for_task(window)
        note = tmp_path / "previous.txt"
        note.write_text("Existing file", encoding="utf-8")
        window.library.import_files([note])
        window.library_page.show_files(store.files(), store.counts(), 0)

        def delayed(*args, **kwargs):
            cancelled = args[4] if ask else kwargs["cancelled"]
            started.set()
            assert release.wait(5)
            saw_cancel.append(cancelled())
            return (
                Answer("old answer", (), "old result")
                if ask
                else SearchResult((), "keyword", "old result")
            )

        monkeypatch.setattr(
            window.questions if ask else window.search, "ask" if ask else "find", delayed
        )
        window.navigation.setCurrentRow(1)
        window.search_page.query.setText("first question")
        window.search_page.show_search(SearchResult((), "keyword", "previous result"))
        window._search(ask)
        assert started.wait(5)
        cancel = window.findChild(QPushButton, "CancelSearchTask")
        assert cancel is not None and cancel.isVisible() and cancel.isEnabled()
        assert window.library_page.files.isEnabled()
        assert window.settings_page.tasks.isEnabled()
        assert not window.library_page.import_button.isEnabled()
        assert "上一轮" in window.search_page.note.text()
        assert "previous result" in window.search_page.note.text()
        window.navigation.setCurrentRow(0)
        assert window.navigation.currentRow() == 0
        window.library_page.files.setCurrentRow(0)
        assert not window.library_page.preview_button.isEnabled()
        window.statusBar().clearMessage()
        assert cancel.isVisible()
        QTest.mouseClick(cancel, Qt.MouseButton.LeftButton)
        assert not cancel.isEnabled()
        release.set()
        wait_for_task(window)
        assert saw_cancel == [True]
        assert "old result" not in window.search_page.note.text()
        assert "old answer" not in window.search_page.answer.toPlainText()
        assert not cancel.isVisible()
        assert window.library_page.import_button.isEnabled()

        monkeypatch.setattr(
            window.search,
            "find",
            lambda *_args, **_kwargs: SearchResult((), "keyword", "new result"),
        )
        window.navigation.setCurrentRow(1)
        window.search_page.query.setText("new question")
        window._search(False)
        wait_for_task(window)
        assert "new result" in window.search_page.note.text()
    finally:
        release.set()
        close_window(window)


@pytest.mark.parametrize("changed", ["query", "mode"])
def test_search_discards_result_when_query_changes_while_it_runs(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    started, release = Event(), Event()
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    try:
        wait_for_task(window)

        def delayed(*_args, **_kwargs):
            started.set()
            assert release.wait(5)
            return SearchResult((), "keyword", "obsolete result")

        monkeypatch.setattr(window.search, "find", delayed)
        window.search_page.query.setText("old question")
        window._search(False)
        assert started.wait(5)
        if changed == "query":
            window.search_page.query.setText("new question")
        else:
            window.search_page.mode.setCurrentIndex(1)
        release.set()
        wait_for_task(window)
        assert "obsolete result" not in window.search_page.note.text()
    finally:
        release.set()
        close_window(window)


@pytest.mark.parametrize("outcome", ["cancel", "replace", "away"])
def test_changed_selection_during_search_restores_only_the_current_preview(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    started, release = Event(), Event()
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    window.show()
    try:
        wait_for_task(window)
        for name, marker in (("a", "FirstBody"), ("b", "SecondBody"), ("c", "ReplacementBody")):
            source = tmp_path / f"{name}.txt"
            source.write_text(f"CommonNeedle {marker}", encoding="utf-8")
            window.library.import_files([source])
        old = window.search.find("CommonNeedle", "keyword")
        replacement = window.search.find("ReplacementBody", "keyword")
        assert len(old.hits) == 3 and len(replacement.hits) == 1
        window.navigation.setCurrentRow(1)
        page = window.search_page
        page.query.setText("CommonNeedle")
        page.mode.setCurrentIndex(1)
        page.show_search(old)
        wait_for_task(window)

        def row(name):
            return next(
                index
                for index in range(page.results.count())
                if page.results.item(index).data(ROLE).passage.file.name == f"{name}.txt"
            )

        page.results.setCurrentRow(row("a"))
        wait_for_task(window)
        assert "FirstBody" in window.preview.toPlainText()
        previewed = []
        original_preview = window.library.preview_snapshot

        def track_preview(chunk_id, version):
            previewed.append(chunk_id)
            return original_preview(chunk_id, version)

        def delayed(*_args, **_kwargs):
            started.set()
            assert release.wait(5)
            return replacement

        monkeypatch.setattr(window.library, "preview_snapshot", track_preview)
        monkeypatch.setattr(window.search, "find", delayed)
        page.query.setText("slow query")
        window._search(False)
        assert started.wait(5)
        page.results.setCurrentRow(row("b"))
        assert not window.preview.toPlainText()
        preview_loop = QEventLoop()
        preview_poll = QTimer()
        preview_poll.timeout.connect(
            lambda: (
                preview_loop.quit()
                if window.preview_task is None and window._preview_pending is None
                else None
            )
        )
        preview_poll.start(20)
        QTimer.singleShot(3000, preview_loop.quit)
        preview_loop.exec()
        assert window.search_tasks
        assert "SecondBody" in window.preview.toPlainText()
        selected = page.results.item(row("b")).data(ROLE).passage
        assert previewed == [selected.chunk_id]
        if outcome == "away":
            window.navigation.setCurrentRow(0)
        if outcome != "replace":
            QTest.mouseClick(window.cancel_search, Qt.MouseButton.LeftButton)
        release.set()
        wait_for_task(window)

        if outcome == "away":
            window.navigation.setCurrentRow(1)
            wait_for_task(window)
        if outcome == "replace":
            expected = replacement.hits[0].passages[0].chunk_id
            assert "ReplacementBody" in window.preview.toPlainText()
        else:
            expected = selected.chunk_id
            assert "SecondBody" in window.preview.toPlainText()
        assert previewed[-1] == expected
    finally:
        release.set()
        close_window(window)


def test_changed_selection_during_preview_does_not_show_the_old_file(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = Event(), Event()
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    window.show()
    try:
        wait_for_task(window)
        for name in ("a", "b"):
            source = tmp_path / f"{name}.txt"
            source.write_text(f"CommonNeedle {name} body", encoding="utf-8")
            window.library.import_files([source])
        result = window.search.find("CommonNeedle", "keyword")
        assert len(result.hits) == 2
        page = window.search_page
        page.query.setText("CommonNeedle")
        page.show_search(result)
        a_index = next(
            i
            for i in range(page.results.count())
            if page.results.item(i).data(ROLE).passage.file.name == "a.txt"
        )
        b_index = 1 - a_index
        a_chunk = page.results.item(a_index).data(ROLE).passage.chunk_id
        page.results.setCurrentRow(a_index)
        original = window.library.preview_snapshot
        shown = []
        original_show = window._show_preview_payload

        def delayed(chunk_id, version):
            if chunk_id == a_chunk:
                started.set()
                assert release.wait(5)
            return original(chunk_id, version)

        def show(payload, *args, **kwargs):
            if payload is not None:
                shown.append(payload.file.name)
            original_show(payload, *args, **kwargs)

        monkeypatch.setattr(window.library, "preview_snapshot", delayed)
        monkeypatch.setattr(window, "_show_preview_payload", show)
        window.navigation.setCurrentRow(1)
        assert started.wait(5)
        page.results.setCurrentRow(b_index)
        assert not window.preview.toPlainText()
        release.set()
        wait_for_task(window)
        assert shown == ["b.txt"]
        assert "b body" in window.preview.toPlainText()
    finally:
        release.set()
        close_window(window)


def test_non_cancellable_write_hides_search_cancel_and_rejects_a_second_task(
    app: QApplication, tmp_path: Path
) -> None:
    started, release = Event(), Event()
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    window.show()
    try:
        wait_for_task(window)

        def writing(_stop):
            started.set()
            assert release.wait(5)

        window._start("正在整理…", writing, lambda _: None, writes=True)
        assert started.wait(5)
        cancel = window.findChild(QPushButton, "CancelSearchTask")
        assert cancel is not None and not cancel.isVisible()
        assert not window.organize_page.apply.isEnabled()
        second = []
        window._start("another", lambda _: second.append(True), lambda _: None)
        assert "当前" in window.statusBar().currentMessage()
        release.set()
        wait_for_task(window)
        assert not second
    finally:
        release.set()
        close_window(window)


def test_navigation_preference_waits_for_the_foreground_task(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = Event(), Event()
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    window.show()
    try:
        wait_for_task(window)
        writes = []
        original = store.set_preference

        def track_preference(key, value):
            writes.append((key, value))
            original(key, value)

        def delayed(*_args, **_kwargs):
            started.set()
            assert release.wait(5)
            return SearchResult((), "keyword")

        monkeypatch.setattr(store, "set_preference", track_preference)
        monkeypatch.setattr(window.search, "find", delayed)
        window.search_page.query.setText("question")
        window._search(False)
        assert started.wait(5)
        window.navigation.setCurrentRow(3)
        window._reload_library()
        for _ in range(100):
            QTest.qWait(20)
            if window.catalog_task is None:
                break
        assert window.catalog_task is None
        assert not writes
        release.set()
        wait_for_task(window)
        from seekfolio.ui.tools import HISTORY_KEY

        assert [key for key, _ in writes] == [HISTORY_KEY, "last_page"]
        assert writes[-1] == ("last_page", "settings")
    finally:
        release.set()
        close_window(window)


def test_changed_search_conditions_mark_existing_results_as_previous(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    try:
        wait_for_task(window)
        monkeypatch.setattr(
            window.search,
            "find",
            lambda *_args, **_kwargs: SearchResult((), "keyword", "old result"),
        )
        window.search_page.query.setText("old question")
        window._search(False)
        wait_for_task(window)
        assert "old result" in window.search_page.note.text()
        assert "上一轮" not in window.search_page.note.text()
        window.search_page.query.setText("new question")
        assert "上一轮" in window.search_page.note.text()
        window.search_page.sort.setCurrentIndex(1)
        assert "上一轮" in window.search_page.note.text()
    finally:
        close_window(window)


def test_cancelled_remote_question_keeps_the_request_warning_visible(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = Event(), Event()
    monkeypatch.setenv("SEEKFOLIO_LLM_URL", "https://provider.invalid/chat")
    monkeypatch.setenv("SEEKFOLIO_LLM_MODEL", "mock")
    monkeypatch.setenv("SEEKFOLIO_LLM_API_KEY", "example-key")
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    window.show()
    try:
        wait_for_task(window)

        def delayed(_question, _mode, _scope, remote, _stop, **_kwargs):
            assert remote is not None
            started.set()
            assert release.wait(5)
            return Answer("", (), "已取消等待；已发送的远程请求可能仍在处理。")

        monkeypatch.setattr(window.questions, "ask", delayed)
        window.navigation.setCurrentRow(3)
        window.settings_page.remote.setChecked(True)
        window.navigation.setCurrentRow(1)
        window.search_page.query.setText("question")
        window._search(True)
        assert started.wait(5)
        QTest.mouseClick(window.cancel_search, Qt.MouseButton.LeftButton)
        release.set()
        wait_for_task(window)
        assert "远程请求可能仍在处理" in window.search_page.note.text()
        assert "远程请求可能仍在处理" in window.statusBar().currentMessage()
    finally:
        release.set()
        close_window(window)


@pytest.mark.parametrize("action", ["cancel", "close", "shutdown"])
def test_remote_cancel_prevents_compatibility_retry_and_new_task_uses_fresh_event(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    import seekfolio.qa as qa

    monkeypatch.setattr(qa, "REMOTE_POLL_SECONDS", 1.0)
    request_started, release_error = Event(), Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            if len(requests) == 1:
                request_started.set()
                release_error.wait(5)
                content = b'{"error":{"message":"Unsupported response_format"}}'
                self.send_response(400)
            else:
                item = json.loads(body["messages"][1]["content"])["evidence"][0]
                answer = {
                    "answer": "New answer [1]",
                    "citations": [{"chunk_id": item["chunk_id"], "version": item["version"]}],
                }
                content = json.dumps(
                    {"choices": [{"message": {"content": json.dumps(answer)}}]}
                ).encode()
                self.send_response(200)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            try:
                self.wfile.write(content)
            except OSError:
                pass

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        monkeypatch.setenv("SEEKFOLIO_LLM_URL", f"http://127.0.0.1:{server.server_port}/chat")
        monkeypatch.setenv("SEEKFOLIO_LLM_MODEL", "mock")
        monkeypatch.setenv("SEEKFOLIO_LLM_API_KEY", "example-key")
        paths = AppPaths.resolve(tmp_path / "app")
        paths.prepare()
        store = LocalStore(paths.database)
        window = MainWindow(paths, store, store.initialize())
        window.show()
        helper = None
        try:
            wait_for_task(window)
            note = tmp_path / "note.txt"
            note.write_text("UniqueKeyword verified evidence", encoding="utf-8")
            window.library.import_files([note])
            window.navigation.setCurrentRow(3)
            window.settings_page.remote.setChecked(True)
            window.navigation.setCurrentRow(1)
            window.search_page.mode.setCurrentIndex(1)
            window.search_page.query.setText("UniqueKeyword")
            window._search(True)
            assert request_started.wait(5)
            if action == "cancel":
                QTest.mouseClick(window.cancel_search, Qt.MouseButton.LeftButton)
                release_error.set()
            elif action == "close":
                window.close()
                release_error.set()
            else:
                helper = Thread(target=lambda: (sleep(0.05), release_error.set()), daemon=True)
                helper.start()
                window.shutdown()
            wait_for_task(window)
            deadline = monotonic() + 3
            while qa._REMOTE_SLOT.locked() and monotonic() < deadline:
                QTest.qWait(20)
            assert not qa._REMOTE_SLOT.locked()
            assert len(requests) == 1

            if action == "cancel":
                window._search(True)
                wait_for_task(window)
                assert len(requests) == 2
                assert window.search_page.answer.toPlainText() == "New answer [1]"
        finally:
            release_error.set()
            if helper is not None:
                helper.join(timeout=2)
            close_window(window)
            server.shutdown()
            server_thread.join(timeout=3)


@pytest.mark.parametrize("present", [False, True])
def test_settings_reports_the_legacy_login_startup_entry(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, present: bool
) -> None:
    monkeypatch.setattr(
        "seekfolio.ui.window.legacy_startup_registered", lambda: present, raising=False
    )
    monkeypatch.setattr("seekfolio.ui.window.starts_with_windows", lambda: False)
    monkeypatch.setattr(
        "seekfolio.ui.window.set_startup", lambda _: pytest.fail("unexpected registry write")
    )
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize(), startup_allowed=True)
    window.show()
    try:
        wait_for_task(window)
        window.navigation.setCurrentRow(3)
        notice = window.settings_page.findChild(QLabel, "LegacyStartupNotice")
        assert notice is not None and notice.isVisible() is present
        if present:
            assert "FileMind" in notice.text() and "启动" in notice.text()
    finally:
        close_window(window)


def test_first_search_after_mode_switch_replaces_multiple_results(
    app: QApplication, tmp_path: Path
) -> None:
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    notes = tmp_path / "ooad-notes.txt"
    notes.write_text("OOAD: draw the class diagram.", encoding="utf-8")
    slides = tmp_path / "ooad-review.txt"
    slides.write_text("OOAD: review the sequence diagram.", encoding="utf-8")
    try:
        assert window.library.import_files([notes, slides]).count == 2
        window.show()
        click_navigation(window, 1)
        page = window.search_page
        page.query.setText("ooad")
        QTest.mouseClick(page.find_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert page.results.count() == 2
        assert "语义检索未启用" in page.note.text()

        keyword = next(
            choice
            for choice in page.findChildren(QPushButton, "ModeChoice")
            if choice.text() == "关键词"
        )
        QTest.mouseClick(keyword, Qt.MouseButton.LeftButton)
        QTest.mouseClick(page.find_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert page.results.count() == 2
        assert page.note.text() == "找到 2 个相关文件"
        assert "OOAD" in window.preview.toPlainText()

        page.query.setText("unmatched-workshop")
        QTest.mouseClick(page.find_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert page.results.count() == 0
        assert page.note.text() == "未找到匹配文件。"
        assert window.preview.isHidden()
        assert not window.ask_file.isEnabled()
    finally:
        close_window(window)


def test_search_type_source_and_file_filters_refresh_results(
    app: QApplication, tmp_path: Path
) -> None:
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    groups = {
        "图片": (".png", ".jpeg"),
        "文档": (".doc", ".pdf", ".md", ".txt"),
        "表格": (".xls", ".xlsx"),
        "PPT": (".ppt", ".pptm"),
        "压缩文件": (".zip", ".tar.gz"),
    }
    folder = tmp_path / "linked"
    folder.mkdir()
    linked_names = {f"shared{ext}" for group in groups.values() for ext in group} | {"shared.exe"}
    for name in linked_names:
        (folder / name).touch()
    managed = tmp_path / "shared-managed.txt"
    managed.write_text("共享文件", encoding="utf-8")

    try:
        wait_for_task(window)
        window.library.register_directory(folder)
        source = store.sources()[0]
        window.library.scan(source, lambda: False, catalog_only=True)
        assert window.library.import_files([managed]).count == 1
        window.show()
        click_navigation(window, 1)
        window._reload_library()
        wait_for_task(window)
        page = window.search_page
        QTest.mouseClick(page.filter_button, Qt.MouseButton.LeftButton)
        assert page.file_type.isVisible()
        assert [page.file_type.itemText(i) for i in range(page.file_type.count())] == [
            "全部类型",
            *groups,
        ]

        def filenames() -> set[str]:
            return {
                page.results.item(i).data(Qt.ItemDataRole.UserRole).name
                for i in range(page.results.count())
            }

        page.mode.setCurrentIndex(3)
        page.query.setText("shared")
        QTest.mouseClick(page.find_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        all_names = filenames()
        assert all_names == linked_names | {managed.name}

        for title, extensions in groups.items():
            page.file_type.setCurrentText(title)
            wait_for_task(window)
            expected = {f"shared{ext}" for ext in extensions}
            if title == "文档":
                expected.add(managed.name)
            assert filenames() == expected

        page.file_type.setCurrentText("文档")
        wait_for_task(window)
        source_index = page.source.findData(source.id)
        assert source_index >= 0
        page.source.setCurrentIndex(source_index)
        wait_for_task(window)
        assert filenames() == {f"shared{ext}" for ext in groups["文档"]}
        sheet = next(file for file in store.files() if file.extension == ".xlsx")
        page.set_file_scope((sheet.id,))
        wait_for_task(window)
        assert not filenames()
        QTest.mouseClick(page.clear_scope_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert filenames() == all_names
        assert page.scope_banner.isHidden()
    finally:
        close_window(window)


def test_library_filter_discards_a_slow_obsolete_query(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = AppPaths.resolve(tmp_path)
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    started, release = Event(), Event()
    files = store.files
    applied = []
    show_files = window.library_page.show_files

    def slower_files(**kwargs):
        if kwargs.get("name") == "old":
            started.set()
            assert release.wait(10)
        return files(**kwargs)

    def record_files(records, counts, offset):
        applied.append([file.name for file in records])
        show_files(records, counts, offset)

    try:
        window.show()
        wait_for_task(window)
        store.register_file(None, Path("old.txt"), "old.txt")
        store.register_file(None, Path("new.txt"), "new.txt")
        monkeypatch.setattr(store, "files", slower_files)
        monkeypatch.setattr(window.library_page, "show_files", record_files)
        window.library_page.filter.setText("old")
        for _ in range(100):
            QTest.qWait(10)
            if started.is_set():
                break
        assert started.is_set()
        click_navigation(window, 3)
        assert window.pages.currentIndex() == 3
        window.library_page.filter.setText("new")
        release.set()
        QTest.qWait(200)
        wait_for_task(window)
        assert applied == [["new.txt"]]
    finally:
        release.set()
        close_window(window)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows managed moves")
def test_desktop_organization_flow(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "计算机学院_跨学期课程项目阶段验收材料（含代码及实验记录）_最终提交版.txt"
    source.write_text("FIRST/FOLLOW 用于构造预测分析表。", encoding="utf-8")
    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileNames",
        staticmethod(lambda *a, **k: ([str(source)], "")),
    )
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    window.resize(920, 580)
    window.show()

    def click(control: QPushButton) -> None:
        assert control.isVisible() and control.isEnabled()
        QTest.mouseClick(control, Qt.MouseButton.LeftButton)
        wait_for_task(window)

    def answer(control: QPushButton, response: QMessageBox.StandardButton) -> None:
        def confirm() -> None:
            modal = app.activeModalWidget()
            modal.button(response).click()

        QTimer.singleShot(0, confirm)
        click(control)

    try:
        click_navigation(window, 2)
        wait_for_task(window)
        page = window.organize_page
        assert "导入副本" in page.file_summary.text()
        assert not page.preview.isEnabled()
        assert window.width() == 920
        click_navigation(window, 0)
        click(window.library_page.import_button)
        click(window.library_page.import_button)
        click_navigation(window, 1)
        window.search_page.query.setText("FIRST/FOLLOW")
        click(window.search_page.find_button)
        assert window.search_page.results.count() == 1
        window.search_page.ask_action.trigger()
        wait_for_task(window)
        assert "原文摘录" in window.search_page.note.text()
        results = window.search_page.results
        citation = results.item(0)
        QTest.mouseClick(
            results.viewport(),
            Qt.MouseButton.LeftButton,
            pos=results.visualItemRect(citation).center(),
        )
        wait_for_task(window)
        assert "预测分析表" in window.preview.toPlainText()

        click_navigation(window, 2)
        wait_for_task(window)
        assert page.files.count() == 2
        assert source.name in page.files.item(0).toolTip()
        selected = page.selected_file()
        assert selected is not None and source.name in page.detail_text.toPlainText()
        click(page.suggestion)
        assert page.tag_input.text() == "文档"
        page.tag_input.setText("文档，课程项目")
        click(page.save_tags)
        assert store.tags()[selected.id] == ("文档", "课程项目")
        page.filter.setText("没有这个标签")
        assert "没有符合" in page.file_summary.text()
        assert page.tag_panel.isHidden()
        page.filter.clear()

        page.tabs.setCurrentIndex(1)
        assert page.duplicates.count() == 2
        page.duplicates.setCurrentRow(0)
        location_one = page.detail_text.toPlainText()
        page.duplicates.setCurrentRow(1)
        location_two = page.detail_text.toPlainText()
        assert location_one != location_two and "SHA-256" in location_two
        page.tabs.setCurrentIndex(0)
        page.files.setCurrentRow(0)
        QTest.keyClick(page.files, Qt.Key.Key_Space)
        assert len(page.checked_files()) == 1
        click(page.preview)
        assert page.tabs.currentIndex() == 2 and page.plan is not None
        intent = page.plan.items[0]
        origin, target = paths.workspace / intent.origin, paths.workspace / intent.destination
        assert str(origin) in page.detail_text.toPlainText()
        assert str(target) in page.detail_text.toPlainText()
        assert origin.is_file() and not target.exists()
        answer(page.apply, QMessageBox.StandardButton.Cancel)
        assert origin.is_file() and not target.exists()
        answer(page.apply, QMessageBox.StandardButton.Yes)
        assert target.is_file() and not origin.exists()
        assert "1 项已移动" in page.plan_summary.text()
    finally:
        close_window(window)

    reopened_store = LocalStore(paths.database)
    window = MainWindow(paths, reopened_store, reopened_store.initialize())
    window.show()
    try:
        wait_for_task(window)
        assert window.navigation.currentItem().text() == "智能整理"
        page = window.organize_page
        page.tabs.setCurrentIndex(2)
        assert "1 项已移动" in page.plan_summary.text()
        answer(page.undo, QMessageBox.StandardButton.Yes)
        assert origin.is_file() and not target.exists()
        assert "1 项已撤销" in page.plan_summary.text()
        assert reopened_store.tags()[selected.id] == ("文档", "课程项目")
    finally:
        close_window(window)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows startup visibility")
def test_tray_activation_restores_native_window_controls(tmp_path: Path) -> None:
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    program = """
import sys
from pathlib import Path

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication, QSystemTrayIcon
import win32api
import win32con
import win32gui

from seekfolio.config import AppPaths
from seekfolio.storage import LocalStore
from seekfolio.ui.window import MainWindow

app = QApplication([])
paths = AppPaths.resolve(Path(sys.argv[1]))
paths.prepare()
store = LocalStore(paths.database)
window = MainWindow(paths, store, store.initialize())
try:
    assert not window.isVisible()
    window._tray_activated(QSystemTrayIcon.ActivationReason.Trigger)
    app.processEvents()
    hwnd = int(window.winId())
    assert win32gui.IsWindowVisible(hwnd), "SeekFolio window is hidden at the Win32 level"
    style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
    assert style & win32con.WS_CAPTION == win32con.WS_CAPTION

    integrated = app.styleHints().accessibility().contrastPreference() != Qt.ContrastPreference.HighContrast
    assert window._caption_buttons.isVisible() == integrated

    def assert_caption_targets():
        left, top, right, _ = win32gui.GetWindowRect(hwnd)
        _, client_y = win32gui.ClientToScreen(hwnd, (0, 0))
        scale = window.devicePixelRatioF()
        caption_y = client_y + round(16 * scale) if integrated else (top + client_y) // 2
        position = win32api.MAKELONG((left + right) // 2, caption_y)
        assert win32gui.SendMessage(hwnd, win32con.WM_NCHITTEST, 0, position) == win32con.HTCAPTION
        if integrated:
            expected = (win32con.HTMINBUTTON, win32con.HTMAXBUTTON, win32con.HTCLOSE)
            for control, hit in zip(window._caption_controls, expected, strict=True):
                assert win32gui.SendMessage(hwnd, win32con.WM_NCHITTEST, 0, button_pos(control)) == hit

    def button_pos(control):
        x, y = win32gui.ClientToScreen(hwnd, (0, 0))
        scale = window.devicePixelRatioF()
        point = control.mapTo(window, control.rect().center())
        return win32api.MAKELONG(x + round(point.x() * scale), y + round(point.y() * scale))

    assert_caption_targets()
    for _ in range(5):
        for target_state in (True, False):
            if integrated:
                hit = win32con.HTMAXBUTTON
                position = button_pos(window._maximize_button)
                win32gui.SendMessage(hwnd, win32con.WM_NCLBUTTONDOWN, hit, position)
                win32gui.SendMessage(hwnd, win32con.WM_NCLBUTTONUP, hit, position)
            else:
                command = win32con.SC_MAXIMIZE if target_state else win32con.SC_RESTORE
                win32gui.SendMessage(hwnd, win32con.WM_SYSCOMMAND, command, 0)
            app.processEvents()
            assert window.isMaximized() == target_state
            assert_caption_targets()
finally:
    window.close()
    window.deleteLater()
    app.sendPostedEvents(window, QEvent.Type.DeferredDelete)
"""
    run = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path / "app")],
        startupinfo=startup,
        env=dict(os.environ, QT_QPA_PLATFORM="windows"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    assert run.returncode == 0, run.stdout + run.stderr


def test_tray_menu_tracks_index_state_while_main_window_is_hidden(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    monkeypatch.setattr(QSystemTrayIcon, "show", lambda _: None)
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize(), monitor=True)
    try:
        assert window.tray is not None and window.monitor is not None
        menu = window.tray.contextMenu()
        assert isinstance(menu, TrayMenu)
        assert not window.isVisible()
        assert "已启用" in window.tray.toolTip()

        menu.popup(QPoint(100, 100))
        menu.setActiveAction(menu.open_window)
        QTest.keyClick(menu, Qt.Key.Key_Down)
        assert menu.activeAction() == menu.toggle_pause
        QTest.keyClick(menu, Qt.Key.Key_Return)
        assert window.monitor.paused and window.settings_page.pause.isChecked()
        assert menu.toggle_pause.text() == "恢复后台索引"
        assert "已暂停" in window.tray.toolTip()
        assert menu.refresh_index.isEnabled()

        one_time_refreshes = []
        monkeypatch.setattr(window.library, "refresh", lambda _: one_time_refreshes.append(True))
        menu.refresh_index.trigger()
        wait_for_task(window)
        assert one_time_refreshes == [True] and window.monitor.paused

        window.settings_page.pause.setChecked(False)
        assert not window.monitor.paused
        assert menu.toggle_pause.text() == "暂停后台索引"
        requests = []
        monkeypatch.setattr(window.monitor, "refresh", lambda: requests.append(True))
        menu.refresh_index.trigger()
        assert requests == [True]

        window._update_title_bar(Qt.ContrastPreference.HighContrast)
        assert not menu.styleSheet()
        assert menu.open_window.isEnabled()
        window._update_title_bar(Qt.ContrastPreference.NoPreference)
        assert menu.styleSheet()
    finally:
        window.shutdown()
        window.tray.hide()
        window.deleteLater()
        app.sendPostedEvents(window, QEvent.Type.DeferredDelete)


def test_desktop_import_search_and_open_citation(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "编译原理.txt"
    source.write_text("用 FIRST/FOLLOW 构造预测分析表。", encoding="utf-8")
    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileNames",
        staticmethod(lambda *a, **k: ([str(source)], "")),
    )
    monkeypatch.setenv("SEEKFOLIO_LLM_URL", "https://provider.invalid/v1/chat/completions")
    monkeypatch.setenv("SEEKFOLIO_LLM_MODEL", "mock")
    monkeypatch.setenv("SEEKFOLIO_LLM_API_KEY", "example-key")
    requests = []

    def mock_answer(settings, question, evidence):
        requests.append((settings.model, question))
        passage = evidence[0].passage
        return {
            "answer": "FIRST/FOLLOW 用来构造预测分析表。[1]",
            "citations": [{"chunk_id": passage.chunk_id, "version": passage.file.version}],
        }

    monkeypatch.setattr("seekfolio.qa._request_answer", mock_answer)
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    window.show()
    app.processEvents()
    try:
        QTest.mouseClick(window.library_page.import_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert window.library_page.files.count() == 1
        assert "已索引" in window.library_page.files.item(0).text()
        click_navigation(window, 1)
        window.search_page.query.setText("FIRST/FOLLOW")
        QTest.mouseClick(window.search_page.find_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert window.search_page.results.count() == 1
        assert "语义检索未启用" in window.search_page.note.text()

        window.search_page.ask_action.trigger()
        wait_for_task(window)
        assert "原文摘录" in window.search_page.note.text()
        assert not requests

        click_navigation(window, 3)
        assert window.settings_page.remote.isEnabled()
        window.settings_page.remote.click()
        click_navigation(window, 1)
        window.search_page.ask_action.trigger()
        wait_for_task(window)
        assert requests == [("mock", "FIRST/FOLLOW")]
        assert window.search_page.answer.isVisible()
        assert window.search_page.answer.toPlainText().endswith("[1]")
        citation = window.search_page.results.item(0)
        assert citation.text().startswith("[1] 编译原理.txt")
        result_list = window.search_page.results
        QTest.mouseClick(
            result_list.viewport(),
            Qt.MouseButton.LeftButton,
            pos=result_list.visualItemRect(citation).center(),
        )
        wait_for_task(window)
        assert window.preview.isVisible()
        assert "第 1 行" in window.detail_hint.text()
        assert window.preview.toPlainText() == source.read_text(encoding="utf-8")
        monkeypatch.setattr(
            "seekfolio.ui.window.QInputDialog.getText", lambda *args: ("FIRST/FOLLOW", True)
        )
        citation_file_id = window._result_file().id
        window.ask_file.click()
        wait_for_task(window)
        assert window.search_page.file_ids == (citation_file_id,)
        assert len(requests) == 2
    finally:
        close_window(window)


@pytest.mark.parametrize("entry", ["citation", "file"])
def test_pdf_preview_reads_and_verifies_one_snapshot(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    from samples.materialize import write_pdf
    from seekfolio import library as library_module

    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    try:
        wait_for_task(window)
        source = tmp_path / "snapshot.pdf"
        write_pdf(source, ["Snapshot source text"])
        window.library.import_files([source])
        file = store.files()[0]
        passage = store.first_passage(file.id)
        assert passage is not None
        original_read = library_module._read
        reads = []

        def counted_read(path, info):
            reads.append(path)
            return original_read(path, info)

        monkeypatch.setattr(library_module, "_read", counted_read)
        if entry == "citation":
            payload = window._load_passage_preview(passage, "", lambda: False)
        else:
            result = []
            monkeypatch.setattr(window.library_page, "selected_file", lambda: file)
            monkeypatch.setattr(
                window,
                "_start_preview",
                lambda operation, _completed: result.append(operation(lambda: False)),
            )
            window._preview_file()
            payload = result[0]
        assert payload is not None
        verified, data = payload.passage, payload.pdf_data
        assert verified is not None
        assert reads == [window.library.path_for(file)]
        assert verified.chunk_id == passage.chunk_id
        assert data == source.read_bytes()
        assert sha256(data).hexdigest() == verified.file.sha256
    finally:
        close_window(window)


@pytest.mark.parametrize("mutation", ["before", "during"])
def test_pdf_preview_rejects_changed_files_and_stale_versions(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    from samples.materialize import write_pdf
    from seekfolio import library as library_module

    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    try:
        wait_for_task(window)
        source = tmp_path / "snapshot.pdf"
        write_pdf(source, ["Snapshot source text"])
        window.library.import_files([source])
        file = store.files()[0]
        passage = store.first_passage(file.id)
        assert passage is not None
        stale = replace(passage, file=replace(passage.file, version=passage.file.version + 1))
        with pytest.raises(FileAccessError):
            window._load_passage_preview(stale, "", lambda: False)
        managed = window.library.path_for(file)
        if mutation == "before":
            managed.write_bytes(managed.read_bytes() + b"changed")
        else:
            original_open = library_module._open_current

            @contextmanager
            def change_during_read(path, info):
                with original_open(path, info) as stream:
                    yield stream
                    with path.open("ab") as writer:
                        writer.write(b"changed")

            monkeypatch.setattr(library_module, "_open_current", change_during_read)
        with pytest.raises(FileAccessError):
            window._load_passage_preview(passage, "", lambda: False)
    finally:
        close_window(window)


@pytest.mark.parametrize("scanned", [False, True], ids=["text", "ocr"])
def test_pdf_result_opens_physical_page_and_reader_controls(
    app: QApplication, tmp_path: Path, scanned_page: Image.Image, scanned: bool
):
    from samples.materialize import write_pdf

    source = tmp_path / "课程笔记.pdf"
    if scanned:
        native = tmp_path / "contents.pdf"
        write_pdf(native, ["Contents"])
        raster = BytesIO()
        scanned_page.save(raster, format="PDF")
        with PdfWriter() as writer:
            writer.append(native)
            writer.append(BytesIO(raster.getvalue()))
            writer.write(source)
    else:
        write_pdf(source, ["Contents", "Scheduling"])

    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    try:
        window.library.import_files([source])
        window.show()
        window.navigation.setCurrentRow(1)
        page = window.search_page
        page.query.setText("SATURN TRANSIT" if scanned else "Scheduling")
        page.mode.setCurrentIndex(1)
        page.find_button.click()
        wait_for_task(window)
        reader = window.pdf

        def wait_for_page():
            for _ in range(400):
                QTest.qWait(25)
                if not reader.rendering:
                    break
            assert not reader.image.isNull()

        wait_for_page()
        renderer = reader.process
        assert reader.isVisible()
        assert reader.page.count() == 2
        assert page.results.currentItem().data(PAGE_COUNT_ROLE) == 2
        assert reader.page.currentIndex() == 1
        assert not reader.next.isEnabled()
        reader.previous.click()
        assert reader.page.currentIndex() == 0
        wait_for_page()
        assert renderer is not None and reader.process is renderer
        reader.page.setCurrentIndex(1)
        reader.page.setCurrentIndex(0)
        reader.page.setCurrentIndex(1)
        wait_for_page()
        assert reader.page.currentIndex() == 1 and reader.process is renderer
        reader.zoom(1.25)
        assert reader.scale == 1.25
        reader.fullscreen()
        assert reader.dialog.isFullScreen()
        reader.dialog.reject()
        assert reader.dialog is None and reader.view.parentWidget() == reader
        window.navigation.setCurrentRow(0)
        assert reader.page.count() == 0
        assert reader.process is None
        window.navigation.setCurrentRow(1)
        wait_for_task(window)
        wait_for_page()
        assert reader.process is not None
        window.close()
        for _ in range(200):
            if not window.isVisible():
                break
            QTest.qWait(20)
        assert not window.isVisible()
        assert reader.process is None
    finally:
        close_window(window)


def test_desktop_saves_tags_and_displays_each_duplicate_path(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note, copy = tmp_path / "实验笔记.txt", tmp_path / "备份.txt"
    note.write_text("记录语法分析实验步骤。", encoding="utf-8")
    copy.write_bytes(note.read_bytes())
    monkeypatch.setattr(
        QFileDialog, "getOpenFileNames", staticmethod(lambda *a, **k: ([str(note), str(copy)], ""))
    )
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    window.show()
    app.processEvents()

    def edit_tags() -> None:
        dialog = window.findChild(TagDialog)
        if dialog is None:
            return
        try:
            dialog.editor.setText("编译原理")
            for action in dialog.findChildren(QPushButton, "SuggestedTag"):
                if action.accessibleName() == "添加建议标签 实验":
                    QTest.mouseClick(action, Qt.MouseButton.LeftButton)
            QTest.mouseClick(
                dialog.buttons.button(QDialogButtonBox.StandardButton.Save),
                Qt.MouseButton.LeftButton,
            )
        finally:
            if dialog.isVisible():
                dialog.reject()

    try:
        QTest.mouseClick(window.library_page.import_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        files = window.library_page.files
        note_item = next(
            files.item(row) for row in range(files.count()) if note.name in files.item(row).text()
        )
        QTest.mouseClick(
            files.viewport(),
            Qt.MouseButton.LeftButton,
            pos=files.visualItemRect(note_item).center(),
        )
        assert window.tags_button.isVisible()
        QTimer.singleShot(0, edit_tags)
        QTest.mouseClick(window.tags_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        file = window.library_page.selected_file()
        assert file is not None and store.file_tags(file.id) == ("编译原理", "实验")
        assert "编译原理、实验" in window.detail_hint.text()

        click_navigation(window, 2)
        page = window.organize_page
        page.tabs.setCurrentIndex(1)
        QTest.mouseClick(page.scan_duplicates, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert not window.cancel_duplicate_scan.isVisible()
        assert page.duplicates.count() == 2
        shown_ids = set()
        for row in range(2):
            page.duplicates.setCurrentRow(row)
            duplicate = page.selected_duplicate()
            shown_ids.add(duplicate.id)
            assert page.locate_duplicate.isEnabled()
            assert str(window.library.path_for(duplicate)) in page.detail_text.toPlainText()
            assert duplicate.sha256 in page.detail_text.toPlainText()
        assert shown_ids == {record.id for record in store.files()}

        page.tabs.setCurrentIndex(0)
        page.files.setCurrentRow(0)
        QTest.keyClick(page.files, Qt.Key.Key_Space)
        assert page.preview_folder.isEnabled()
        monkeypatch.setattr(
            QInputDialog, "getText", staticmethod(lambda *args: (r"课程资料\实验", True))
        )
        QTest.mouseClick(page.preview_folder, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert page.tabs.currentIndex() == 2
        planned = page.plan.items[0]
        assert Path(planned.destination).parent == Path("课程资料") / "实验"
        assert (paths.workspace / planned.origin).is_file()
        assert not (paths.workspace / planned.destination).exists()
    finally:
        close_window(window)


def test_search_preview_stays_responsive_and_highlights_matched_excerpt(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    first = tmp_path / "notes-alpha.txt"
    first.write_text(
        "前置铺垫内容。" * 35 + "这里讨论进程调度与时间片轮转算法。\n", encoding="utf-8"
    )
    second = tmp_path / "notes-beta.txt"
    second.write_text("第二份文档讲解进程调度中的优先级反转问题。", encoding="utf-8")

    started, release = Event(), Event()
    original_snapshot = window.library.preview_snapshot
    slow_chunk: list[int] = []

    def slow_preview(chunk_id: int, version: int):
        if slow_chunk and chunk_id == slow_chunk[0]:
            started.set()
            assert release.wait(10)
        return original_snapshot(chunk_id, version)

    try:
        assert window.library.import_files([first, second]).count == 2
        window.show()
        click_navigation(window, 1)
        page = window.search_page
        page.query.setText("进程调度 时间片")
        page.mode.setCurrentIndex(1)
        QTest.mouseClick(page.find_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)

        assert page.results.count() == 1
        card_text = page.results.item(0).text()
        assert "进程调度" in card_text and "时间片" in card_text
        assert page.result_delegate.term is not None
        assert page.result_delegate.term.search("时间片") is not None
        assert window.preview.isVisible()
        assert len(window.preview.extraSelections()) >= 2

        page.query.setText("进程调度")
        QTest.mouseClick(page.find_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert page.results.count() == 2

        item0 = page.results.item(0)
        item1 = page.results.item(1)
        slow_chunk.append(item0.data(Qt.ItemDataRole.UserRole).passage.chunk_id)
        monkeypatch.setattr(window.library, "preview_snapshot", slow_preview)

        page.results.setCurrentRow(1)
        wait_for_task(window)
        page.results.setCurrentRow(0)
        for _ in range(100):
            QTest.qWait(10)
            if started.is_set():
                break
        assert started.is_set()
        assert page.isEnabled()

        page.results.setCurrentRow(1)
        release.set()
        wait_for_task(window)
        expected_name = item1.data(Qt.ItemDataRole.UserRole).passage.file.name
        assert expected_name in window.detail_hint.text()
    finally:
        release.set()
        close_window(window)


def test_desktop_image_preview_in_library_and_search(
    app: QApplication, tmp_path: Path, scanned_page: Image.Image
) -> None:
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    photo = tmp_path / "sunset-photo.png"
    Image.new("RGB", (320, 200), color=(42, 120, 88)).save(photo, format="PNG")
    screenshot = tmp_path / "saturn-shot.png"
    scanned_page.save(screenshot, format="PNG")
    try:
        assert window.library.import_files([photo, screenshot]).count == 2
        window.show()
        window._reload_library()
        wait_for_task(window)
        click_navigation(window, 0)
        wait_for_task(window)

        files = window.library_page.files
        photo_item = next(
            files.item(row) for row in range(files.count()) if photo.name in files.item(row).text()
        )
        files.setCurrentItem(photo_item)
        wait_for_task(window)
        assert window.image_preview.isVisible()
        assert not window.image_preview.image.isNull()
        assert window.tags_button.isVisible()

        QTest.mouseClick(window.library_page.preview_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert window.image_preview.isVisible()
        assert window.image_preview.toolbar.isVisible()
        window.image_preview.zoom(1.25)
        assert window.image_preview.scale == 1.25
        window.image_preview.fullscreen()
        assert (
            window.image_preview.dialog is not None and window.image_preview.dialog.isFullScreen()
        )
        window.image_preview.dialog.reject()
        assert window.image_preview.dialog is None

        click_navigation(window, 1)
        page = window.search_page
        page.query.setText("sunset-photo")
        page.mode.setCurrentIndex(3)
        QTest.mouseClick(page.find_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert page.results.count() == 1
        assert window.image_preview.isVisible()
        assert not window.image_preview.image.isNull()

        page.query.setText("SATURN TRANSIT")
        page.mode.setCurrentIndex(1)
        QTest.mouseClick(page.find_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert page.results.count() == 1
        assert window.image_preview.isVisible()
        assert window.preview.isVisible()
        assert "SATURN" in window.preview.toPlainText().upper()
    finally:
        close_window(window)


def test_organize_refresh_does_not_block_search_input(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    started, release = Event(), Event()
    original_snapshot = window.library.organizer.snapshot

    def slow_snapshot(plan_id, cancelled):
        started.set()
        assert release.wait(10)
        return original_snapshot(plan_id, cancelled)

    monkeypatch.setattr(window.library.organizer, "snapshot", slow_snapshot)
    try:
        window.show()
        click_navigation(window, 2)
        for _ in range(100):
            QTest.qWait(10)
            if started.is_set():
                break
        assert started.is_set()
        assert window.search_page.isEnabled()

        click_navigation(window, 1)
        assert window.search_page.isEnabled()
        assert window.search_page.query.isEnabled()
        window.search_page.query.setText("编译原理")
        assert window.search_page.query.text() == "编译原理"
        assert (
            window.organization_task is None or window.organization_task.isInterruptionRequested()
        )

        release.set()
        wait_for_task(window)
    finally:
        release.set()
        close_window(window)


def test_qa_clickable_citations_scope_banner_and_back_to_search(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = tmp_path / "alpha.txt"
    second = tmp_path / "beta.txt"
    first.write_text("SharedKernel: alpha scheduling details.", encoding="utf-8")
    second.write_text("SharedKernel: beta memory details.", encoding="utf-8")
    monkeypatch.setenv("SEEKFOLIO_LLM_URL", "https://provider.invalid/v1/chat/completions")
    monkeypatch.setenv("SEEKFOLIO_LLM_MODEL", "mock")
    monkeypatch.setenv("SEEKFOLIO_LLM_API_KEY", "example-key")

    def mock_answer(settings, question, evidence):
        return {
            "answer": "**结论**：综合两份资料 [1, 2]",
            "citations": [
                {"chunk_id": item.passage.chunk_id, "version": item.passage.file.version}
                for item in evidence[:2]
            ],
        }

    monkeypatch.setattr("seekfolio.qa._request_answer", mock_answer)
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    try:
        assert window.library.import_files([first, second]).count == 2
        window.show()
        click_navigation(window, 3)
        window.settings_page.remote.click()
        click_navigation(window, 1)
        page = window.search_page
        page.query.setText("SharedKernel")
        page.mode.setCurrentIndex(1)
        QTest.mouseClick(page.find_button, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert page.results.count() == 2

        page.ask_action.trigger()
        wait_for_task(window)
        assert page.answer.isVisible()
        assert "结论" in page.answer.toPlainText()
        assert page.back_to_search.isVisible()

        page._open_answer_citation(QUrl("cite:1"))
        wait_for_task(window)
        assert page.results.currentRow() == 1
        second_file = page.results.item(1).data(Qt.ItemDataRole.UserRole).passage.file
        assert second_file.name in window.detail_hint.text()

        page.set_file_scope((second_file.id,), second_file.name)
        assert page.scope_banner.isVisible()
        assert second_file.name in page.scope_label.text()
        QTest.mouseClick(page.clear_scope_button, Qt.MouseButton.LeftButton)
        assert page.file_ids is None and page.scope_banner.isHidden()

        QTest.mouseClick(page.back_to_search, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert page.results.count() == 2
        assert page.answer.isHidden()
        assert page.back_to_search.isHidden()

        page.ask_action.trigger()
        wait_for_task(window)
        page.file_type.setCurrentText("图片")
        QTest.mouseClick(page.back_to_search, Qt.MouseButton.LeftButton)
        wait_for_task(window)
        assert page.results.count() == 0
        assert page.note.text() == "未找到匹配文件。"
        assert page.answer.isHidden()
    finally:
        close_window(window)


def test_pdf_reader_reuses_worker_across_documents_and_supports_zoom_and_keys(
    app: QApplication, tmp_path: Path
) -> None:
    from samples.materialize import write_pdf

    first = tmp_path / "sched-one.pdf"
    second = tmp_path / "sched-two.pdf"
    write_pdf(first, ["Scheduling First Page", "Scheduling Second Page"])
    write_pdf(second, ["Scheduling Alpha", "Scheduling Beta", "Scheduling Gamma"])
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    window = MainWindow(paths, store, store.initialize())
    try:
        assert window.library.import_files([first, second]).count == 2
        window.show()
        click_navigation(window, 1)
        page = window.search_page
        page.query.setText("Scheduling Second")
        page.mode.setCurrentIndex(1)
        page.find_button.click()
        wait_for_task(window)
        page.query.setText("Scheduling")
        page.find_button.click()
        wait_for_task(window)
        assert page.results.count() == 2

        reader = window.pdf

        def wait_for_page() -> None:
            for _ in range(400):
                QTest.qWait(25)
                if not reader.rendering and not reader.image.isNull():
                    break
            assert not reader.image.isNull()

        wait_for_page()
        worker = reader.process
        assert worker is not None
        first_count = reader.page.count()

        page.results.setCurrentRow(1)
        wait_for_task(window)
        wait_for_page()
        assert reader.process is worker
        assert reader.page.count() != first_count

        QTest.keyClick(reader.view, Qt.Key.Key_PageDown)
        wait_for_page()
        assert reader.page.currentIndex() == 1
        reader.zoom(1.5)
        assert reader.scale == 1.5
        reader.reset_zoom()
        assert reader.scale == 1.0

        click_navigation(window, 0)
        assert reader.process is None
    finally:
        close_window(window)


def test_new_request_wins_and_recent_search_paginates(app, tmp_path, monkeypatch):
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    w = MainWindow(paths, store, store.initialize())
    started, release = Event(), Event()
    original = w.search.find

    def slow(query, *args, **kwargs):
        if query == "obsolete":
            started.set()
            release.wait(6)
            kwargs["cancelled"] = lambda: False
        return original(query, *args, **kwargs)

    monkeypatch.setattr(w.search, "find", slow)
    try:
        docs = []
        for i in range(33):
            doc = tmp_path / f"batchquery{i:02}.txt"
            doc.write_text(f"study chapter {i}", encoding="utf8")
            docs.append(doc)
        w.library.import_files(docs)
        w.show()
        w.navigation.setCurrentRow(1)
        page = w.search_page
        page.query.setText("obsolete")
        page.find_button.click()
        assert started.wait(3)
        assert page.find_button.isEnabled()
        w.tools.field.setText("batchquery00")
        w.tools.submit()
        for _ in range(160):
            QTest.qWait(20)
            if page.last_search is not None:
                break
        assert page.last_search and page.last_search.query == "batchquery00"
        release.set()
        wait_for_task(w)
        assert page.last_search.query == "batchquery00"
        page.mode.setCurrentIndex(page.mode.findData("filename"))
        page.query.setText("batchquery")
        page.find_button.click()
        wait_for_task(w)
        assert page.results.count() == 30 and page.more.isVisible()
        page.results.setCurrentRow(24)
        item = w._result_file()
        page.more.click()
        wait_for_task(w)
        assert page.results.count() == 33 and not page.more.isVisible()
        assert w._result_file().id == item.id
        page.extra = {"tag": "absent"}
        entry = w.tools.data["recent"][0]
        w.tools.restore(entry)
        wait_for_task(w)
        assert page.results.count() == 30 and not page.extra
        w.tools.clear()
        assert not w.tools.data.get("recent")
        page.set_file_scope((item.id,), refresh=False)
        page.query.setText("study")
        w._search(True)
        wait_for_task(w)
        assert w._conversation[1] == ("study",)
        page.query.setText("chapter")
        w._search(True, follow=True)
        wait_for_task(w)
        assert w._conversation[1] == ("study", "chapter")
        w.settings_page.local.toggle()
        assert w._conversation is None
        w.settings_page.local.toggle()
    finally:
        release.set()
        close_window(w)


def test_exclusion_dialog_saves_each_group_without_changing_custom_folders(
    app, tmp_path, monkeypatch
):
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    w = MainWindow(paths, store, store.initialize())
    root = tmp_path / "source"
    custom = root / "custom"
    custom.mkdir(parents=True)
    w.library.register_directory(root)
    w.library.set_excluded_directories([custom])

    def save(dialog):
        boxes = {box.objectName(): box for box in dialog.findChildren(QCheckBox)}
        assert set(boxes) == {"Exclude_ai", "Exclude_chat", "Exclude_apps"}
        assert all(box.isChecked() for box in boxes.values())
        boxes["Exclude_chat"].setChecked(False)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", save)
    try:
        w._edit_exclusions()
        wait_for_task(w)
        from seekfolio.library import Library

        reopened = Library(paths, store)
        assert reopened.exclusion_presets == {"ai", "apps"}
        assert reopened.excluded_directories == (custom,)
    finally:
        close_window(w)
