"""Desktop navigation and background operations."""

import logging
import os
import sqlite3
import subprocess
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any

from PySide6.QtCore import QEvent, QSize, Qt, QThread, QTimer, QUrl
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QDesktopServices,
    QImage,
    QShowEvent,
    QTextCharFormat,
    QTextCursor,
    QTextOption,
)
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QSplitter,
    QStackedWidget,
    QSystemTrayIcon,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from seekfolio.config import AppPaths
from seekfolio.continuous import ContinuousIndex
from seekfolio.documents import EXTENSIONS, IMAGE_EXTENSIONS, MAX_FILE_BYTES, OCR_LOCATION_SUFFIX
from seekfolio.image_labels import image_model_installed
from seekfolio.library import (
    DuplicateReport,
    FileAccessError,
    ImportReport,
    Library,
    suggested_tags,
)
from seekfolio.organize import OrganizationSnapshot
from seekfolio.qa import Questions, RemoteSettings
from seekfolio.search import MAX_QUERY_CHARS, Search
from seekfolio.storage import FileRecord, LocalStore, Passage, Source, StorageStatus
from seekfolio.text_index import highlight_terms
from seekfolio.ui.image_viewer import ImagePreview
from seekfolio.ui.organization import TagDialog
from seekfolio.ui.organize_page import OrganizePage
from seekfolio.ui.pages import (
    PAGE_COUNT_ROLE,
    PAGE_SIZE,
    ROLE,
    STATUS,
    LibraryPage,
    SearchPage,
    SettingsPage,
    button,
    file_origin,
    label,
)
from seekfolio.ui.pdf_reader import PdfReader
from seekfolio.ui.theme import WINDOW_STYLE, NavigationDelegate, application_icon, line_icon
from seekfolio.ui.tray import TrayMenu, tray_icon
from seekfolio.windows import (
    CAPTION_BUTTON_WIDTH,
    CAPTION_HEIGHT,
    IntegratedCaption,
    common_locations,
    legacy_startup_registered,
    set_startup,
    starts_with_windows,
)

LAST_PAGE = "last_page"


@dataclass(frozen=True, slots=True)
class Page:
    key: str
    title: str
    description: str
    detail_title: str
    detail_hint: str


PAGES = (
    Page(
        "library",
        "文件库",
        "查看导入文件和关联来源",
        "文件详情",
        "选择文件以查看来源和索引状态。",
    ),
    Page(
        "search",
        "智能检索",
        "按内容找文件并定位原文",
        "原文与引用",
        "选择检索结果或问答引用以定位原文。",
    ),
    Page(
        "organize",
        "智能整理",
        "添加标签、核对重复文件，或预览受管副本的移动计划",
        "计划详情",
        "选择一项查看完整路径、标签或执行结果。",
    ),
    Page(
        "settings",
        "设置与任务",
        "查看应用的数据目录和本地运行状态",
        "任务详情",
        "选择任务以查看扫描或索引状态。",
    ),
)


@dataclass(frozen=True, slots=True)
class _PreviewPayload:
    file: FileRecord
    passage: Passage | None = None
    pdf_data: bytes | None = None
    image: QImage | None = None
    quote: str = ""
    compact_image: bool = False


def _decode_qimage(data: bytes) -> QImage:
    from seekfolio.ocr import OcrError, decode_image

    try:
        rgb = decode_image(data)
    except OcrError as error:
        raise FileAccessError(str(error)) from error
    width, height = rgb.size
    raw = rgb.tobytes("raw", "RGB")
    return QImage(raw, width, height, width * 3, QImage.Format.Format_RGB888).copy()


class Task(QThread):
    def __init__(
        self,
        parent: QWidget,
        operation: Callable[[Callable[[], bool]], Any],
        completed: Callable[[Any], None],
        cancel_event: Event | None = None,
    ) -> None:
        super().__init__(parent)
        self.operation = operation
        self.completed = completed
        self.cancel_event = cancel_event if cancel_event is not None else Event()
        self.result = None
        self.error = ""

    def interrupt(self) -> None:
        self.cancel_event.set()
        self.requestInterruption()

    def run(self) -> None:
        try:
            self.result = self.operation(
                lambda: self.cancel_event.is_set() or self.isInterruptionRequested()
            )
        except FileAccessError as error:
            self.error = str(error)
        except Exception:
            logging.getLogger(__name__).exception("SeekFolio background task failed")
            self.error = "任务未完成。请检查资料库路径和本地存储，再重试。"


