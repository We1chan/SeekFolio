"""Qt widgets for browsing, searching and checking index status."""

import html
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, QSize, Qt, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QFontMetrics,
    QPainter,
    QPainterPath,
    QTextCharFormat,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from seekfolio.documents import (
    ARCHIVE_EXTENSIONS,
    DOCUMENT_EXTENSIONS,
    IMAGE_EXTENSIONS,
    PRESENTATION_EXTENSIONS,
    SHEET_EXTENSIONS,
)
from seekfolio.qa import Answer, Citation, RemoteSettings
from seekfolio.search import MAX_QUERY_CHARS, SearchMode, SearchResult
from seekfolio.storage import FileRecord, LocalStore, SearchScope, Source, StorageStatus
from seekfolio.text_index import highlight_pattern, matched_excerpt
from seekfolio.ui.theme import ChevronComboBox, line_icon

ROLE = Qt.ItemDataRole.UserRole
PAGE_COUNT_ROLE = int(ROLE) + 1
STATUS = {
    "pending": "待索引",
    "ready": "已索引",
    "failed": "索引失败",
    "missing": "文件缺失",
    "ocr": "需要 OCR",
    "empty": "无可索引文本",
    "cataloged": "已登记 · 文件信息",
}
MODE = {
    "hybrid": "混合检索",
    "keyword": "关键词检索",
    "semantic": "语义检索",
    "filename": "文件名与路径",
    "visual": "以文搜图",
}
PAGE_SIZE = 200


def label(text: str, role: str, *, wrap: bool = False) -> QLabel:
    widget = QLabel(text)
    widget.setObjectName(role)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(wrap)
    return widget


def button(text: str, name: str = "Action") -> QPushButton:
    widget = QPushButton(text)
    widget.setObjectName(name)
    widget.setProperty("action", True)
    return widget


def file_origin(file: FileRecord) -> str:
    if not file.source_path:
        return "受管副本"
    root = Path(file.source_path)
    return f"关联 · {root.name or root.anchor}"


_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_INLINE_BOLD = re.compile(r"\*\*([^\*\n]+)\*\*")
_ANSWER_CITE = re.compile(r"\[([0-9]+)\]")


def _format_answer_inline(raw: str, citation_count: int) -> str:
    escaped = html.escape(raw)
    escaped = _INLINE_CODE.sub(
        r'<code style="background:#eef2eb;padding:1px 4px;border-radius:3px;">\1</code>',
        escaped,
    )
    escaped = _INLINE_BOLD.sub(r"<b>\1</b>", escaped)

    def link(match: re.Match[str]) -> str:
        number = int(match.group(1))
        if 1 <= number <= citation_count:
            return (
                f'<a href="cite:{number - 1}" '
                'style="color:#154b34;background:#dce9d5;text-decoration:none;'
                f'font-weight:600;padding:0 3px;border-radius:3px;">[{number}]</a>'
            )
        return match.group(0)

    return _ANSWER_CITE.sub(link, escaped)


def _render_answer_html(text: str, citation_count: int) -> str:
    blocks: list[str] = []
    bullets: list[str] = []
    paragraph: list[str] = []

    def flush_paragraph() -> None:
        if paragraph:
            body = "<br>".join(_format_answer_inline(line, citation_count) for line in paragraph)
            blocks.append(f'<p style="margin:0 0 6px 0;line-height:1.55;">{body}</p>')
            paragraph.clear()

    def flush_bullets() -> None:
        if bullets:
            items = "".join(
                f'<li style="margin:2px 0;line-height:1.5;">'
                f"{_format_answer_inline(item, citation_count)}</li>"
                for item in bullets
            )
            blocks.append(f'<ul style="margin:0 0 6px 0;padding-left:18px;">{items}</ul>')
            bullets.clear()

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            flush_paragraph()
            flush_bullets()
            continue
        if stripped.startswith("#"):
            hashes = len(stripped) - len(stripped.lstrip("#"))
            heading = stripped[hashes:].strip()
            if 1 <= hashes <= 6 and heading:
                flush_paragraph()
                flush_bullets()
                blocks.append(
                    '<p style="margin:4px 0 4px 0;font-weight:600;color:#143a2a;">'
                    f"{_format_answer_inline(heading, citation_count)}</p>"
                )
                continue
        if len(stripped) > 2 and stripped[:2] in {"- ", "* ", "• "}:
            flush_paragraph()
            bullets.append(stripped[2:].strip())
            continue
        flush_bullets()
        paragraph.append(stripped)
    flush_paragraph()
    flush_bullets()
    return "".join(blocks)


def _list(name: str, accessible_name: str) -> QListWidget:
    widget = QListWidget()
    widget.setObjectName(name)
    widget.setProperty("results", True)
    widget.setAccessibleName(accessible_name)
    widget.setWordWrap(True)
    widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    return widget


def _add_item(widget: QListWidget, text: str, data: object) -> QListWidgetItem:
    item = QListWidgetItem(text)
    item.setData(ROLE, data)
    widget.addItem(item)
    return item


def _actions(*buttons: QPushButton) -> QHBoxLayout:
    layout = QHBoxLayout()
    layout.setSpacing(8)
    for control in buttons:
        layout.addWidget(control)
    layout.addStretch()
    return layout


