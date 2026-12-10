"""Native image viewer for verified in-memory image snapshots."""

from PySide6.QtCore import QEvent, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from seekfolio.ui.pages import button, label
from seekfolio.ui.theme import line_icon


class _ImageCanvas(QLabel):
    def __init__(self) -> None:
        super().__init__()
        self.pixmap_image = QPixmap()
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def set_canvas(self, pixmap: QPixmap) -> None:
        self.pixmap_image = pixmap
        self.setText("")
        self.update()

    def clear_canvas(self, message: str = "") -> None:
        self.pixmap_image = QPixmap()
        self.setText(message)
        self.adjustSize()
        self.update()

    def paintEvent(self, event) -> None:
        if self.pixmap_image.isNull():
            super().paintEvent(event)
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawPixmap(self.rect(), self.pixmap_image)


class ImagePreview(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("ImagePreview")
        self.image = QPixmap()
        self.scale = 1.0
        self._compact = False
        self.dialog: QDialog | None = None
        self._resize_delay = QTimer(self)
        self._resize_delay.setSingleShot(True)
        self._resize_delay.setInterval(16)
        self._resize_delay.timeout.connect(self.fit)

        self.layout_box = QVBoxLayout(self)
        self.layout_box.setContentsMargins(0, 0, 0, 0)
        self.layout_box.setSpacing(0)

        self.toolbar = QWidget()
        self.toolbar.setObjectName("ReaderToolbar")
        self.toolbar.setMinimumHeight(44)
        row = QHBoxLayout(self.toolbar)
        row.setContentsMargins(16, 4, 14, 4)
        row.setSpacing(6)
        self.heading = label("图片预览", "SectionTitle")
        self.dimensions = label("", "Hint")
        row.addWidget(self.heading)
        row.addSpacing(8)
        row.addWidget(self.dimensions)
        row.addStretch()
        self.zoom_out = self._control(row, "zoom_out", "缩小图片", lambda: self.zoom(0.8))
        self.fit_button = button("适应", "ImageFit")
        self.fit_button.setAccessibleName("适应窗口")
        self.fit_button.setToolTip("适应窗口")
        self.fit_button.clicked.connect(self.reset_zoom)
        row.addWidget(self.fit_button)
        self.zoom_in = self._control(row, "zoom_in", "放大图片", lambda: self.zoom(1.25))
        self.full = self._control(row, "fullscreen", "全屏查看图片", self.fullscreen)
        self.layout_box.addWidget(self.toolbar)

        self.caption = label("", "Hint", wrap=True)
        self.caption.setContentsMargins(16, 8, 16, 4)
        self.caption.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.caption.hide()
        self.layout_box.addWidget(self.caption)

        self.view = QScrollArea()
        self.view.setObjectName("PaperView")
        self.view.setViewportMargins(14, 10, 14, 12)
        self.view.viewport().setObjectName("PaperSurface")
        self.view.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.view.setAccessibleName("图片预览")
        self.canvas = _ImageCanvas()
        self.canvas.setObjectName("RenderedPaper")
        shadow = QGraphicsDropShadowEffect(self.canvas)
        shadow.setBlurRadius(8)
        shadow.setOffset(0, 1)
        shadow.setColor(QColor(30, 35, 26, 40))
        self.canvas.setGraphicsEffect(shadow)
        self.view.setWidget(self.canvas)
        self.view.viewport().installEventFilter(self)
        self.layout_box.addWidget(self.view, 1)
        self.hide()

    def _control(self, layout: QHBoxLayout, symbol: str, name: str, callback) -> QWidget:
        action = button("", "ReaderTool")
        action.setIcon(line_icon(symbol))
        action.setIconSize(QSize(20, 20))
        action.setAccessibleName(name)
        action.setToolTip(name)
        action.clicked.connect(callback)
        layout.addWidget(action)
        return action

    def show_image(
        self,
        image: QImage,
        *,
        original_size: tuple[int, int] | None = None,
        compact: bool = False,
        caption: str = "",
    ) -> None:
        if self.dialog is not None:
            self.dialog.close()
        self._compact = compact
        self.scale = 1.0
        self.image = QPixmap.fromImage(image)
        self.toolbar.setVisible(not compact)
        self.caption.setText(caption)
        self.caption.setVisible(not compact and bool(caption))
        self.view.setViewportMargins(6, 6, 6, 6) if compact else self.view.setViewportMargins(
            14, 10, 14, 12
        )
        width, height = original_size or (image.width(), image.height())
        self.dimensions.setText(f"{width} × {height}")
        self.setMinimumHeight(170 if compact else 200)
        self.show()
        self.fit()

    def reset(self) -> None:
        if self.dialog is not None:
            self.dialog.close()
        self._resize_delay.stop()
        self.image = QPixmap()
        self.scale = 1.0
        self.dimensions.setText("")
        self.caption.setText("")
        self.caption.hide()
        self.canvas.clear_canvas("")
        self.hide()

    def reset_zoom(self) -> None:
        self.scale = 1.0
        self.fit()

    def zoom(self, factor: float) -> None:
        self.scale = max(0.25, min(5.0, self.scale * factor))
        self.fit()

    def fit(self) -> None:
        if self.image.isNull():
            return
        area = self.view.maximumViewportSize()
        if area.width() <= 0 or area.height() <= 0:
            area = QSize(360, 260)
        fitted = self.image.size().scaled(area, Qt.AspectRatioMode.KeepAspectRatio)
        # Avoid upscaling small icons/screenshots beyond 100% at default zoom.
        if (
            self.scale == 1.0
            and fitted.width() > self.image.width()
            and fitted.height() > self.image.height()
        ):
            target = self.image.size()
        else:
            target = fitted * self.scale
        self.canvas.set_canvas(self.image)
        self.canvas.resize(max(1, target.width()), max(1, target.height()))

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Type.Resize:
            self.heading.setVisible(not self._compact and event.size().width() >= 360)
            self._resize_delay.start()
        return super().eventFilter(obj, event)

    def fullscreen(self) -> None:
        if self.dialog is not None:
            self.dialog.close()
            return
        dialog = QDialog(self.window())
        dialog.setWindowTitle("SeekFolio · 图片预览")
        box = QVBoxLayout(dialog)
        box.addWidget(self.toolbar)
        box.addWidget(self.view, 1)
        self.dialog = dialog

        def restore() -> None:
            self.layout_box.addWidget(self.toolbar)
            self.layout_box.addWidget(self.view, 1)
            self.dialog = None
            dialog.deleteLater()
            self.fit()

        dialog.finished.connect(restore)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.showFullScreen()
