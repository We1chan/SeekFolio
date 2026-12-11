"""Paged native PDF reader for verified in-memory document snapshots."""

import json
import struct
import sys
from collections.abc import Sequence
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QEvent, QProcess, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeyEvent, QPainter, QPixmap, QWheelEvent
from PySide6.QtWidgets import (
    QDialog,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from seekfolio.documents import MAX_PAGES
from seekfolio.ui.pages import button, label
from seekfolio.ui.theme import ChevronComboBox, line_icon

MAX_FRAME_BYTES = 24 * 1024 * 1024
_BASE_RENDER_SIDE = 1_800
_MAX_RENDER_SIDE = 3_800
_MAX_WORKER_DOCS = 24
_WHEEL_FLIP_COOLDOWN = 0.22
_OPEN_HEADER = struct.Struct("!II")
_RENDER_HEADER = struct.Struct("!III")
_RESPONSE_HEADER = struct.Struct("!III")


class PdfPage(QLabel):
    def __init__(self):
        super().__init__()
        self.image = QPixmap()
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def message(self, text):
        self.image = QPixmap()
        self.setText(text)
        self.adjustSize()
        self.update()

    def paintEvent(self, event):
        if self.image.isNull():
            super().paintEvent(event)
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawPixmap(self.rect(), self.image)


class PdfReader(QWidget):
    render_failed = Signal()
    page_count_found = Signal(int)

    def __init__(self):
        super().__init__()
        self.data = b""
        self.term = ""
        self.terms: tuple[str, ...] = ()
        self.process: QProcess | None = None
        self._doc_count = 0
        self._seq = 0
        self._wanted_seq = 0
        self._wanted_page = 0
        self._wanted_side = _BASE_RENDER_SIDE
        self._rendered_side = _BASE_RENDER_SIDE
        self._rendering_seq = 0
        self._pending_render: tuple[int, int, int] | None = None
        self._output = bytearray()
        self._last_wheel_flip = 0.0
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.setInterval(15000)
        self._deadline.timeout.connect(self._render_error)
        self._resize_delay = QTimer(self)
        self._resize_delay.setSingleShot(True)
        self._resize_delay.setInterval(16)
        self._resize_delay.timeout.connect(self.fit)
        self._zoom_rerender = QTimer(self)
        self._zoom_rerender.setSingleShot(True)
        self._zoom_rerender.setInterval(180)
        self._zoom_rerender.timeout.connect(self._rerender_for_zoom)
        self.scale = 1.0
        self.image = QPixmap()
        self.view = QScrollArea()
        self.view.setObjectName("PaperView")
        self.view.setViewportMargins(18, 9, 18, 13)
        self.view.viewport().setObjectName("PaperSurface")
        self.view.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.view.setAccessibleName("PDF 原始页面")
        self.paper = PdfPage()
        self.paper.setObjectName("RenderedPaper")
        shadow = QGraphicsDropShadowEffect(self.paper)
        shadow.setBlurRadius(8)
        shadow.setOffset(0, 1)
        shadow.setColor(QColor(30, 35, 26, 45))
        self.paper.setGraphicsEffect(shadow)
        self.view.setWidget(self.paper)
        self.view.viewport().installEventFilter(self)
        self.view.installEventFilter(self)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumWidth(312)
        self.layout_box = QVBoxLayout(self)
        self.layout_box.setContentsMargins(0, 0, 0, 0)
        self.layout_box.setSpacing(0)
        self.toolbar = QWidget()
        self.toolbar.setObjectName("ReaderToolbar")
        self.toolbar.setMinimumHeight(44)
        row = QHBoxLayout(self.toolbar)
        row.setContentsMargins(16, 4, 14, 4)
        row.setSpacing(6)
        self.book = QLabel()
        self.book.setPixmap(line_icon("book").pixmap(QSize(20, 20), self.devicePixelRatioF()))
        self.heading = label("原文预览", "SectionTitle")
        row.addWidget(self.book)
        row.addWidget(self.heading)
        row.addStretch()
        self.previous = self.control(
            row,
            "previous",
            "上一页",
            lambda: self.step_page(-1),
        )
        self.page = ChevronComboBox()
        self.page.setFixedWidth(96)
        self.page.setObjectName("ReaderPage")
        self.page.setMinimumContentsLength(3)
        self.page.setAccessibleName("物理页码")
        row.addWidget(self.page)
        self.next = self.control(row, "next", "下一页", lambda: self.step_page(1))
        row.addStretch()
        self.control(row, "zoom_out", "缩小", lambda: self.zoom(0.8))
        self.fit_button = button("适应", "ImageFit")
        self.fit_button.setAccessibleName("适应页面")
        self.fit_button.setToolTip("适应页面 (0)")
        self.fit_button.clicked.connect(self.reset_zoom)
        row.addWidget(self.fit_button)
        self.control(row, "zoom_in", "放大", lambda: self.zoom(1.25))
        self.control(row, "fullscreen", "全屏阅读", self.fullscreen)
        self.layout_box.addWidget(self.toolbar)
        self.layout_box.addWidget(self.view, 1)
        self.page.currentIndexChanged.connect(self.jump)
        self.dialog = None

    def control(self, layout, symbol, name, callback):
        action = button("", "ReaderTool")
        action.setIcon(line_icon(symbol))
        action.setIconSize(QSize(20, 20))
        action.setAccessibleName(name)
        action.setToolTip(name)
        action.clicked.connect(callback)
        layout.addWidget(action)
        return action

    def clear_document(self):
        """Hide current PDF view while keeping the isolated renderer worker warm."""
        if self.dialog:
            self.dialog.close()
        self._deadline.stop()
        self._resize_delay.stop()
        self._zoom_rerender.stop()
        self._wanted_seq = 0
        self._wanted_page = 0
        self._pending_render = None
        self.data = b""
        self.image = QPixmap()
        self.paper.message("")
        self.page.blockSignals(True)
        self.page.clear()
        self.page.blockSignals(False)
        self.previous.setEnabled(False)
        self.next.setEnabled(False)
        if self.process is not None and self.process.state() != QProcess.ProcessState.NotRunning:
            self.process.write(b"C")
        self.hide()

    def reset(self):
        if self.dialog:
            self.dialog.close()
        self.stop_render()
        self.data = b""
        self.image = QPixmap()
        self.paper.message("")
        self.page.blockSignals(True)
        self.page.clear()
        self.page.blockSignals(False)
        self.previous.setEnabled(False)
        self.next.setEnabled(False)
        self.hide()

    @property
    def rendering(self):
        return (
            self._rendering_seq != 0
            and (self._rendering_seq == self._wanted_seq or self._pending_render is not None)
        ) or self._pending_render is not None

    def stop_render(self):
        self._deadline.stop()
        self._resize_delay.stop()
        self._zoom_rerender.stop()
        self._rendering_seq = 0
        self._wanted_seq = 0
        self._wanted_page = 0
        self._pending_render = None
        self._doc_count = 0
        self._output.clear()
        if self.process is not None:
            process = self.process
            self.process = None
            process.kill()

    def open_page(self, data: bytes, number: int, term: str | Sequence[str] = ""):
        if self.dialog:
            self.dialog.close()
        self._zoom_rerender.stop()
        self._resize_delay.stop()
        self.data = data
        if isinstance(term, str):
            cleaned = " ".join(term.splitlines()).strip()
            self.term = cleaned
            self.terms = (cleaned,) if cleaned else ()
        else:
            self.terms = tuple(
                " ".join(item.splitlines()).strip() for item in term if item and item.strip()
            )
            self.term = " ".join(self.terms)
        self.scale = 1.0
        self._rendered_side = _BASE_RENDER_SIDE
        self.image = QPixmap()
        self.page.blockSignals(True)
        self.page.clear()
        self.page.blockSignals(False)
        self.previous.setEnabled(False)
        self.next.setEnabled(False)
        self.show()

        if (
            self.process is None
            or self.process.state() == QProcess.ProcessState.NotRunning
            or self._doc_count >= _MAX_WORKER_DOCS
        ):
            self.stop_render()
            self._start_renderer()
        if self.process is not None:
            self._send_open_document()
            self.render(number)
        return True

    def step_page(self, delta: int) -> None:
        target = self.page.currentIndex() + delta
        if 0 <= target < self.page.count():
            self.page.setCurrentIndex(target)

    def jump(self, index):
        if index >= 0 and self.data:
            self.render(index + 1)

    def _target_render_side(self) -> int:
        return min(_MAX_RENDER_SIDE, max(_BASE_RENDER_SIDE, round(_BASE_RENDER_SIDE * self.scale)))

    def render(self, number: int, *, preserve_image: bool = False):
        if not self.data:
            return
        self._zoom_rerender.stop()
        self._seq += 1
        self._wanted_seq = self._seq
        self._wanted_page = number
        self._wanted_side = self._target_render_side()
        if not preserve_image:
            self.image = QPixmap()
            self.paper.message("正在读取原页…")
            self.view.verticalScrollBar().setValue(0)
        self.previous.setEnabled(number > 1 and self.page.count() > 0)
        self.next.setEnabled(number < self.page.count())
        if self.process is None or self.process.state() == QProcess.ProcessState.NotRunning:
            self.stop_render()
            self._start_renderer()
            if self.process is not None:
                self._send_open_document()
        if self.process is None:
            return
        if self._rendering_seq != 0:
            self._pending_render = (self._wanted_seq, self._wanted_page, self._wanted_side)
            return
        self._send_render(self._wanted_seq, self._wanted_page, self._wanted_side)

    def _start_renderer(self):
        process = QProcess(self)
        self.process = process
        self._doc_count = 0
        process.readyReadStandardOutput.connect(lambda: self._read_frame(process))

        def finished():
            if process is self.process:
                self._render_error()

        process.finished.connect(finished)
        process.finished.connect(process.deleteLater)

        def start_failed(error):
            if error == QProcess.ProcessError.FailedToStart:
                finished()
                process.deleteLater()

        process.errorOccurred.connect(start_failed)
        executable = Path(sys.executable)
        if executable.stem.lower() == "pythonw":
            executable = executable.with_name("python.exe")
        process.start(str(executable), ["-m", "seekfolio.pdf_render"])

    def _send_open_document(self) -> None:
        assert self.process is not None
        terms_payload = json.dumps(list(self.terms), ensure_ascii=False).encode("utf-8")
        self.process.write(b"O" + _OPEN_HEADER.pack(len(terms_payload), len(self.data)))
        self.process.write(terms_payload)
        self.process.write(self.data)
        self._doc_count += 1

    def _send_render(self, seq: int, number: int, max_side: int) -> None:
        assert self.process is not None
        self._rendering_seq = seq
        self._pending_render = None
        self._deadline.start()
        self.process.write(b"R" + _RENDER_HEADER.pack(seq, number, max_side))

    def _read_frame(self, process):
        if process is not self.process:
            return
        self._output.extend(bytes(process.readAllStandardOutput()))
        while len(self._output) >= _RESPONSE_HEADER.size:
            seq, count, size = _RESPONSE_HEADER.unpack(self._output[: _RESPONSE_HEADER.size])
            if not 1 <= count <= MAX_PAGES or not 0 < size <= MAX_FRAME_BYTES:
                self._render_error()
                return
            frame_end = _RESPONSE_HEADER.size + size
            if len(self._output) < frame_end:
                return
            frame = bytes(self._output[_RESPONSE_HEADER.size : frame_end])
            del self._output[:frame_end]

            self._deadline.stop()
            self._rendering_seq = 0
            if seq == self._wanted_seq and self.data:
                loaded = self.image.loadFromData(frame, "PNG")
                if not loaded:
                    self._render_error()
                    return
                self._rendered_side = self._wanted_side
                number = self._wanted_page
                self.page.blockSignals(True)
                if self.page.count() != count:
                    self.page.clear()
                    self.page.addItems([f"第 {i + 1} 页" for i in range(count)])
                    self.page_count_found.emit(count)
                self.page.setCurrentIndex(number - 1)
                self.page.blockSignals(False)
                self.previous.setEnabled(number > 1)
                self.next.setEnabled(number < count)
                self.fit()
            if self._pending_render is not None and self.process is not None:
                next_seq, next_page, next_side = self._pending_render
                self._send_render(next_seq, next_page, next_side)

    def _render_error(self):
        self.stop_render()
        self.paper.message("无法渲染此页，请重新选择文件或页码。")
        self.render_failed.emit()

    def fit(self):
        if self.image.isNull():
            return
        area = self.view.maximumViewportSize()
        size = self.image.size().scaled(area, Qt.AspectRatioMode.KeepAspectRatio) * self.scale
        self.paper.image = self.image
        self.paper.resize(size)
        self.paper.update()

    def _rerender_for_zoom(self) -> None:
        if not self.data or not self._wanted_page:
            return
        target = self._target_render_side()
        if target > self._rendered_side * 1.15 or (
            target < self._rendered_side * 0.75 and self._rendered_side > _BASE_RENDER_SIDE
        ):
            self.render(self._wanted_page, preserve_image=True)

    def eventFilter(self, obj, event):
        if obj is self.view.viewport():
            if event.type() == QEvent.Type.Resize:
                show_heading = event.size().width() >= 430
                self.heading.setVisible(show_heading)
                self.book.setVisible(show_heading)
                self._resize_delay.start()
            elif event.type() == QEvent.Type.Wheel and isinstance(event, QWheelEvent):
                delta = event.angleDelta().y()
                if event.modifiers() & Qt.KeyboardModifier.ControlModifier and delta:
                    self.zoom(1.15 if delta > 0 else 1 / 1.15)
                    return True
                bar = self.view.verticalScrollBar()
                now = monotonic()
                if delta < 0 and bar.value() >= bar.maximum() and self.next.isEnabled():
                    if now - self._last_wheel_flip >= _WHEEL_FLIP_COOLDOWN:
                        self._last_wheel_flip = now
                        self.step_page(1)
                    return True
                if delta > 0 and bar.value() <= bar.minimum() and self.previous.isEnabled():
                    if now - self._last_wheel_flip >= _WHEEL_FLIP_COOLDOWN:
                        self._last_wheel_flip = now
                        self.step_page(-1)
                    return True
        if event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            key = event.key()
            if key in (Qt.Key.Key_PageDown, Qt.Key.Key_Right):
                self.step_page(1)
                return True
            if key in (Qt.Key.Key_PageUp, Qt.Key.Key_Left):
                self.step_page(-1)
                return True
            if key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
                self.zoom(1.25)
                return True
            if key == Qt.Key.Key_Minus:
                self.zoom(0.8)
                return True
            if key == Qt.Key.Key_0:
                self.reset_zoom()
                return True
        return super().eventFilter(obj, event)

    def reset_zoom(self):
        self.scale = 1.0
        self.fit()
        self._zoom_rerender.start()

    def zoom(self, factor):
        self.scale = max(0.3, min(4.0, self.scale * factor))
        self.fit()
        self._zoom_rerender.start()

    def fullscreen(self):
        if self.dialog:
            self.dialog.close()
            return
        dialog = QDialog(self.window())
        dialog.setWindowTitle("SeekFolio · 原文预览")
        box = QVBoxLayout(dialog)
        box.addWidget(self.toolbar)
        box.addWidget(self.view, 1)
        self.dialog = dialog

        def restore():
            self.layout_box.addWidget(self.toolbar)
            self.layout_box.addWidget(self.view, 1)
            self.dialog = None
            dialog.deleteLater()
            self.fit()

        dialog.finished.connect(restore)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.showFullScreen()