class LibraryPage(QWidget):
    def __init__(self) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self.import_button = button("导入文件", "ImportFiles")
        self.import_button.setProperty("primary", True)
        self.link_button = button("关联目录", "LinkDirectory")
        self.common_button = button("接入常用位置", "CommonLocations")
        self.refresh_button = button("刷新索引", "RefreshIndex")
        layout.addLayout(
            _actions(self.common_button, self.link_button, self.import_button, self.refresh_button)
        )
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("按文件名或路径筛选")
        self.filter.setAccessibleName("筛选文件库")
        self.filter.setClearButtonEnabled(True)
        layout.addWidget(self.filter)
        self.summary = label("", "Hint", wrap=True)
        layout.addWidget(self.summary)
        self.files = _list("LibraryFiles", "资料库文件")
        layout.addWidget(self.files, 1)
        self.preview_button = button("预览原文", "PreviewFile")
        self.locate_button = button("定位文件", "LocateFile")
        self.retry_button = button("重试索引", "RetryIndex")
        self.previous = button("上一页")
        self.next = button("下一页")
        layout.addLayout(
            _actions(
                self.preview_button, self.locate_button, self.retry_button, self.previous, self.next
            )
        )
        self.files.currentItemChanged.connect(self._update_actions)
        self._update_actions()

    def selected_file(self) -> FileRecord | None:
        item = self.files.currentItem()
        return item.data(ROLE) if item is not None else None

    def show_files(self, records: list[FileRecord], counts: tuple[int, int], offset: int) -> None:
        selected = self.selected_file()
        visible = records[:PAGE_SIZE]
        if self.files.count() != len(visible) or any(
            self.files.item(i).data(ROLE) != file for i, file in enumerate(visible)
        ):
            self.files.clear()
            for file in visible:
                item = _add_item(
                    self.files, f"{file.name}\n{file_origin(file)} · {STATUS[file.status]}", file
                )
                if selected is not None and file.id == selected.id:
                    self.files.setCurrentItem(item)
        total, indexed = counts
        summary = f"共 {total:,} 条记录 · {indexed:,} 个已处理"
        if visible:
            summary += f" · 显示第 {offset + 1:,}–{offset + len(visible):,} 个"
        elif self.filter.text().strip():
            summary = "没有匹配的文件。"
        elif not total:
            summary = "接入常用位置或关联目录后，文件会陆续出现在这里。"
        self.summary.setText(summary)
        self.previous.setEnabled(offset > 0)
        self.next.setEnabled(len(records) > PAGE_SIZE)

    def _update_actions(self) -> None:
        selected = self.selected_file()
        self.preview_button.setEnabled(
            selected is not None and selected.status in {"ready", "cataloged"}
        )
        self.locate_button.setEnabled(selected is not None and selected.status != "missing")
        self.retry_button.setEnabled(selected is not None and selected.status != "ready")