class MainWindow(QMainWindow):
    def __init__(
        self,
        paths: AppPaths,
        store: LocalStore,
        storage_status: StorageStatus,
        *,
        monitor: bool = False,
        startup_allowed: bool = False,
    ) -> None:
        super().__init__()
        self.paths = paths
        self.store = store
        self.library = Library(paths, store)
        self.search = Search(self.library)
        self.questions = Questions(self.search)
        self.remote = RemoteSettings.from_environment()
        self.monitor = ContinuousIndex(self.library, self.search.semantic) if monitor else None
        self.tray: QSystemTrayIcon | None = None
        self.task: Task | None = None
        self._task_cancellable = False
        self._task_cancelled = False
        self._task_cancel_notice = ""
        self._displayed_search_context = None
        self._pending_scope_query: str | None = None
        self._busy_states = []
        self.catalog_task: Task | None = None
        self.preview_task: Task | None = None
        self.organization_task: Task | None = None
        self._preview_request = 0
        self._preview_active_request = 0
        self._preview_pending: (
            tuple[int, Callable[[Callable[[], bool]], Any], Callable[[Any], None]] | None
        ) = None
        self._organization_request = 0
        self._organization_active_request = 0
        self._organization_pending_task: (
            tuple[int, str, Callable[[Callable[[], bool]], Any], Callable[[Any], None]] | None
        ) = None
        self._catalog_revision = -1
        self._catalog_request = 0
        self._catalog_pending = False
        self._pending_page: str | None = None
        self._organization_pending = False
        self._filter_delay = QTimer(self)
        self._filter_delay.setSingleShot(True)
        self._filter_delay.setInterval(150)
        self._filter_delay.timeout.connect(self._reload_library)
        self._shutdown_task: Task | None = None
        self.closing = False
        self.offset = 0
        self._search_split = [414, 586]
        self._frame = None
        self._caption_buttons = None
        self.setWindowTitle("SeekFolio")
        self.setWindowIcon(application_icon())
        self.setMinimumSize(920, 580)
        self.setStyleSheet(WINDOW_STYLE)
        self.statusBar().messageChanged.connect(
            lambda message: self.statusBar().setVisible(
                bool(message) or (self.task is not None and self._task_cancellable)
            )
        )
        self.statusBar().hide()
        # Keep the PySide wrapper alive with its accessibility hints child.
        self._style_hints = (
            QApplication.styleHints() if QApplication.platformName() == "windows" else None
        )
        if self._style_hints is not None:
            self._frame = IntegratedCaption(self.devicePixelRatioF, self._set_caption_hover)
            self._style_hints.accessibility().contrastPreferenceChanged.connect(
                self._update_title_bar
            )
        self.resize(1268, 794)

        self.navigation = QListWidget()
        self.navigation.setObjectName("Navigation")
        self.navigation.setAccessibleName("主导航")
        self.navigation.setSpacing(3)
        self.navigation.setItemDelegate(NavigationDelegate(self.navigation))
        self.navigation.setMouseTracking(True)
        self.navigation.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.navigation.setIconSize(QSize(20, 20))
        self.navigation.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.pages = QStackedWidget()
        self.pages.setAccessibleName("工作区")
        self.library_page = LibraryPage()
        self.search_page = SearchPage()
        self.organize_page = OrganizePage()
        self.settings_page = SettingsPage(storage_status, paths.root, self.remote)
        self.settings_page.image_model_status.setText(
            (
                "已启用 · MobileNetV3-Small · CPU"
                + (f" · {paths.image_model_notice}" if paths.image_model_notice else "")
            )
            if paths.image_model_valid is not False and image_model_installed(paths.image_model)
            else "未启用 · " + (paths.image_model_notice or "缺少本地图片分类模型")
        )
        self.settings_page.startup.setVisible(startup_allowed)
        self.settings_page.startup.setChecked(startup_allowed and starts_with_windows())
        self.settings_page.legacy_startup_notice.setVisible(legacy_startup_registered())
        self.settings_page.pause.setVisible(self.monitor is not None)
        self.settings_page.pause.setChecked(self.monitor is not None and self.monitor.paused)
        bodies = (self.library_page, self.search_page, self.organize_page, self.settings_page)
        for page, body in zip(PAGES, bodies, strict=True):
            item = QListWidgetItem(page.title)
            symbol = {
                "library": "folder",
                "search": "search",
                "organize": "layers",
                "settings": "settings",
            }
            item.setIcon(line_icon(symbol[page.key], "#c6d9ce"))
            item.setSizeHint(QSize(0, 42))
            self.navigation.addItem(item)
            self.pages.addWidget(self._make_page(page, body))

        self.detail_title = label("", "SectionTitle")
        self.detail_hint = label("", "Hint", wrap=True)
        self.detail_hint.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.detail_value = QPlainTextEdit()
        self.detail_value.setReadOnly(True)
        self.detail_value.setMaximumHeight(100)
        self.detail_value.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.tags_button = button("编辑标签", "EditTags")
        self.cancel_duplicate_scan = button("取消重复文件扫描", "CancelDuplicateScan")
        self.cancel_duplicate_scan.clicked.connect(self._cancel_duplicate_scan)
        self.statusBar().addPermanentWidget(self.cancel_duplicate_scan)
        self.cancel_duplicate_scan.hide()
        self.cancel_search = button("取消检索或问答", "CancelSearchTask")
        self.cancel_search.clicked.connect(self._cancel_search)
        self.statusBar().addPermanentWidget(self.cancel_search)
        self.cancel_search.hide()
        self.preview = QPlainTextEdit()
        self.preview.setObjectName("SourcePreview")
        self.preview.setAccessibleName("引用对应的原文")
        self.preview.setReadOnly(True)
        self.setCentralWidget(self._make_shell())

        last_page = self.store.get_preference(LAST_PAGE)
        selected = next((index for index, page in enumerate(PAGES) if page.key == last_page), 0)
        self.navigation.setCurrentRow(selected)
        self._show_page(selected)
        self.navigation.currentRowChanged.connect(self._navigate)
        self._connect_actions()
        self._busy_controls = (
            self.library_page.import_button,
            self.library_page.common_button,
            self.library_page.link_button,
            self.library_page.refresh_button,
            self.library_page.preview_button,
            self.library_page.retry_button,
            self.search_page.find_button,
            self.search_page.ask_action,
            self.search_page.ask_button,
            self.settings_page.remote,
            self.settings_page.pause,
            self.settings_page.startup,
            self.settings_page.exclusions_button,
            self.settings_page.retry_button,
            self.settings_page.unlink_button,
            self.tags_button,
            self.ask_file,
        )
        self.library_page.files.currentItemChanged.connect(self._guard_busy_controls)
        self.settings_page.tasks.currentItemChanged.connect(self._guard_busy_controls)
        self.search_page.results.currentItemChanged.connect(self._guard_busy_controls)
        self._reload_library()
        if PAGES[selected].key == "organize":
            self._reload_organization()
        if self.monitor is not None:
            self.monitor.start()
            self._setup_tray()
            self._updates = QTimer(self)
            self._updates.setInterval(1600)
            self._updates.timeout.connect(self._background_status)
            self._updates.start()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._style_hints is not None:
            self._update_title_bar(self._style_hints.accessibility().contrastPreference())

    def _update_title_bar(self, contrast: Qt.ContrastPreference) -> None:
        high_contrast = contrast == Qt.ContrastPreference.HighContrast
        if self.isVisible() and self._frame is not None and self._caption_buttons is not None:
            self._frame.set_enabled(int(self.winId()), not high_contrast)
            self._caption_buttons.setVisible(not high_contrast)
        if self.tray is not None and isinstance(menu := self.tray.contextMenu(), TrayMenu):
            menu.set_high_contrast(high_contrast)

    def nativeEvent(self, event_type, message):
        if self._frame is not None and event_type == b"windows_generic_MSG":
            result = self._frame.handle_message(int(message))
            if result is not None:
                return True, result
        return super().nativeEvent(event_type, message)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange and self._caption_buttons is not None:
            self._sync_maximize_button()

    def _set_caption_hover(self, index: int | None) -> None:
        if self._caption_buttons is None:
            return
        for position, control in enumerate(self._caption_controls):
            hovered = position == index
            if bool(control.property("captionHover")) != hovered:
                control.setProperty("captionHover", hovered)
                control.style().unpolish(control)
                control.style().polish(control)
                control.update()

    def _toggle_maximized(self) -> None:
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def _sync_maximize_button(self) -> None:
        maximized = self.isMaximized()
        self._maximize_button.setIcon(
            line_icon("caption_restore" if maximized else "caption_maximize")
        )
        name = "向下还原" if maximized else "最大化"
        self._maximize_button.setAccessibleName(name)
        self._maximize_button.setToolTip(name)

    def _make_caption_buttons(self) -> QWidget:
        controls = QWidget()
        row = QHBoxLayout(controls)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self._caption_controls = []
        for icon, name, action in (
            ("caption_minimize", "最小化", self.showMinimized),
            ("caption_maximize", "最大化", self._toggle_maximized),
            ("caption_close", "关闭", self.close),
        ):
            control = QToolButton()
            control.setObjectName("CaptionClose" if icon == "caption_close" else "CaptionButton")
            control.setAccessibleName(name)
            control.setToolTip(name)
            control.setIcon(line_icon(icon))
            control.setIconSize(QSize(14, 14))
            control.setFixedSize(CAPTION_BUTTON_WIDTH, CAPTION_HEIGHT)
            control.clicked.connect(action)
            row.addWidget(control)
            self._caption_controls.append(control)
            if icon == "caption_maximize":
                self._maximize_button = control
        return controls

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon = tray_icon()
        self.tray = QSystemTrayIcon(icon, self)
        menu = TrayMenu(self, icon)
        menu.open_window.triggered.connect(self.reveal)
        menu.toggle_pause.triggered.connect(self.settings_page.pause.toggle)
        menu.refresh_index.triggered.connect(self._refresh)
        menu.exit_app.triggered.connect(self.quit)
        menu.aboutToShow.connect(self._update_tray)
        self.settings_page.pause.toggled.connect(self._update_tray)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._tray_activated)
        if self._style_hints is not None:
            self._update_title_bar(self._style_hints.accessibility().contrastPreference())
        self._update_tray()
        self.tray.show()

    def _update_tray(self) -> None:
        if self.monitor is None or self.tray is None:
            return
        menu = self.tray.contextMenu()
        if isinstance(menu, TrayMenu):
            text = menu.update_status(
                paused=self.monitor.paused,
                error=bool(self.monitor.error),
                busy=self.task is not None,
            )
            tooltip = f"SeekFolio · {text}"
            if self.tray.toolTip() != tooltip:
                self.tray.setToolTip(tooltip)

    def _tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.reveal()

    def reveal(self) -> bool:
        if self.closing:
            return False
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        if QApplication.platformName() == "windows":
            from win32con import SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER, SWP_SHOWWINDOW
            from win32gui import IsWindowVisible, SetWindowPos

            handle = int(self.winId())
            # A hidden Windows launch can suppress Qt's first ShowWindow call.
            if not IsWindowVisible(handle):
                flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_SHOWWINDOW
                SetWindowPos(handle, 0, 0, 0, 0, 0, flags)
            if not IsWindowVisible(handle):
                return False
        self.raise_()
        self.activateWindow()
        return self.isVisible()

    def quit(self) -> None:
        self.closing = True
        self.close()

    def _make_shell(self) -> QWidget:
        shell = QWidget()
        shell.setObjectName("Shell")
        layout = QHBoxLayout(shell)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._make_sidebar())

        work_area = QWidget()
        content = self.work_layout = QHBoxLayout(work_area)
        content.setContentsMargins(24, 24, 22, 24)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        self.workspace_splitter = splitter
        splitter.setHandleWidth(8)
        splitter.addWidget(self.pages)

        detail = QFrame()
        self.detail_panel = detail
        detail.setObjectName("Card")
        detail.setMinimumWidth(218)
        detail_layout = self.detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(18, 20, 18, 20)
        detail_layout.setSpacing(10)
        detail_layout.addWidget(self.detail_title)
        detail_layout.addWidget(self.detail_hint)
        detail_layout.addWidget(self.detail_value)
        detail_layout.addWidget(self.tags_button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.pdf = PdfReader()
        self.pdf.render_failed.connect(self._pdf_failed)
        self.pdf.page_count_found.connect(self._show_pdf_page_count)
        detail_layout.addWidget(self.pdf, 1)
        self.image_preview = ImagePreview()
        detail_layout.addWidget(self.image_preview, 3)
        detail_layout.addWidget(self.preview, 2)
        detail_layout.addWidget(self.organize_page.details, 1)
        self.detail_placeholder = QWidget()
        detail_layout.addWidget(self.detail_placeholder, 1)
        self.ask_file = button("基于此文件提问", "AskFile")
        self.ask_file.setIcon(line_icon("bubble", "#194331"))
        self.ask_file.setIconSize(QSize(23, 23))
        self.ask_file.clicked.connect(self._ask_file)
        self.ask_footer = QFrame()
        self.ask_footer.setObjectName("AskFooter")
        footer = QHBoxLayout(self.ask_footer)
        footer.setContentsMargins(12, 10, 12, 13)
        footer.addWidget(self.ask_file, alignment=Qt.AlignmentFlag.AlignHCenter)
        detail_layout.addWidget(self.ask_footer)
        detail_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        splitter.addWidget(detail)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([590, 295])
        content.addWidget(splitter)

        if self._frame is not None:
            surface = QWidget()
            overlay = QGridLayout(surface)
            overlay.setContentsMargins(0, 0, 0, 0)
            overlay.addWidget(work_area, 0, 0)
            self._caption_buttons = self._make_caption_buttons()
            self._caption_buttons.hide()
            overlay.addWidget(
                self._caption_buttons, 0, 0, Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight
            )
            layout.addWidget(surface, 1)
        else:
            layout.addWidget(work_area, 1)
        return shell

    def _make_sidebar(self) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(178)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(12, 22, 12, 0)
        layout.setSpacing(28)

        brand = QVBoxLayout()
        brand.setContentsMargins(14, 0, 0, 0)
        brand.setSpacing(0)
        icon = QLabel()
        icon.setPixmap(self.windowIcon().pixmap(QSize(46, 46), self.devicePixelRatioF()))
        icon.setContentsMargins(15, 0, 0, 0)
        brand.addWidget(icon, alignment=Qt.AlignmentFlag.AlignLeft)
        brand.addWidget(label("SeekFolio", "Brand"))
        layout.addLayout(brand)
        layout.addWidget(self.navigation, 1)
        return sidebar

    def _make_page(self, page: Page, body: QWidget) -> QWidget:
        if page.key == "search":
            return body
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 1, 0, 0)
        layout.setSpacing(7)
        layout.addWidget(label(page.title, "PageTitle"))
        layout.addWidget(label(page.description, "Hint", wrap=True))
        layout.addSpacing(10)
        layout.addWidget(body, 1)
        return widget

    def _show_page(self, index: int) -> None:
        page = PAGES[index]
        searching = page.key == "search"
        target = self.search_page.splitter if searching else self.workspace_splitter
        previous = self.detail_panel.parentWidget()
        if previous is not target:
            if previous is self.search_page.splitter:
                self._search_split = previous.sizes()
            target.addWidget(self.detail_panel)
        self.work_layout.setContentsMargins(*((0, 0, 0, 0) if searching else (24, 31, 22, 24)))
        self.detail_panel.setObjectName("SearchDetail" if searching else "Card")
        self.detail_panel.style().unpolish(self.detail_panel)
        self.detail_panel.style().polish(self.detail_panel)
        self.detail_layout.setContentsMargins(*((0, 0, 0, 0) if searching else (18, 20, 18, 20)))
        self.detail_layout.setSpacing(0 if searching else 10)
        self.detail_title.setContentsMargins(*((20, 10, 16, 5) if searching else (0, 0, 0, 0)))
        self.detail_hint.setContentsMargins(*((20, 2, 18, 8) if searching else (0, 0, 0, 0)))
        self.ask_footer.setVisible(searching)
        self.ask_file.setEnabled(self._result_file() is not None)
        self.pages.setCurrentIndex(index)
        if searching:
            target.setStretchFactor(0, 1)
            target.setStretchFactor(1, 1)
            if previous is not target:
                QTimer.singleShot(0, target, self._size_search_split)
        else:
            target.setSizes([650, 300])
        self._reset_detail()
        if page.key == "library":
            self._file_detail()
        elif searching and self.search_page.results.currentItem() is not None:
            self._preview_citation(self.search_page.results.currentItem())
        elif page.key == "organize":
            self._organization_detail()
        elif page.key == "settings":
            self._task_detail()
            self.settings_page.model_status.setText(self.search.semantic.status)
        self._guard_busy_controls()

    def _size_search_split(self) -> None:
        splitter = self.search_page.splitter
        if splitter.count() == 2:
            left, right = self._search_split
            width = splitter.width() - splitter.handleWidth()
            left_width = (
                round(width * left / (left + right)) if left + right else width * 414 // 1000
            )
            splitter.setSizes([left_width, width - left_width])

    def _reset_detail(self, *, release_pdf: bool = True) -> None:
        self._cancel_preview()
        page = PAGES[self.pages.currentIndex()]
        self.detail_title.setText(page.detail_title)
        self.detail_hint.setText(page.detail_hint)
        if release_pdf:
            self.pdf.reset()
        else:
            self.pdf.clear_document()
        self.image_preview.reset()
        self.detail_value.hide()
        self.tags_button.hide()
        self.detail_hint.show()
        self.detail_title.show()
        self.detail_placeholder.show()
        self.preview.setExtraSelections([])
        self.preview.clear()
        self.preview.hide()
        self.organize_page.details.hide()

    def _navigate(self, index: int) -> None:
        if index < 0:
            return
        if PAGES[index].key != "organize":
            self._cancel_organization()
        self._show_page(index)
        self._pending_page = PAGES[index].key
        self._start_catalog_task()
        if PAGES[index].key == "organize":
            self._reload_organization()

    def _open_data_dir(self) -> None:
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.paths.root))):
            self.statusBar().showMessage("无法打开数据目录，可复制路径后在资源管理器中打开。", 5000)

    def _connect_actions(self) -> None:
        library = self.library_page
        library.import_button.clicked.connect(self._import_files)
        library.common_button.clicked.connect(self._add_common)
        library.link_button.clicked.connect(self._link_directory)
        library.refresh_button.clicked.connect(self._refresh)
        library.filter.textChanged.connect(self._filter_changed)
        library.previous.clicked.connect(lambda: self._page(-PAGE_SIZE))
        library.next.clicked.connect(lambda: self._page(PAGE_SIZE))
        library.preview_button.clicked.connect(self._preview_file)
        library.locate_button.clicked.connect(lambda: self._locate(library.selected_file()))
        library.files.itemActivated.connect(self._preview_file)
        library.files.currentItemChanged.connect(self._file_detail)
        library.retry_button.clicked.connect(lambda: self._retry(library.selected_file()))
        self.tags_button.clicked.connect(self._edit_tags)

        search = self.search_page
        search.search_requested.connect(lambda query: self._search(False, query=query))
        search.scope_changed.connect(self._search_scope_changed)
        search.ask_action.triggered.connect(lambda: self._search(True))
        search.scope_button.clicked.connect(lambda: search.choose_scope(self.store))
        search.scope_button.clicked.connect(self._mark_search_results_stale)
        search.query.textChanged.connect(self._mark_search_results_stale)
        search.mode.currentIndexChanged.connect(self._mark_search_results_stale)
        search.file_type.currentIndexChanged.connect(self._mark_search_results_stale)
        search.source.currentIndexChanged.connect(self._mark_search_results_stale)
        search.sort.currentIndexChanged.connect(self._mark_search_results_stale)
        search.locate_action.triggered.connect(lambda: self._locate(self._result_file()))
        search.results.currentItemChanged.connect(
            lambda current, _: self.ask_file.setEnabled(current is not None)
        )
        search.results.currentItemChanged.connect(
            lambda current, _: (
                self._preview_citation(current)
                if current is not None and self.pages.currentWidget() is search
                else None
            )
        )
        search.results.itemActivated.connect(self._preview_citation)

        organize = self.organize_page
        organize.refresh.clicked.connect(self._reload_organization)
        organize.scan_duplicates.clicked.connect(self._scan_duplicates)
        organize.locate_duplicate.clicked.connect(self._locate_duplicate)
        organize.detail_changed.connect(self._organization_detail)
        organize.save_tags.clicked.connect(self._save_organization_tags)
        organize.tag_input.returnPressed.connect(self._save_organization_tags)
        organize.preview.clicked.connect(self._preview_organization)
        organize.preview_folder.clicked.connect(lambda: self._preview_organization(custom=True))
        organize.history.currentIndexChanged.connect(self._show_organization_plan)
        organize.apply.clicked.connect(lambda: self._execute_organization(undo=False))
        organize.undo.clicked.connect(lambda: self._execute_organization(undo=True))

        settings = self.settings_page
        settings.open_button.clicked.connect(self._open_data_dir)
        settings.exclusions_button.clicked.connect(self._edit_exclusions)
        settings.tasks.currentItemChanged.connect(self._task_detail)
        settings.retry_button.clicked.connect(lambda: self._retry(settings.selected_task()))
        settings.unlink_button.clicked.connect(self._unlink_directory)
        settings.startup.toggled.connect(self._toggle_startup)
        if self.monitor is not None:
            settings.pause.toggled.connect(self.monitor.pause)

    def _edit_exclusions(self) -> None:
        sources = [Path(source.path) for source in self.store.sources()]
        if not sources:
            self.statusBar().showMessage("关联目录后即可设置排除目录。", 5000)
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("管理排除目录")
        dialog.resize(600, 360)
        layout = QVBoxLayout(dialog)
        layout.addWidget(label("选择已关联来源下无需索引的目录。", "Hint"))
        entries = QListWidget()
        entries.setAccessibleName("排除目录")
        entries.addItems(list(map(str, self.library.excluded_directories)))
        layout.addWidget(entries)
        add = button("添加目录")
        remove = button("移除所选")
        actions = QHBoxLayout()
        actions.addWidget(add)
        actions.addWidget(remove)
        actions.addStretch()
        layout.addLayout(actions)

        def choose() -> None:
            directory = QFileDialog.getExistingDirectory(
                dialog,
                "选择要排除的目录",
                str(sources[0]),
                QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontResolveSymlinks,
            )
            if not directory:
                return
            path = Path(os.path.abspath(directory))
            if not any(path.is_relative_to(source) for source in sources):
                QMessageBox.warning(dialog, "无法排除目录", "请选择已关联来源下的目录。")
                return
            if all(Path(entries.item(i).text()) != path for i in range(entries.count())):
                entries.addItem(str(path))

        add.clicked.connect(choose)
        remove.clicked.connect(lambda: entries.takeItem(entries.currentRow()))
        remove.setEnabled(False)
        entries.currentRowChanged.connect(lambda row: remove.setEnabled(row >= 0))
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        directories = [Path(entries.item(i).text()) for i in range(entries.count())]

        def apply(stop: Callable[[], bool]) -> None:
            self.library.set_excluded_directories(directories)
            if self.monitor is None:
                self.library.refresh(stop)
            else:
                for source in self.store.sources():
                    if stop():
                        break
                    self.library.prune_excluded(source)

        self._start("正在更新排除目录…", apply, self._exclusions_changed, writes=True)

    def _exclusions_changed(self, _result: object) -> None:
        self._after_index()
        if self.monitor is not None:
            self.monitor.refresh()

    def _start(
        self,
        message: str,
        operation: Callable[[Callable[[], bool]], Any],
        completed: Callable[[Any], None],
        *,
        writes: bool = False,
        cancellable: bool = False,
        cancel_notice: str = "",
        cancel_event: Event | None = None,
    ) -> None:
        if self.closing:
            return
        if self.task is not None:
            self.statusBar().showMessage("当前操作尚未结束，请先取消或等待完成。", 5000)
            return
        if writes and cancellable:
            raise ValueError("Writing tasks cannot use the search cancellation control")

        def run(stop: Callable[[], bool]) -> Any:
            with (
                self.monitor.foreground() if writes and self.monitor is not None else nullcontext()
            ):
                return None if stop() else operation(stop)

        self._task_cancellable = cancellable
        self._task_cancelled = False
        self._task_cancel_notice = cancel_notice
        self.task = Task(self, run, completed, cancel_event)
        self.task.finished.connect(self._finished)
        if cancellable:
            self._set_search_busy(True)
            self.cancel_search.setEnabled(True)
            self.cancel_search.show()
        else:
            self._enable_actions(False)
        self.statusBar().showMessage(message)
        self.task.start()

    def _set_search_busy(self, busy: bool) -> None:
        if busy:
            self._busy_states = [(control, control.isEnabled()) for control in self._busy_controls]
            self.organize_page.setEnabled(False)
            self.organize_page.details.setEnabled(False)
            self._guard_busy_controls()
            return
        organize_enabled = self.organization_task is None
        self.organize_page.setEnabled(organize_enabled)
        self.organize_page.details.setEnabled(organize_enabled)
        for control, enabled in self._busy_states:
            control.setEnabled(enabled)
        self._busy_states = []
        self.library_page._update_actions()
        self.settings_page._update_actions()
        self.ask_file.setEnabled(self._result_file() is not None)

    def _guard_busy_controls(self, *_args: object) -> None:
        if self.task is not None and self._task_cancellable:
            for control in self._busy_controls:
                control.setEnabled(False)

    def _cancel_search(self) -> None:
        if self.task is not None and self._task_cancellable:
            self._task_cancelled = True
            self.task.interrupt()
            self.cancel_search.setEnabled(False)
            self.statusBar().showMessage("正在取消检索或问答…")

    def _enable_actions(self, enabled: bool) -> None:
        for page in (
            self.library_page,
            self.search_page,
            self.settings_page,
        ):
            page.setEnabled(enabled)
        organize_enabled = enabled and self.organization_task is None
        self.organize_page.setEnabled(organize_enabled)
        self.organize_page.details.setEnabled(organize_enabled)
        self.tags_button.setEnabled(enabled)
        if enabled:
            self.cancel_duplicate_scan.hide()

    def _finished(self) -> None:
        task = self.task
        if task is None:
            return
        task.wait()
        cancellable, cancelled = self._task_cancellable, self._task_cancelled
        cancel_notice = self._task_cancel_notice
        self.task = None
        self._task_cancellable = False
        self._task_cancelled = False
        self._task_cancel_notice = ""
        task.deleteLater()
        if self.closing:
            self.close()
            return
        if cancellable:
            self._set_search_busy(False)
            self.cancel_search.hide()
        else:
            self._enable_actions(True)
        self.statusBar().clearMessage()
        self.settings_page.model_status.setText(self.search.semantic.status)
        if cancelled:
            if cancel_notice:
                note = self.search_page.note.text()
                self.search_page.note.setText(f"{note}\n{cancel_notice}" if note else cancel_notice)
            self.statusBar().showMessage(cancel_notice or "已取消检索或问答。", 8000)
        elif task.error:
            self.statusBar().showMessage(task.error, 8000)
        else:
            task.completed(task.result)
        pending_query = self._pending_scope_query
        self._pending_scope_query = None
        if pending_query and self.task is None and self.pages.currentWidget() is self.search_page:
            self._search(False, query=pending_query)
        if self.task is None:
            self._start_catalog_task()
        if self._organization_pending:
            self._organization_pending = False
            if PAGES[self.pages.currentIndex()].key == "organize":
                self._reload_organization()

    def _cancel_preview(self) -> None:
        self._preview_request += 1
        self._preview_pending = None
        if self.preview_task is not None:
            self.preview_task.requestInterruption()

    def _start_preview(
        self,
        operation: Callable[[Callable[[], bool]], Any],
        completed: Callable[[Any], None],
    ) -> None:
        if self.closing:
            return
        self._preview_request += 1
        self._preview_pending = (self._preview_request, operation, completed)
        if self.preview_task is not None:
            self.preview_task.requestInterruption()
            return
        self._launch_preview()

    def _launch_preview(self) -> None:
        if self.preview_task is not None or self._preview_pending is None or self.closing:
            return
        request, operation, completed = self._preview_pending
        self._preview_pending = None
        self._preview_active_request = request

        def run(stop: Callable[[], bool]) -> Any:
            return None if stop() else operation(stop)

        def done(result: Any) -> None:
            if request != self._preview_request or self.closing:
                return
            completed(result)

        self.preview_task = Task(self, run, done)
        self.preview_task.finished.connect(self._preview_finished)
        self.preview_task.start()

    def _preview_finished(self) -> None:
        task = self.preview_task
        if task is None:
            return
        active = self._preview_active_request
        task.wait()
        self.preview_task = None
        task.deleteLater()
        if self.closing:
            self.close()
            return
        if task.error:
            if active == self._preview_request:
                self.statusBar().showMessage(task.error, 8000)
                if self.detail_hint.isVisible() and self.detail_hint.text().startswith("正在读取"):
                    self.detail_hint.setText(task.error)
        else:
            task.completed(task.result)
        self._launch_preview()

    def _cancel_organization(self) -> None:
        self._organization_request += 1
        self._organization_pending_task = None
        if self.organization_task is not None:
            self.organization_task.requestInterruption()
        if self.task is None and self.statusBar().currentMessage() in {
            "正在刷新整理页面…",
            "正在读取整理计划…",
        }:
            self.statusBar().clearMessage()

    def _start_organization(
        self,
        message: str,
        operation: Callable[[Callable[[], bool]], Any],
        completed: Callable[[Any], None],
    ) -> None:
        if self.closing:
            return
        self._organization_request += 1
        self._organization_pending_task = (
            self._organization_request,
            message,
            operation,
            completed,
        )
        if self.organization_task is not None:
            self.organization_task.requestInterruption()
            return
        self._launch_organization()

    def _launch_organization(self) -> None:
        if (
            self.organization_task is not None
            or self._organization_pending_task is None
            or self.closing
        ):
            return
        request, message, operation, completed = self._organization_pending_task
        self._organization_pending_task = None
        self._organization_active_request = request

        def run(stop: Callable[[], bool]) -> Any:
            return None if stop() else operation(stop)

        def done(result: Any) -> None:
            if request != self._organization_request or self.closing:
                return
            completed(result)

        self.organization_task = Task(self, run, done)
        self.organization_task.finished.connect(self._organization_finished)
        self.organize_page.setEnabled(False)
        self.organize_page.details.setEnabled(False)
        if self.task is None and PAGES[self.pages.currentIndex()].key == "organize":
            self.statusBar().showMessage(message)
        self.organization_task.start()

    def _organization_finished(self) -> None:
        task = self.organization_task
        if task is None:
            return
        active = self._organization_active_request
        task.wait()
        self.organization_task = None
        task.deleteLater()
        if self.closing:
            self.close()
            return
        if self.task is None:
            self.organize_page.setEnabled(True)
            self.organize_page.details.setEnabled(True)
            if self.statusBar().currentMessage() in {"正在刷新整理页面…", "正在读取整理计划…"}:
                self.statusBar().clearMessage()
        if task.error:
            if active == self._organization_request:
                self.statusBar().showMessage(task.error, 8000)
        else:
            task.completed(task.result)
        self._launch_organization()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.tray is not None and not self.closing:
            self.hide()
            event.ignore()
            return
        self.closing = True
        self._filter_delay.stop()
        self._catalog_pending = False
        self._cancel_preview()
        self._cancel_organization()
        if self.monitor is not None:
            self.monitor.request_stop()
        if self.task is not None:
            self.task.interrupt()
            self.statusBar().showMessage("当前操作结束后关闭窗口。")
            event.ignore()
            return
        self._start_catalog_task()
        if (
            self.catalog_task is not None
            or self.preview_task is not None
            or self.organization_task is not None
        ):
            event.ignore()
            return
        if self.tray is not None:
            self.tray.hide()
        if self.monitor is not None:
            if self._shutdown_task is None:
                self.statusBar().showMessage("正在停止后台索引…")
                monitor = self.monitor
                self._shutdown_task = Task(self, lambda _: monitor.stop(), lambda _: None)
                self._shutdown_task.finished.connect(self._monitor_stopped)
                self._shutdown_task.start()
            event.ignore()
            return
        self.pdf.reset()
        self.image_preview.reset()
        super().closeEvent(event)
        if self.tray is not None:
            QApplication.quit()

    def _monitor_stopped(self) -> None:
        assert self._shutdown_task is not None
        self._shutdown_task.wait()
        self._shutdown_task.deleteLater()
        self._shutdown_task = None
        self.monitor = None
        self.close()

    def shutdown(self) -> None:
        self.pdf.reset()
        self.image_preview.reset()
        self.closing = True
        self._filter_delay.stop()
        self._cancel_preview()
        self._cancel_organization()
        if self.organization_task is not None:
            self.organization_task.wait()
        if self.preview_task is not None:
            self.preview_task.wait()
        if self.catalog_task is not None:
            self.catalog_task.wait()
        if self._pending_page is not None:
            try:
                self.store.set_preference(LAST_PAGE, self._pending_page)
            except sqlite3.Error:
                logging.getLogger(__name__).exception("Could not save SeekFolio navigation")
            self._pending_page = None
        if self.task is not None:
            self.task.interrupt()
            self.task.wait()
        if self._shutdown_task is not None:
            self._shutdown_task.wait()
        elif self.monitor is not None:
            self.monitor.stop()

    def _reload_library(self) -> None:
        if not self.closing and not self._filter_delay.isActive():
            self._catalog_request += 1
            self._catalog_pending = True
            self._start_catalog_task()

    def _start_catalog_task(self) -> None:
        if self.catalog_task is not None:
            return
        load = self._catalog_pending and not self.closing and not self._filter_delay.isActive()
        preference = self._pending_page if self.task is None else None
        if not load and preference is None:
            return
        if preference is not None:
            self._pending_page = None
        if load:
            self._catalog_pending = False
        request = self._catalog_request
        offset = self.offset
        query = self.library_page.filter.text().strip()
        store = self.store

        def read(_stop: Callable[[], bool]) -> Any:
            if preference is not None:
                try:
                    store.set_preference(LAST_PAGE, preference)
                except sqlite3.Error:
                    logging.getLogger(__name__).exception("Could not save SeekFolio navigation")
            if not load:
                return None
            revision = store.catalog_revision
            start = offset
            records = store.files(limit=PAGE_SIZE + 1, offset=start, name=query)
            if not records and start:
                start = 0
                records = store.files(limit=PAGE_SIZE + 1, name=query)
            return (
                revision,
                start,
                records,
                store.counts(),
                store.sources(),
                store.files(limit=100, status="tasks"),
            )

        def show(snapshot: Any) -> None:
            if snapshot is None or request != self._catalog_request:
                return
            initial = self._catalog_revision == -1
            self._catalog_revision, self.offset, records, counts, sources, tasks = snapshot
            self.library_page.show_files(records, counts, self.offset)
            self.settings_page.show_tasks(tasks, sources)
            self.search_page.show_sources(sources)
            if initial and self.monitor is None and self.task is None and (counts[0] or sources):
                self._refresh()

        self.catalog_task = Task(self, read, show)
        self.catalog_task.finished.connect(self._catalog_finished)
        self.catalog_task.start()

    def _catalog_finished(self) -> None:
        task = self.catalog_task
        if task is None:
            return
        task.wait()
        self.catalog_task = None
        task.deleteLater()
        if self.closing:
            self.close()
            return
        if task.error:
            self.statusBar().showMessage(task.error, 5000)
        else:
            task.completed(task.result)
        self._start_catalog_task()

    def _filter_changed(self) -> None:
        self.offset = 0
        self._catalog_request += 1
        self._filter_delay.start()

    def _page(self, shift: int) -> None:
        self.offset = max(0, self.offset + shift)
        self._reload_library()

    def _background_status(self) -> None:
        self._update_tray()
        if not self.isVisible() or self.task is not None or self.monitor is None:
            return
        if self.catalog_task is None and self._catalog_revision != self.store.catalog_revision:
            self._reload_library()
        self.settings_page.model_status.setText(self.search.semantic.status)
        if self.monitor.error:
            self.statusBar().showMessage(self.monitor.error, 1500)

    def _toggle_startup(self, enabled: bool) -> None:
        try:
            set_startup(enabled)
        except OSError:
            checkbox = self.settings_page.startup
            checkbox.blockSignals(True)
            checkbox.setChecked(starts_with_windows())
            checkbox.blockSignals(False)
            self.statusBar().showMessage("无法更新 Windows 登录启动设置。", 6500)

    def _after_index(self, _result: object = None) -> None:
        self._reload_library()
        self._displayed_search_context = None
        self.search_page.clear_results()
        if self.pages.currentIndex() == 1:
            self._reset_detail()

    def _import_files(self) -> None:
        patterns = " ".join(f"*{extension}" for extension in EXTENSIONS)
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "导入文件",
            "",
            f"支持的文件 ({patterns})",
            options=QFileDialog.Option.DontResolveSymlinks,
        )
        if files:
            self._start(
                "正在保存受管副本并建立索引…",
                lambda stop: self.library.import_files(map(Path, files), stop),
                self._imported,
                writes=True,
            )

    def _imported(self, report: ImportReport) -> None:
        self._after_index()
        if report.skipped:
            notes = " · ".join(report.skipped[:3])
            self.statusBar().showMessage(
                f"接入 {report.count} 份，跳过 {len(report.skipped)} 份。 {notes}", 8000
            )

    def _link_directory(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self,
            "关联只读目录",
            "",
            QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontResolveSymlinks,
        )
        if directory:
            self._start(
                "正在登记关联目录…",
                lambda stop: (
                    self.library.register_directory(Path(directory))
                    if self.monitor is not None
                    else self.library.link_directory(Path(directory), stop)
                ),
                self._sources_changed,
                writes=True,
            )

    def _add_common(self) -> None:
        paths = common_locations()
        if not paths:
            self.statusBar().showMessage("未找到可关联的文档、下载或 D 盘。", 6000)
            return
        message = QMessageBox(self)
        message.setWindowTitle("接入常用位置")
        message.setTextFormat(Qt.TextFormat.PlainText)
        message.setText("将持续只读索引以下位置。\n\n" + "\n".join(map(str, paths)))
        apply = message.addButton("接入并开始索引", QMessageBox.ButtonRole.AcceptRole)
        message.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        message.exec()
        if message.clickedButton() != apply:
            return

        def add(stop: Callable[[], bool]) -> None:
            for path in paths:
                if stop():
                    return
                self.library.register_directory(path)
            if self.monitor is None:
                self.library.refresh(stop)

        self._start("正在登记常用位置…", add, self._sources_changed, writes=True)

    def _sources_changed(self, _result: object = None) -> None:
        self._reload_library()
        if self.monitor is not None:
            self.monitor.refresh()

    def _unlink_directory(self) -> None:
        source = self.settings_page.selected_task()
        if isinstance(source, Source):
            self._start(
                "正在取消目录关联…",
                lambda _: self.store.remove_source(source.id),
                self._sources_changed,
                writes=True,
            )

    def _refresh(self) -> None:
        if self.monitor is not None and not self.monitor.paused:
            self.monitor.refresh()
            self.statusBar().showMessage("已请求后台刷新索引。", 3500)
        else:
            self._start(
                "正在检查文件变化并更新索引…", self.library.refresh, self._after_index, writes=True
            )

    def _retry(self, entry: FileRecord | Source | None) -> None:
        if isinstance(entry, FileRecord):
            self._start(
                "正在重试索引…",
                lambda _: self.library.retry(entry.id),
                self._after_index,
                writes=True,
            )
        elif isinstance(entry, Source):
            self._refresh()

    def _file_detail(self) -> None:
        if self.pages.currentIndex() != 0:
            return
        self._reset_detail()
        if file := self.library_page.selected_file():
            self._display_file(file)
            self.tags_button.show()
            if (
                file.extension in IMAGE_EXTENSIONS
                and file.status in {"ready", "cataloged"}
                and (file.size is None or file.size <= MAX_FILE_BYTES)
            ):
                self._start_preview(
                    lambda stop, target=file: self._load_library_thumbnail(target, stop),
                    self._show_library_thumbnail,
                )

    def _edit_tags(self) -> None:
        file = self.library_page.selected_file()
        if file is None:
            return
        dialog = TagDialog(self, file, self.store.file_tags(file.id), suggested_tags(file))
        if dialog.exec() == QDialog.DialogCode.Accepted:
            tags = dialog.tags()
            self._start(
                "正在保存标签…",
                lambda _: self.library.set_file_tags(file.id, tags),
                self._tags_saved,
                writes=True,
            )
        dialog.deleteLater()

    def _tags_saved(self, _result: object) -> None:
        self._file_detail()
        self.statusBar().showMessage("标签已保存。", 3500)

    def _scan_duplicates(self) -> None:
        if self.task is not None or self.closing:
            return
        self._start("正在扫描完全重复的文件…", self.library.find_duplicates, self._duplicates_found)
        self.cancel_duplicate_scan.setEnabled(True)
        self.cancel_duplicate_scan.show()

    def _cancel_duplicate_scan(self) -> None:
        if self.task is not None:
            self.task.interrupt()
            self.cancel_duplicate_scan.setEnabled(False)
            self.statusBar().showMessage("正在取消重复文件扫描…")

    def _duplicates_found(self, report: DuplicateReport | None) -> None:
        if report is None:
            self.statusBar().showMessage("已取消重复文件扫描。", 3500)
        else:
            self.organize_page.show_duplicate_report(report)

    def _locate_duplicate(self) -> None:
        if file := self.organize_page.selected_duplicate():
            self._locate(self.store.file(file.id))

    def _task_detail(self) -> None:
        if self.pages.currentIndex() != 3:
            return
        self._reset_detail()
        entry = self.settings_page.selected_task()
        if isinstance(entry, FileRecord):
            self._display_file(entry)
        elif isinstance(entry, Source):
            self.detail_hint.setText(f"{entry.path}\n\n{entry.reason or '只读关联目录'}")

    def _display_file(self, file: FileRecord) -> None:
        tags = self.store.file_tags(file.id)
        parts = (
            file.name,
            file_origin(file),
            STATUS[file.status],
            file.reason,
            "标签\n" + "、".join(tags) if tags else "",
            "画面标签\n" + file.image_labels if file.image_labels else "",
            "文件路径",
        )
        self.detail_hint.setText("\n\n".join(filter(None, parts)))
        self._show_detail_value(str(self.library.path_for(file)), "文件路径")

    def _show_detail_value(self, value: str, name: str) -> None:
        self.detail_value.setAccessibleName(name)
        self.detail_value.setPlainText(value)
        self.detail_value.show()

    def _organization_detail(self) -> None:
        if PAGES[self.pages.currentIndex()].key == "organize":
            page = self.organize_page
            self.detail_title.setText(page.show_detail(self.paths.workspace))
            hidden = page.details.isHidden()
            self.detail_hint.setVisible(hidden)
            self.detail_placeholder.setVisible(hidden)

    def _reload_organization(self) -> None:
        if self.task is not None:
            self._organization_pending = True
            return
        organizer = self.library.organizer
        plan_id = self.organize_page.history_id()

        def load(stop: Callable[[], bool]) -> OrganizationSnapshot:
            organizer.recover()
            return organizer.snapshot(plan_id, stop)

        self._start_organization("正在刷新整理页面…", load, self.organize_page.show_snapshot)

    def _save_organization_tags(self) -> None:
        page = self.organize_page
        if (file := page.selected_file()) is None:
            return
        self._cancel_organization()
        tags, plan_id = page.tag_input.text(), page.history_id()
        organizer = self.library.organizer

        def save(stop: Callable[[], bool]) -> OrganizationSnapshot:
            organizer.edit_tags(file.id, tags)
            return organizer.snapshot(plan_id, stop)

        def show(snapshot: OrganizationSnapshot) -> None:
            page.show_snapshot(snapshot)
            self.statusBar().showMessage("标签已保存。", 4000)

        self._start("正在保存标签…", save, show, writes=True)

    def _preview_organization(self, *, custom: bool = False) -> None:
        page = self.organize_page
        selected = page.checked_files()
        if not selected:
            return
        organizer = self.library.organizer
        folder = None
        if custom:
            folder, accepted = QInputDialog.getText(
                self, "选择目标目录", r"输入工作区内的相对目录，例如 课程资料\编译原理。"
            )
            if not accepted:
                return
        self._cancel_organization()

        def preview(stop: Callable[[], bool]) -> OrganizationSnapshot:
            plan = organizer.preview(selected, folder)
            return organizer.snapshot(plan.id, stop)

        def show(snapshot: OrganizationSnapshot) -> None:
            page.show_snapshot(snapshot)
            page.tabs.setCurrentIndex(2)
            skipped = len(selected) - len(snapshot.plan.items)
            message = "计划已生成。请核对目标位置，再确认执行。"
            if skipped:
                message += f" {skipped} 项状态已变更或不可整理，未加入计划。"
            self.statusBar().showMessage(message, 8000)

        self._start("正在生成整理计划…", preview, show, writes=True)

    def _show_organization_plan(self) -> None:
        page = self.organize_page
        page.show_plan(None)
        if plan_id := page.history_id():
            self._start_organization(
                "正在读取整理计划…", lambda _: self.store.move_plan(plan_id), page.show_plan
            )

    def _execute_organization(self, *, undo: bool) -> None:
        page = self.organize_page
        plan = page.plan
        if plan is None or self.task is not None:
            return
        selected = {"moved", "undo_failed"} if undo else {"pending"}
        count = sum(item.state in selected for item in plan.items)
        if not count:
            return
        action = "撤销移动" if undo else "确认执行"
        description = (
            f"按逆序将 {count} 个受管副本移回原位置？"
            if undo
            else f"按预览将 {count} 个受管副本移到目标位置？"
        )
        dialog = QMessageBox(self)
        dialog.setWindowTitle(action)
        dialog.setText(description)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
        )
        dialog.button(QMessageBox.StandardButton.Yes).setText(action)
        dialog.button(QMessageBox.StandardButton.Cancel).setText("取消")
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if dialog.exec() != QMessageBox.StandardButton.Yes:
            return
        self._cancel_organization()
        organizer = self.library.organizer

        def execute(stop: Callable[[], bool]) -> OrganizationSnapshot:
            organizer.run(plan.id, plan.digest, stop, undo=undo)
            return organizer.snapshot(plan.id, stop)

        def show(snapshot: OrganizationSnapshot) -> None:
            page.show_snapshot(snapshot)
            self._after_index()

        self._start(f"正在{action}…", execute, show, writes=True)

    def _mark_previous_search(self) -> None:
        note = self.search_page.note.text()
        if not note.startswith("上一轮结果"):
            self.search_page.note.setText(f"上一轮结果：{note}" if note else "上一轮结果")

    def _mark_search_results_stale(self, *_args: object) -> None:
        if self._displayed_search_context is not None:
            page = self.search_page
            current = (page.query.text().strip(), *page.filters())
            if current != self._displayed_search_context:
                self._mark_previous_search()

    def _search_scope_changed(self) -> None:
        page = self.search_page
        if page.last_search is not None:
            if self.task is not None:
                self._pending_scope_query = page.last_search.query
                self._mark_previous_search()
            else:
                self._search(False, query=page.last_search.query)

    def _search(self, ask: bool, *, query: str | None = None) -> None:
        page = self.search_page
        if self.closing:
            return
        if self.task is not None:
            self.statusBar().showMessage("当前操作尚未结束，请先取消或等待完成。", 5000)
            return
        input_at_start = page.query.text().strip()
        query = (page.query.text() if query is None else query).strip()
        if not query:
            page.query.setFocus()
            return
        mode, scope = page.filters()
        if page.last_search is not None or page.results.count() or page.answer.toPlainText():
            self._mark_previous_search()

        def show(result: Any) -> None:
            if page.query.text().strip() != input_at_start:
                self.statusBar().showMessage("检索条件已改变，请重新检索。", 5000)
                return
            if page.filters() != (mode, scope):
                self._pending_scope_query = query
                return
            if self.pages.currentWidget() is page:
                self._reset_detail()
            self._displayed_search_context = (query, mode, scope)
            if ask:
                page.show_answer(result)
            else:
                page.show_search(result, query, scope)

        if ask:
            remote = self.remote if self.settings_page.remote.isChecked() else None
            cancel_event = Event()
            self._start(
                "正在检索证据并生成问答…",
                lambda stop: self.questions.ask(
                    query,
                    mode,
                    scope,
                    remote,
                    stop,
                    wait_for_vectors=self.monitor is None,
                    cancel_event=cancel_event,
                ),
                show,
                cancellable=True,
                cancel_notice="已取消等待；已发送的远程请求可能仍在处理。" if remote else "",
                cancel_event=cancel_event,
            )
        else:
            self._start(
                "正在检索资料库…",
                lambda stop: self.search.find(
                    query,
                    mode,
                    scope,
                    cancelled=stop,
                    wait_for_vectors=self.monitor is None,
                ),
                show,
                cancellable=True,
            )

    def _preview_file(self) -> None:
        file = self.library_page.selected_file()
        if file is not None and file.status in {"ready", "cataloged"}:
            self._reset_detail()
            self.detail_hint.setText("正在读取预览…")
            self._start_preview(
                lambda stop, file_id=file.id: self._load_file_preview(file_id, stop),
                lambda payload: self._show_preview_payload(payload, 0),
            )

    def _preview_citation(self, item: QListWidgetItem) -> None:
        citation = item.data(ROLE)
        if isinstance(citation, FileRecord):
            self._reset_detail(release_pdf=False)
            if (citation.extension == ".pdf" and citation.status == "ready") or (
                citation.extension in IMAGE_EXTENSIONS and citation.status in {"ready", "cataloged"}
            ):
                self.detail_hint.setText(
                    "正在读取图片…" if citation.extension in IMAGE_EXTENSIONS else "正在读取 PDF…"
                )
                self._start_preview(
                    lambda stop, file_id=citation.id: self._load_file_preview(file_id, stop),
                    lambda payload: self._show_preview_payload(payload, 1),
                )
                return
            self.detail_title.setText("文件详情")
            self._display_file(citation)
            return
        self._reset_detail(release_pdf=False)
        passage = citation.passage
        self.detail_hint.setText("正在读取预览…")
        self._start_preview(
            lambda stop, target=passage, quote=citation.quote: self._load_passage_preview(
                target, quote, stop
            ),
            lambda payload: self._show_preview_payload(payload, 1),
        )

    def _ask_file(self) -> None:
        file = self._result_file()
        if file is None:
            return
        page = self.search_page
        question, accepted = QInputDialog.getText(self, "基于此文件提问", file.name)
        if not accepted or not question.strip():
            return
        page.set_file_scope((file.id,), file.name, refresh=False)
        page.query.setText(question.strip())
        self._search(True)

    def _result_file(self) -> FileRecord | None:
        item = self.search_page.results.currentItem()
        if item is None:
            return None
        entry = item.data(ROLE)
        return entry if isinstance(entry, FileRecord) else entry.passage.file

    def _locate(self, file: FileRecord | None) -> None:
        if file is None or not self.library.catalog_current(file):
            self.statusBar().showMessage("文件已移动或无法访问。", 5000)
            return
        path = self.library.path_for(file)
        try:
            if os.name == "nt":
                explorer = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "explorer.exe"
                subprocess.Popen(f'"{explorer}" /select,"{path}"', executable=str(explorer))
            else:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
        except OSError:
            self.statusBar().showMessage("无法在资源管理器中定位文件。", 5000)

    def _load_library_thumbnail(
        self, file: FileRecord, stop: Callable[[], bool]
    ) -> _PreviewPayload | None:
        if stop():
            return None
        try:
            data = self.library.image_snapshot(file)
            if stop():
                return None
            return _PreviewPayload(file=file, image=_decode_qimage(data), compact_image=True)
        except (FileAccessError, OSError):
            return None

    def _show_library_thumbnail(self, payload: _PreviewPayload | None) -> None:
        if payload is None or payload.image is None or self.pages.currentIndex() != 0:
            return
        selected = self.library_page.selected_file()
        if selected is not None and selected.id == payload.file.id:
            self.detail_placeholder.hide()
            self.image_preview.show_image(payload.image, compact=True)

    def _load_passage_preview(
        self, passage: Passage, quote: str, stop: Callable[[], bool]
    ) -> _PreviewPayload | None:
        if stop():
            return None
        verified, data = self.library.preview_snapshot(passage.chunk_id, passage.file.version)
        if stop():
            return None
        if verified.file.extension == ".pdf":
            return _PreviewPayload(file=verified.file, passage=verified, pdf_data=data, quote=quote)
        if verified.file.extension in IMAGE_EXTENSIONS:
            image = _decode_qimage(data) if data is not None else None
            return _PreviewPayload(file=verified.file, passage=verified, image=image, quote=quote)
        return _PreviewPayload(file=verified.file, passage=verified, quote=quote)

    def _load_file_preview(self, file_id: int, stop: Callable[[], bool]) -> _PreviewPayload | None:
        if stop():
            return None
        passage, file, data = self.library.preview_file_snapshot(file_id)
        if stop():
            return None
        if file.extension == ".pdf":
            return _PreviewPayload(file=file, passage=passage, pdf_data=data)
        if file.extension in IMAGE_EXTENSIONS:
            image = _decode_qimage(data) if data is not None else None
            return _PreviewPayload(file=file, passage=passage, image=image)
        return _PreviewPayload(file=file, passage=passage)

    def _apply_preview_highlights(
        self, text: str, quote_start: int, quote_end: int, *, highlight_terms: bool
    ) -> None:
        document = self.preview.document()
        maximum = max(0, document.characterCount() - 1)
        selections: list[QTextEdit.ExtraSelection] = []
        if quote_end > quote_start:
            passage_fmt = QTextCharFormat()
            passage_fmt.setBackground(QColor("#e9f1e5"))
            passage_cursor = QTextCursor(document)
            passage_cursor.setPosition(min(quote_start, maximum))
            passage_cursor.setPosition(min(quote_end, maximum), QTextCursor.MoveMode.KeepAnchor)
            selection = QTextEdit.ExtraSelection()
            selection.cursor = passage_cursor
            selection.format = passage_fmt
            selections.append(selection)
        pattern = self.search_page.result_delegate.term if highlight_terms else None
        if pattern is not None and text:
            fmt = QTextCharFormat()
            fmt.setBackground(QColor("#f7db86"))
            fmt.setForeground(QColor("#16221b"))
            normalized = text.replace("\r\n", "\n").replace("\r", "\n")
            for index, match in enumerate(pattern.finditer(normalized)):
                if index >= 200:
                    break
                start = len(normalized[: match.start()].encode("utf-16-le")) // 2
                end = len(normalized[: match.end()].encode("utf-16-le")) // 2
                cursor = QTextCursor(document)
                cursor.setPosition(min(start, maximum))
                cursor.setPosition(min(end, maximum), QTextCursor.MoveMode.KeepAnchor)
                selection = QTextEdit.ExtraSelection()
                selection.cursor = cursor
                selection.format = fmt
                selections.append(selection)
        self.preview.setExtraSelections(selections)

    def _show_preview_payload(self, payload: _PreviewPayload | None, page: int) -> None:
        if payload is None or self.pages.currentIndex() != page:
            return
        passage = payload.passage
        file = payload.file
        self.detail_placeholder.hide()
        self.detail_value.hide()
        self.tags_button.hide()
        if payload.pdf_data is None:
            self.pdf.clear_document()
        self.image_preview.reset()
        self.preview.setExtraSelections([])
        self.preview.clear()
        self.preview.hide()

        if passage is None:
            if payload.image is not None:
                details = f"{file.name} · {file_origin(file)}"
                if file.image_labels:
                    details += f"\n画面标签：{file.image_labels}"
                self.detail_hint.setText(details)
                self.detail_title.hide()
                self.detail_hint.hide()
                self.image_preview.show_image(payload.image, compact=False, caption=details)
                return
            self.detail_title.setText("文件详情")
            self.detail_title.show()
            self._display_file(file)
            return

        is_ocr = passage.location.endswith(OCR_LOCATION_SUFFIX)
        self.detail_title.setText("OCR 识别文本" if is_ocr else "原文预览")
        self.detail_title.show()
        details = f"{passage.file.name}\n{passage.location} · {file_origin(passage.file)}"
        if passage.file.image_labels:
            details += f"\n画面标签：{passage.file.image_labels}"
        self.detail_hint.setText(details)
        self.detail_hint.show()

        self.preview.setPlainText(passage.section_text)
        quote = payload.quote
        offset = passage.text.find(quote) if quote else -1
        start = passage.start + offset if offset >= 0 else passage.start
        end = start + len(quote) if offset >= 0 else passage.end

        def position(index: int) -> int:
            prefix = passage.section_text[:index].replace("\r\n", "\n").replace("\r", "\n")
            return len(prefix.encode("utf-16-le")) // 2

        quote_start = position(start)
        quote_end = position(end)
        cursor = self.preview.textCursor()
        maximum = self.preview.document().characterCount() - 1
        cursor.setPosition(min(quote_start, maximum))
        self.preview.setTextCursor(cursor)
        self._apply_preview_highlights(
            passage.section_text, quote_start, quote_end, highlight_terms=page == 1
        )
        self.preview.show()
        self.preview.ensureCursorVisible()

        if payload.image is not None:
            self.detail_title.hide()
            self.detail_hint.hide()
            caption = f"{passage.file.name} · {passage.location} · {file_origin(passage.file)}"
            if passage.file.image_labels:
                caption += f"\n画面标签：{passage.file.image_labels}"
            self.image_preview.show_image(payload.image, compact=False, caption=caption)
            return

        if payload.pdf_data is not None:
            parts = passage.location.removesuffix(OCR_LOCATION_SUFFIX).split()
            terms = (
                ()
                if is_ocr
                else highlight_terms(self.search_page.query.text().strip()[:MAX_QUERY_CHARS])
            )
            if (
                len(parts) == 3
                and parts[1].isdigit()
                and self.pdf.open_page(payload.pdf_data, int(parts[1]), terms)
            ):
                self.detail_title.hide()
                self.detail_hint.hide()
                self.pdf.setToolTip(passage.file.name)
                self.preview.hide()

    def _show_pdf_page_count(self, count: int) -> None:
        if self.pages.currentWidget() is self.search_page:
            item = self.search_page.results.currentItem()
            if item is not None:
                item.setData(PAGE_COUNT_ROLE, count)

    def _pdf_failed(self):
        self.pdf.reset()
        self.detail_title.show()
        self.detail_hint.show()
        self.preview.show()
        self.statusBar().showMessage("此页无法渲染，已显示对应的索引文本。", 6000)