class ResultDelegate(QStyledItemDelegate):
    """Draw the same accessible item text as a file heading, location and excerpt."""

    _BADGE_COLORS = {
        "PDF": "#b8372e",
        "DOCX": "#2b65b8",
        "DOCM": "#2b65b8",
        "DOC": "#2b65b8",
        "PPTX": "#cf6d21",
        "PPTM": "#cf6d21",
        "PPT": "#cf6d21",
        "XLSX": "#237847",
        "XLS": "#237847",
        "XLSM": "#237847",
        "XLSB": "#237847",
        "PNG": "#7a4ea3",
        "JPG": "#7a4ea3",
        "JPEG": "#7a4ea3",
        "WEBP": "#7a4ea3",
        "BMP": "#7a4ea3",
        "ZIP": "#6d5b47",
        "7Z": "#6d5b47",
        "RAR": "#6d5b47",
        "TAR": "#6d5b47",
        "TGZ": "#6d5b47",
        "EXE": "#4b5f70",
    }

    def __init__(self, parent):
        super().__init__(parent)
        self.term: re.Pattern[str] | None = None

    def set_query(self, query: str, *, segment: bool = True) -> None:
        self.term = highlight_pattern(query, segment=segment)

    def sizeHint(self, option, index):
        return QSize(220, 128)

    def paint(self, painter, option, index):
        name, info, *excerpt = index.data().split("\n", 2)
        entry = index.data(ROLE)
        file = entry if isinstance(entry, FileRecord) else entry.passage.file
        ext = file.extension.lstrip(".").upper()
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(option.rect.topLeft())
        card = QRectF(2, 4, option.rect.width() - 4, option.rect.height() - 8)
        if selected or hovered:
            painter.setPen(QColor("#b8ccb2") if selected else Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#dce7d6" if selected else "#eeefe9"))
            painter.drawRoundedRect(card, 8, 8)
        else:
            painter.setPen(QColor("#e3e5de"))
            painter.drawLine(
                QPointF(14, option.rect.height() - 1),
                QPointF(option.rect.width() - 14, option.rect.height() - 1),
            )

        painter.setClipRect(card)
        painter.translate(16, 16)
        self._file_mark(painter, ext)
        painter.translate(50, 0)
        width = max(40, int(card.width()) - 82)
        self._highlighted_line(
            painter, name, width, 11, 0, "#132019", bold=True, highlight=self.term is not None
        )
        size = (
            None
            if file.size is None
            else (
                f"{file.size / 1024**2:.1f} MB"
                if file.size >= 1024**2
                else f"{file.size / 1024:.1f} KB"
            )
        )
        modified = (
            datetime.fromtimestamp(file.modified_ns / 1e9).strftime("%Y-%m-%d")
            if file.modified_ns
            else None
        )
        count = index.data(PAGE_COUNT_ROLE)
        location = f"共 {count} 页" if count else info.partition(" · ")[0]
        metadata = " · ".join(
            filter(None, (location, size, f"修改于 {modified}" if modified else None))
        )
        self._highlighted_line(painter, metadata, width, 9, 25, "#56655c", highlight=False)
        if excerpt and excerpt[0].strip():
            self._excerpt(painter, excerpt[0].strip(), width)
        painter.restore()

    @classmethod
    def _file_mark(cls, painter, ext):
        color = cls._BADGE_COLORS.get(ext, "#3d6b52")
        path = QPainterPath()
        path.moveTo(6, 3)
        path.lineTo(22, 3)
        path.lineTo(32, 13)
        path.lineTo(32, 34)
        path.lineTo(3, 34)
        path.lineTo(3, 6)
        path.quadTo(3, 3, 6, 3)
        path.closeSubpath()
        path.moveTo(22, 3)
        path.lineTo(22, 13)
        path.lineTo(32, 13)
        painter.setPen(QColor("#5b645c"))
        painter.setBrush(QColor("#fcfbf7"))
        painter.drawPath(path)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(color))
        badge = QRectF(0, 21, 36, 17)
        painter.drawRoundedRect(badge, 4, 4)
        painter.setPen(Qt.GlobalColor.white)
        painter.setFont(QFont("Segoe UI", 7.5, QFont.Weight.Bold))
        painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, ext[:5])

    def _highlight_ranges(self, line: str) -> list[QTextLayout.FormatRange]:
        if self.term is None:
            return []
        formats = []
        for match in self.term.finditer(line):
            mark = QTextLayout.FormatRange()
            mark.start = len(line[: match.start()].encode("utf-16-le")) // 2
            mark.length = len(match[0].encode("utf-16-le")) // 2
            mark.format = QTextCharFormat()
            mark.format.setBackground(QColor("#f7db86"))
            mark.format.setForeground(QColor("#16221b"))
            formats.append(mark)
        return formats

    def _highlighted_line(
        self, painter, text, width, points, y, color, *, bold=False, highlight=False
    ):
        font = QFont(
            "Microsoft YaHei UI",
            points,
            QFont.Weight.DemiBold if bold else QFont.Weight.Normal,
        )
        metrics = QFontMetrics(font)
        elided = metrics.elidedText(text, Qt.TextElideMode.ElideRight, width)
        painter.setPen(QColor(color))
        if highlight and self.term:
            layout = QTextLayout(elided, font)
            if ranges := self._highlight_ranges(elided):
                layout.setFormats(ranges)
            layout.beginLayout()
            line = layout.createLine()
            line.setLineWidth(width)
            layout.endLayout()
            layout.draw(painter, QPointF(0, y))
            return
        painter.setFont(font)
        painter.drawText(QPointF(0, y + metrics.ascent()), elided)

    def _excerpt(self, painter, text, width):
        font = QFont("Microsoft YaHei UI", 9.5)
        metrics = QFontMetrics(font)
        wrapped = QTextLayout(text, font)
        options = QTextOption()
        options.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        wrapped.setTextOption(options)
        wrapped.beginLayout()
        first = wrapped.createLine()
        first.setLineWidth(width)
        length = first.textLength()
        wrapped.endLayout()
        start = text.encode("utf-16-le")
        first_line = start[: length * 2].decode("utf-16-le")
        remainder = start[length * 2 :].decode("utf-16-le").lstrip()
        painter.setPen(QColor("#2c3831"))
        for index, part in enumerate((first_line, remainder)):
            if not part:
                break
            line = metrics.elidedText(part, Qt.TextElideMode.ElideRight, width)
            layout = QTextLayout(line, font)
            if ranges := self._highlight_ranges(line):
                layout.setFormats(ranges)
            layout.beginLayout()
            layout.createLine().setLineWidth(width)
            layout.endLayout()
            layout.draw(painter, QPointF(0, 49 + 21 * index))


@dataclass(frozen=True, slots=True)
class _SearchView:
    result: SearchResult
    query: str
    scope: SearchScope


class SearchPage(QWidget):
    search_requested = Signal(str)
    scope_changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("SearchWorkspace")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        header = QFrame()
        header.setObjectName("SearchHeader")
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(28, 34, 24, 16)
        header_layout.setSpacing(10)
        title_row = QHBoxLayout()
        title_row.addWidget(label("智能检索", "PageTitle"))
        title_row.addStretch()
        self.recent = button("历史与收藏", "SearchHistory")
        self.recent_menu = QMenu(self.recent)
        self.recent.setMenu(self.recent_menu)
        title_row.addWidget(self.recent)
        self.study = button("资料助手", "StudyTools")
        self.study_menu = QMenu(self.study)
        self.study.setMenu(self.study_menu)
        title_row.addWidget(self.study)
        header_layout.addLayout(title_row)
        self.extra = {}
        self.shown_limit = 30

        self.query = QLineEdit()
        self.query.setObjectName("SearchQuery")
        self.query.setAccessibleName("检索词或问题")
        self.query.setPlaceholderText("输入关键词、自然语言问题或文件名")
        field = QFrame()
        field.setObjectName("SearchField")
        field_row = QHBoxLayout(field)
        field_row.setContentsMargins(13, 0, 8, 0)
        field_row.setSpacing(9)
        search_mark = QLabel()
        search_mark.setPixmap(
            line_icon("search", "#4e6257").pixmap(QSize(18, 18), self.devicePixelRatioF())
        )
        field_row.addWidget(search_mark)
        field_row.addWidget(self.query, 1)
        clear = QToolButton()
        clear.setObjectName("ClearSearch")
        clear.setIcon(line_icon("close", "#5c6d63"))
        clear.setIconSize(QSize(18, 18))
        clear.setAccessibleName("清空检索词")
        clear.setToolTip("清空检索词")
        clear.clicked.connect(self.query.clear)
        self.query.textChanged.connect(lambda text: clear.setVisible(bool(text)))
        clear.hide()
        field_row.addWidget(clear)
        self.query.setMaxLength(MAX_QUERY_CHARS)
        self.find_button = button("检索", "FindContent")
        self.find_button.setProperty("primary", True)
        self.find_button.clicked.connect(lambda: self.search_requested.emit(self.query.text()))
        self.query.returnPressed.connect(lambda: self.search_requested.emit(self.query.text()))
        actions = QHBoxLayout()
        actions.setSpacing(10)
        actions.addWidget(field, 1)
        actions.addWidget(self.find_button)
        self.cancel = button("取消", "CancelSearch")
        self.cancel.hide()
        actions.addWidget(self.cancel)

        header_layout.addLayout(actions)

        self.mode = QComboBox(self)
        self.mode.hide()
        self.mode.setAccessibleName("检索模式")
        for key, name in MODE.items():
            self.mode.addItem(name, key)
        self.file_type = QComboBox()
        self.file_type.setAccessibleName("按文件类型筛选")
        self.file_type.addItem("全部类型")
        for title, extensions in (
            ("图片", IMAGE_EXTENSIONS),
            ("文档", DOCUMENT_EXTENSIONS),
            ("表格", SHEET_EXTENSIONS),
            ("PPT", PRESENTATION_EXTENSIONS),
            ("压缩文件", ARCHIVE_EXTENSIONS),
        ):
            self.file_type.addItem(title, extensions)
        self.source = QComboBox()
        self.source.setAccessibleName("按来源筛选")
        self.source.addItem("全部来源", None)
        self.source.addItem("受管副本", "managed")
        self.source.addItem("关联目录", "linked")
        self.scope_button = button("全部文件", "SearchScope")
        self.scope_button.setAccessibleName("选择检索和问答范围")
        self.file_ids: tuple[int, ...] | None = None
        self._scope_hint = ""
        self._saved_search: _SearchView | None = None
        filters = QHBoxLayout()
        filters.setSpacing(8)
        mode_menu = button("检索模式", "SearchModeMenu")
        mode_menu.setAccessibleName("检索模式与更多选项")
        mode_menu.setToolTip("文件名检索、筛选与问答")
        menu = QMenu(mode_menu)
        mode_menu.setMenu(menu)
        filters.addWidget(mode_menu)
        modes = QButtonGroup(self)
        for index, title in enumerate(("混合", "关键词", "语义", "文件名")):
            choice = button(title, "ModeChoice")
            choice.setCheckable(True)
            choice.setChecked(index == 0)
            modes.addButton(choice, index)
            filters.addWidget(choice)
        modes.idClicked.connect(self.mode.setCurrentIndex)
        menu.addAction("以文搜图 · 中文 CLIP", lambda: self.mode.setCurrentIndex(4))
        filename = menu.addAction("文件名与路径")
        filename.setCheckable(True)
        filename.triggered.connect(lambda: self.mode.setCurrentIndex(3))

        def sync_mode(index):
            modes.setExclusive(False)
            for mode in modes.buttons():
                mode.setChecked(modes.id(mode) == index)
            modes.setExclusive(True)
            filename.setChecked(index == 3)
            mode_menu.setText("以文搜图" if index == 4 else "检索模式")

        self.mode.currentIndexChanged.connect(sync_mode)
        filters.addStretch()
        self.ask_action = menu.addAction("问答")
        options = menu.addAction("筛选与范围")
        options.setCheckable(True)
        self.ask_button = button("问答", "ToolbarPill")
        self.ask_button.setAccessibleName("基于当前范围问答")
        self.ask_button.setToolTip("基于检索到的资料生成问答或原文摘录")
        self.ask_button.clicked.connect(self.ask_action.trigger)
        self.filter_button = button("筛选", "ToolbarPill")
        self.filter_button.setCheckable(True)
        self.filter_button.setAccessibleName("展开文件类型、来源与文件范围筛选")
        self.filter_button.toggled.connect(options.setChecked)
        options.toggled.connect(self.filter_button.setChecked)
        filters.addWidget(self.ask_button)
        filters.addWidget(self.filter_button)
        advanced = QWidget()
        advanced_row = QHBoxLayout(advanced)
        advanced_row.setContentsMargins(0, 2, 0, 0)
        advanced_row.setSpacing(8)
        for widget in (self.file_type, self.source, self.scope_button):
            advanced_row.addWidget(widget)
        self.more_filters = button("日期、大小和标签", "MoreFilters")
        self.more_filters.clicked.connect(self.edit_filters)
        advanced_row.addWidget(self.more_filters)
        advanced_row.addStretch()
        options.toggled.connect(advanced.setVisible)
        advanced.hide()
        self.file_type.currentIndexChanged.connect(self._on_scope_changed)
        self.source.currentIndexChanged.connect(self._on_scope_changed)

        self.scope_banner = QFrame()
        self.scope_banner.setObjectName("ScopeBanner")
        banner_row = QHBoxLayout(self.scope_banner)
        banner_row.setContentsMargins(10, 4, 8, 4)
        banner_row.setSpacing(8)
        self.scope_label = label("", "ScopeLabel")
        self.clear_scope_button = button("清除范围", "ClearScope")
        self.clear_scope_button.setAccessibleName("清除检索与问答范围筛选")
        self.clear_scope_button.clicked.connect(self.clear_scope)
        banner_row.addWidget(self.scope_label, 1)
        banner_row.addWidget(self.clear_scope_button)
        self.scope_banner.hide()

        header_layout.addLayout(filters)
        header_layout.addWidget(advanced)
        header_layout.addWidget(self.scope_banner)
        layout.addWidget(header)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setObjectName("SearchSplit")
        self.splitter.setHandleWidth(1)
        self.splitter.setChildrenCollapsible(False)
        layout.addWidget(self.splitter, 1)
        results_panel = QWidget()
        results_panel.setMinimumWidth(285)
        self.splitter.addWidget(results_panel)
        layout = QVBoxLayout(results_panel)
        layout.setContentsMargins(13, 0, 10, 0)
        layout.setSpacing(10)
        results_panel.setObjectName("ResultPanel")
        summary = QFrame()
        summary.setObjectName("ResultHeader")
        self.note = label("输入检索词，查看相关文件。", "ResultCount", wrap=True)
        summary_row = QHBoxLayout(summary)
        summary_row.setContentsMargins(12, 6, 4, 6)
        summary.setMinimumHeight(44)
        summary_row.addWidget(self.note, 1)
        self.back_to_search = button("返回检索结果", "BackToSearch")
        self.back_to_search.setAccessibleName("返回上次检索结果")
        self.back_to_search.clicked.connect(self.restore_saved_search)
        self.back_to_search.hide()
        summary_row.addWidget(self.back_to_search)
        self.sort = ChevronComboBox()
        self.sort.setFixedWidth(120)
        self.sort.setObjectName("ResultSort")
        self.sort.setAccessibleName("检索结果排序")
        self.sort.addItems(["按相关度排序", "按文件名排序", "按修改时间排序"])
        self.last_search: _SearchView | None = None
        self.sort.currentIndexChanged.connect(self._sort_changed)
        self.sort.hide()
        summary_row.addWidget(self.sort)
        layout.addWidget(summary)
        self.answer = QTextBrowser()
        self.answer.setObjectName("AnswerText")
        self.answer.setAccessibleName("问答内容")
        self.answer.setReadOnly(True)
        self.answer.setOpenLinks(False)
        self.answer.setOpenExternalLinks(False)
        self.answer.setMaximumHeight(240)
        self.answer.anchorClicked.connect(self._open_answer_citation)
        self.answer.hide()
        layout.addWidget(self.answer)
        self.results = _list("SearchResults", "检索结果与问答引用")
        self.result_delegate = ResultDelegate(self.results)
        self.results.setItemDelegate(self.result_delegate)
        self.results.setMouseTracking(True)
        self.results.setUniformItemSizes(True)
        self.results.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        layout.addWidget(self.results, 1)
        self.more = button("加载更多", "MoreResults")
        self.more.hide()
        layout.addWidget(self.more)
        self.locate_action = QAction("定位选中文件", self.results)
        self.results.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.results.customContextMenuRequested.connect(self._result_menu)

    def _result_menu(self, position):
        item = self.results.itemAt(position)
        if item is not None:
            self.results.setCurrentItem(item)
            menu = QMenu(self.results)
            menu.addAction(self.locate_action)
            menu.exec(self.results.viewport().mapToGlobal(position))

    def show_sources(self, sources: list[Source]) -> None:
        current = self.source.currentData()
        items = [("全部来源", None), ("受管副本", "managed"), ("关联目录", "linked")]
        items.extend(
            (Path(source.path).name or Path(source.path).anchor, source.id) for source in sources
        )
        if [self.source.itemData(index) for index in range(self.source.count())] == [
            key for _, key in items
        ]:
            return
        with QSignalBlocker(self.source):
            self.source.clear()
            for name, key in items:
                self.source.addItem(name, key)
            self.source.setCurrentIndex(max(0, self.source.findData(current)))
        if self.source.currentData() != current:
            self._on_scope_changed()
        else:
            self.update_scope_banner()

    def filters(self) -> tuple[SearchMode, SearchScope]:
        source = self.source.currentData()
        return self.mode.currentData(), SearchScope(
            source=source if isinstance(source, str) else None,
            file_ids=self.file_ids,
            source_id=source if isinstance(source, int) else None,
            extensions=tuple(self.file_type.currentData() or ()),
            **self.extra,
        )

    def edit_filters(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("日期、大小和标签")
        form = QFormLayout(dialog)
        tag = QLineEdit(self.extra.get("tag", ""))
        tag.setMaxLength(32)
        tag.setPlaceholderText("精确匹配一个手工标签")
        form.addRow("标签", tag)
        inputs = {}
        for key, title in (("min_size", "最小大小"), ("max_size", "最大大小")):
            value = QSpinBox()
            value.setRange(0, 2_000_000_000)
            value.setSpecialValueText("不限")
            value.setSuffix(" KiB")
            value.setValue(self.extra.get(key, 0) // 1024)
            inputs[key] = value
            form.addRow(title, value)
        recent = QComboBox()
        for days in (0, 1, 7, 30, 90, 365):
            recent.addItem(f"最近 {days} 天" if days else "不限", days)
        recent.setCurrentIndex(getattr(self, "_days_index", 0))
        form.addRow("修改时间", recent)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.extra = {k: v.value() * 1024 for k, v in inputs.items() if v.value()}
        if tag.text().strip():
            self.extra["tag"] = tag.text().strip()
        self._days_index = recent.currentIndex()
        if days := recent.currentData():
            self.extra["modified_after"] = int(
                (datetime.now() - timedelta(days=days)).timestamp() * 1e9
            )
        self._on_scope_changed()

    def choose_scope(self, store: LocalStore) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("选择文件范围")
        dialog.resize(460, 360)
        layout = QVBoxLayout(dialog)
        layout.addWidget(label("选择一份或多份文件。留空时使用全部文件。", "Hint", wrap=True))
        query = QLineEdit()
        query.setPlaceholderText("输入文件名以筛选")
        layout.addWidget(query)
        choices = _list("ScopeFiles", "文件范围")
        choices.setSelectionMode(QAbstractItemView.SelectionMode.MultiSelection)
        selected = set(self.file_ids or ())
        hint = label("", "Hint")
        layout.addWidget(hint)

        def update_selection() -> None:
            for index in range(choices.count()):
                item = choices.item(index)
                (selected.add if item.isSelected() else selected.discard)(item.data(ROLE))
            hint.setText(f"已选 {len(selected)} 个 · 最多显示 200 个匹配项")

        def populate() -> None:
            choices.blockSignals(True)
            choices.clear()
            for file in store.files(
                limit=PAGE_SIZE, name=query.text().strip(), status="searchable"
            ):
                item = _add_item(
                    choices, f"{file.name}\n{file_origin(file)} · {file.relative_path}", file.id
                )
                item.setSelected(file.id in selected)
            choices.blockSignals(False)
            hint.setText(f"已选 {len(selected)} 个 · 最多显示 200 个匹配项")

        choices.itemSelectionChanged.connect(update_selection)
        query.textChanged.connect(populate)
        populate()
        layout.addWidget(choices)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("应用")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        clear = buttons.addButton("清空选择", QDialogButtonBox.ButtonRole.ResetRole)

        def clear_selection() -> None:
            selected.clear()
            populate()

        clear.clicked.connect(clear_selection)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.set_file_scope(tuple(sorted(selected)) or None)

    def set_file_scope(
        self, file_ids: tuple[int, ...] | None, label_hint: str = "", *, refresh: bool = True
    ) -> None:
        changed = self.file_ids != (file_ids or None)
        self.file_ids = file_ids or None
        self._scope_hint = label_hint if self.file_ids else ""
        self.scope_button.setText(f"指定 {len(self.file_ids)} 份" if self.file_ids else "全部文件")
        self.update_scope_banner()
        if refresh and changed:
            self.scope_changed.emit()

    def clear_scope(self) -> None:
        self.extra = {}
        self._days_index = 0
        with QSignalBlocker(self.file_type), QSignalBlocker(self.source):
            self.file_type.setCurrentIndex(0)
            self.source.setCurrentIndex(0)
        self.set_file_scope(None, refresh=False)
        self.scope_changed.emit()

    def _on_scope_changed(self) -> None:
        self.update_scope_banner()
        self.scope_changed.emit()

    def update_scope_banner(self) -> None:
        parts = []
        if tag := self.extra.get("tag"):
            parts.append(f"标签：{tag}")
        if value := self.extra.get("min_size"):
            parts.append(f"≥ {value // 1024} KiB")
        if value := self.extra.get("max_size"):
            parts.append(f"≤ {value // 1024} KiB")
        if value := self.extra.get("modified_after"):
            parts.append(datetime.fromtimestamp(value / 1e9).strftime("%Y-%m-%d 起"))
        if self.file_ids:
            if len(self.file_ids) == 1 and self._scope_hint:
                parts.append(f"限定文件：{self._scope_hint}")
            else:
                parts.append(f"限定 {len(self.file_ids)} 份文件")
        if self.file_type.currentIndex() > 0:
            parts.append(f"类型：{self.file_type.currentText()}")
        if self.source.currentData() is not None:
            parts.append(f"来源：{self.source.currentText()}")
        if parts:
            self.scope_label.setText("当前范围 · " + " · ".join(parts))
            self.scope_banner.show()
        else:
            self.scope_label.clear()
            self.scope_banner.hide()

    def _open_answer_citation(self, url: QUrl) -> None:
        target = url.toString()
        if not target.startswith("cite:"):
            return
        try:
            index = int(target.removeprefix("cite:"))
        except ValueError:
            return
        if 0 <= index < self.results.count():
            self.results.setCurrentRow(index)
            self.results.scrollToItem(self.results.item(index))

    def restore_saved_search(self) -> None:
        if self._saved_search is None:
            return
        saved = self._saved_search
        self.query.setText(saved.query)
        if self.filters()[1] == saved.scope:
            self._show_search(saved)
        else:
            self.search_requested.emit(saved.query)

    def _sort_changed(self, index: int) -> None:
        self.sort.setFixedWidth(136 if index == 2 else 120)
        if self.last_search is not None:
            self.search_requested.emit(self.last_search.query)

    def clear_results(self, *, keep_saved_search: bool = False) -> None:
        if keep_saved_search and self.last_search is not None:
            self._saved_search = self.last_search
        elif not keep_saved_search:
            self._saved_search = None
        self.last_search = None
        self.more.hide()
        self.sort.hide()
        self.back_to_search.hide()
        # Removing the current row can select another result and start its preview.
        self.results.setCurrentRow(-1)
        self.results.clear()
        self.answer.clear()
        self.answer.hide()
        self.note.clear()

    def show_search(
        self,
        result: SearchResult,
        query: str | None = None,
        scope: SearchScope | None = None,
        *,
        selected=0,
    ) -> None:
        if query is None:
            query = self.query.text().strip()
        if scope is None:
            scope = self.filters()[1]
        self._show_search(_SearchView(result, query, scope), selected)

    def _show_search(self, view: _SearchView, selected=0) -> None:
        self.clear_results()
        self.last_search = view
        result = view.result
        self.result_delegate.set_query(view.query, segment=result.mode != "filename")
        self.sort.setVisible(
            bool(result.hits) and not result.within_file and result.mode != "visual"
        )
        summary = f"找到 {len(result.hits)} 个相关文件" if result.hits else "未找到匹配文件。"
        self.more.setVisible(result.has_more)
        if result.has_more:
            summary = f"已显示前 {len(result.hits)} 个文件"
        if result.within_file:
            summary = (
                f"已显示 {len(result.hits)} 处匹配的原文片段"
                if result.hits
                else "正文中未找到匹配片段。"
            )
        self.note.setText(" ".join(filter(None, (summary, result.notice))))
        hits = result.hits
        for hit in hits:
            copies = f" · 共 {hit.copies} 份相同内容" if hit.copies > 1 else ""
            if hit.passages:
                passage = hit.passages[0]
                quote = matched_excerpt(passage.text, self.result_delegate.term, max_chars=160)
                self._show_citation(Citation(passage, quote), copies=copies)
            else:
                detail = (
                    f"画面标签：{hit.file.image_labels}"
                    if hit.file.image_labels
                    else hit.file.relative_path
                )
                _add_item(
                    self.results,
                    f"{hit.file.name}{copies}\n{file_origin(hit.file)}\n{detail}",
                    hit.file,
                )

        if self.results.count():
            self.results.setCurrentRow(max(0, min(selected, len(hits) - 1)))

    def show_answer(self, result: Answer) -> None:
        self.clear_results(keep_saved_search=True)
        self.result_delegate.set_query(self.query.text().strip())
        self.back_to_search.setVisible(self._saved_search is not None)
        self.note.setText(result.notice or "选择引用或点击答案中的编号可查看对应原文。")
        if result.text:
            self.answer.setHtml(_render_answer_html(result.text, len(result.citations)))
            self.answer.show()
        for index, citation in enumerate(result.citations, 1):
            self._show_citation(citation, f"[{index}] ")

    def _show_citation(self, citation: Citation, prefix: str = "", *, copies: str = "") -> None:
        passage = citation.passage
        raw_stripped = passage.text.strip()
        quote = citation.quote.strip()
        offset = raw_stripped.find(quote) if quote else 0
        clipped_start = passage.start > 0 or offset > 0
        clipped_end = passage.end < len(passage.section_text.rstrip()) or (
            offset >= 0 and offset + len(quote) < len(raw_stripped)
        )
        excerpt = " ".join(quote.split())
        if len(excerpt) > 150:
            excerpt = excerpt[:150]
            clipped_end = True
        if clipped_start and not excerpt.startswith("…"):
            excerpt = "…" + excerpt
        if clipped_end and not excerpt.endswith("…"):
            excerpt = excerpt + "…"
        _add_item(
            self.results,
            f"{prefix}{passage.file.name}{copies}\n"
            f"{passage.location} · {file_origin(passage.file)}\n{excerpt}",
            citation,
        )


class SettingsPage(QWidget):
    def __init__(self, status: StorageStatus, root: Path, remote: RemoteSettings | None) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        card = QFrame()
        card.setObjectName("Card")
        state = QVBoxLayout(card)
        state.setContentsMargins(16, 14, 16, 14)
        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        self.model_status = label("", "Value", wrap=True)
        self.image_model_status = label("", "Value", wrap=True)
        rows = (
            ("数据库", label(f"结构版本 {status.schema_version}", "Value")),
            ("SQLite FTS5", label("可用" if status.fts5_available else "不可用", "Value")),
            ("语义检索", self.model_status),
            ("画面标签", self.image_model_status),
        )
        for row, (key, value) in enumerate(rows):
            grid.addWidget(label(key, "Hint"), row, 0)
            grid.addWidget(value, row, 1)
        state.addLayout(grid)

        self.remote = QCheckBox("允许远程问答")
        self.remote.setObjectName("EnableRemoteQA")
        self.remote.setEnabled(remote is not None)
        self.local = QCheckBox("本机大模型")
        self.local.setToolTip("仅连接回环地址，默认使用本机 Ollama 的 qwen3:4b。")
        if RemoteSettings.local() is None:
            self.local.setEnabled(False)
            self.local.setToolTip("本机大模型地址无效，请配置本机回环地址。")
        self.local.toggled.connect(
            lambda checked: self.remote.setChecked(False) if checked else None
        )
        self.remote.toggled.connect(
            lambda checked: self.local.setChecked(False) if checked else None
        )
        state.addLayout(_actions(self.remote, self.local))
        state.addWidget(
            label(
                f"允许远程问答后向 {remote.host} 发送问题和相关摘录。"
                if remote
                else "远程问答未配置。本机大模型需先启动本地服务。",
                "Hint",
                wrap=True,
            )
        )
        path = label(str(root), "Hint", wrap=True)
        path.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        state.addWidget(path)
        toggles = QHBoxLayout()
        self.pause = QCheckBox("暂停后台索引")
        self.pause.setObjectName("PauseMonitoring")
        self.startup = QCheckBox("登录 Windows 时启动")
        self.startup.setObjectName("StartWithWindows")
        toggles.addWidget(self.pause)
        toggles.addWidget(self.startup)
        toggles.addStretch()
        state.addLayout(toggles)
        self.legacy_startup_notice = label(
            "检测到旧版 FileMind 登录启动项。请在 Windows 设置的启动应用中关闭旧项，避免重复运行。",
            "Hint",
            wrap=True,
        )
        self.legacy_startup_notice.setObjectName("LegacyStartupNotice")
        self.legacy_startup_notice.hide()
        state.addWidget(self.legacy_startup_notice)
        self.open_button = button("打开数据目录", "OpenData")
        self.open_button.setProperty("primary", True)
        self.exclusions_button = button("管理排除目录", "ManageExcludedDirectories")
        self.models = button("安装模型", "InstallModel")
        self.models_menu = QMenu(self.models)
        self.models.setMenu(self.models_menu)
        state.addLayout(_actions(self.open_button, self.exclusions_button, self.models))
        layout.addWidget(card)

        self.progress = QProgressBar()
        self.progress.setFormat("%p%")
        self.progress.setMaximumHeight(15)
        self.progress_note = label("正在统计任务…", "Hint", wrap=True)
        self._sample = None
        self.task_filter = QComboBox()
        for code, title in (
            ("tasks", "优先处理失败项"),
            ("failed", "失败"),
            ("ocr", "需要 OCR"),
            ("partial", "部分完成"),
            ("pending", "待处理"),
            ("empty", "无正文"),
            ("missing", "已缺失"),
        ):
            self.task_filter.addItem(title, code)
        self.task_prev = button("上一页", "TaskPrev")
        self.task_next = button("下一页", "TaskNext")
        self.task_offset = 0
        layout.addWidget(self.progress_note)
        layout.addWidget(self.progress)
        layout.addLayout(_actions(self.task_filter, self.task_prev, self.task_next))

        self.tasks = _list("IndexTasks", "关联目录和待处理文件")
        layout.addWidget(self.tasks, 1)
        self.unlink_button = button("取消关联", "UnlinkDirectory")
        self.retry_button = button("重试选中任务", "RetryTask")
        layout.addLayout(_actions(self.unlink_button, self.retry_button))
        self.tasks.currentItemChanged.connect(self._update_actions)
        self._update_actions()

    def selected_task(self) -> FileRecord | Source | None:
        item = self.tasks.currentItem()
        return item.data(ROLE) if item is not None else None

    def update_progress(self, counts):
        total = sum(counts.get(s, 0) for s in STATUS if s != "missing")
        pending = counts.get("pending", 0)
        self.progress.setRange(0, max(1, total))
        self.progress.setValue(total - pending)
        rate = ""
        now = monotonic()
        if self._sample is not None:
            before, last = self._sample
            elapsed = now - before
            if elapsed > 0.5 and pending < last and not self.pause.isChecked():
                speed = (last - pending) / elapsed
                rate = f" · {speed:.1f} 份/秒 · 约 {pending / speed / 60:.1f} 分钟"
        self._sample = (now, pending)
        self.progress_note.setText(
            f"待处理 {pending:,} / {total:,} · 失败 {counts.get('failed', 0):,} · 缺失 {counts.get('missing', 0):,} · 待建向量 {counts.get('vectors_pending', 0):,}"
            + rate
        )

    def show_tasks(self, files: list[FileRecord], sources: list[Source]) -> None:
        selected = self.selected_task()
        self.task_prev.setEnabled(self.task_offset > 0)
        self.task_next.setEnabled(len(files) > 100)
        entries = [*sources, *files[:100]]
        if self.tasks.count() == len(entries) and all(
            self.tasks.item(i).data(ROLE) == item for i, item in enumerate(entries)
        ):
            return
        self.tasks.clear()
        scan_state = {
            "excluded": "已排除",
            "ready": "持续跟踪",
            "failed": "扫描不完整",
            "pending": "待扫描",
            "scanning": "正在扫描目录",
            "indexing": "正在补建内容索引",
        }
        for source in sources:
            item = _add_item(self.tasks, f"{source.path}\n{scan_state[source.status]}", source)
            if isinstance(selected, Source) and source.id == selected.id:
                self.tasks.setCurrentItem(item)
        for file in files:
            item = _add_item(
                self.tasks, f"{file.name}\n{STATUS[file.status]} · {file.reason}", file
            )
            if isinstance(selected, FileRecord) and file.id == selected.id:
                self.tasks.setCurrentItem(item)

    def _update_actions(self) -> None:
        selected = self.selected_task()
        self.unlink_button.setEnabled(isinstance(selected, Source))
        self.retry_button.setEnabled(selected is not None)
