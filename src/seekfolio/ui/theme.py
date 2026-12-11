"""桌面工作区的配色、字体层级和应用图标。"""

from PySide6.QtCore import QLineF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionComboBox,
    QStyleOptionViewItem,
    QStylePainter,
)

WINDOW_STYLE = """
QWidget#Shell { background: #f7f5f1; color: #1c3026; }
QFrame#Sidebar { background: #153728; }
QToolButton#CaptionButton { background: transparent; border: none; }
QToolButton#CaptionButton:focus { background: #e0e8dc; }
QToolButton#CaptionButton[captionHover="true"] { background: #e4e9e0; }
QToolButton#CaptionClose { background: transparent; border: none; }
QToolButton#CaptionClose:focus { background: #ebddd9; }
QToolButton#CaptionClose[captionHover="true"] { background: #edc1b9; }
QLabel#Brand { color: #fbfbf2; font-family: Georgia; font-size: 25px; font-weight: 600; }
QListWidget#Navigation {
    background: #153728;
    color: #d4e1d8;
    border: none;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 14px;
}
QLabel#PageTitle {
    color: #133b2c;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 24px;
    font-weight: 700;
}
QLabel#Hint {
    color: #5a6a60;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 12.5px;
}
QFrame#Card {
    background: #ffffff;
    border: 1px solid #d9dfd4;
    border-radius: 12px;
}
QLabel#SectionTitle {
    color: #1c3026;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 15px;
    font-weight: 700;
}
QLabel#Value { color: #182f43; font-size: 13px; }
QPushButton[action="true"] {
    color: #1c382c;
    background: #ffffff;
    border: 1px solid #ccd3c7;
    border-radius: 7px;
    padding: 6px 12px;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 13px;
}
QPushButton[action="true"]:hover { background: #f2f5f0; border-color: #4f8569; }
QPushButton[primary="true"]:enabled {
    background: #193f30;
    color: #ffffff;
    border: 1px solid #193f30;
    border-radius: 7px;
    padding: 6px 14px;
    font-weight: 600;
}
QPushButton[primary="true"]:enabled:hover { background: #235440; border-color: #235440; }
QPushButton[action="true"]:disabled {
    color: #7a8b82;
    background: #eef1ec;
    border-color: #dadfd6;
}
QLineEdit, QComboBox, QPlainTextEdit, QListWidget[results="true"] {
    background: #ffffff;
    color: #1c3026;
    border: 1px solid #cdd4c8;
    border-radius: 7px;
    padding: 6px 9px;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 13px;
    selection-background-color: #dce9d5;
    selection-color: #123c36;
}
QLineEdit:focus, QComboBox:focus, QListWidget[results="true"]:focus { border-color: #36785c; }
QComboBox { padding-right: 24px; }
QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 20px;
    border: none;
}
QListWidget[results="true"]::item { padding: 7px 8px; border-bottom: 1px solid #eef1ec; }
QListWidget[results="true"]::item:hover { background: #eff4ed; }
QListWidget[results="true"]::item:selected { background: #dce7d6; color: #123c36; }
QWidget#SearchWorkspace, QFrame#SearchHeader, QFrame#SearchDetail {
    background: #f7f5f1;
}
QFrame#SearchHeader QLabel#PageTitle {
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-weight: 700;
    font-size: 26px;
    color: #123627;
}
QFrame#SearchHeader { border-bottom: 1px solid #dcded6; }
QFrame#SearchField {
    background: #ffffff;
    border: 1.5px solid #2b5441;
    border-radius: 8px;
    min-height: 40px;
}
QLineEdit#SearchQuery, QLineEdit#SearchQuery:focus {
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 15px;
    color: #151c17;
    background: transparent;
    border: none;
    padding: 0;
    min-height: 32px;
}
QToolButton#ClearSearch {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 5px;
}
QToolButton#ClearSearch:hover, QToolButton#ClearSearch:focus {
    background: #eef1ea;
    border-color: #b4c0b3;
}
QPushButton#FindContent {
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 14px;
    font-weight: 600;
    min-width: 84px;
    min-height: 40px;
    padding: 0 16px;
    background: #153728;
    border: 1px solid #153728;
    border-radius: 8px;
}
QPushButton#FindContent:hover:enabled { background: #24513d; border-color: #24513d; }
QPushButton#FindContent:disabled { background: #dce0d6; border-color: #dce0d6; }
QPushButton#SearchModeMenu {
    padding: 4px 8px;
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 13px;
    color: #46564c;
}
QPushButton#SearchModeMenu::menu-indicator { image: none; width: 0; }
QPushButton#SearchModeMenu:hover, QPushButton#SearchModeMenu:focus {
    background: #eaece5;
    border-color: #c5cec2;
}
QPushButton#ModeChoice {
    min-width: 62px;
    min-height: 28px;
    padding: 0 10px;
    border-radius: 7px;
    background: #ffffff;
    border: 1px solid #c6cec3;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 13px;
    color: #24332a;
}
QPushButton#ModeChoice:hover { background: #edf1ea; border-color: #8fa392; }
QPushButton#ModeChoice:checked {
    background: #1f4d36;
    border-color: #1f4d36;
    color: #ffffff;
    font-weight: 600;
}
QPushButton#ModeChoice:focus { border-color: #4c8669; }
QPushButton#ToolbarPill {
    min-height: 28px;
    padding: 0 11px;
    border-radius: 7px;
    background: #ffffff;
    border: 1px solid #c6cec3;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 13px;
    color: #20372b;
}
QPushButton#ToolbarPill:hover { background: #edf1ea; border-color: #8fa392; }
QPushButton#ToolbarPill:checked {
    background: #e2ecde;
    border-color: #4e7d62;
    color: #163c2b;
    font-weight: 600;
}
QSplitter#SearchSplit::handle { background: #d8dbd2; }
QWidget#ResultPanel { background: #f8f7f3; }
QFrame#ResultHeader, QWidget#ReaderToolbar { border-bottom: 1px solid #e0e2da; }
QLabel#ResultCount, QComboBox#ResultSort {
    font-family: "Microsoft YaHei UI", "Segoe UI";
    color: #3b4b41;
    font-size: 13px;
}
QComboBox#ResultSort {
    background: transparent;
    border: 1px solid transparent;
    padding: 4px 21px 4px 6px;
}
QComboBox#ResultSort:hover, QComboBox#ResultSort:focus {
    background: #eef0e9;
    border-color: #b7c2b4;
}
QComboBox#ResultSort::down-arrow, QComboBox#ReaderPage::down-arrow { image: none; width: 0; }
QComboBox#ReaderPage {
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 13px;
    border: 1px solid #bcc5b8;
    border-radius: 6px;
    background: #ffffff;
    padding: 3px 20px 3px 10px;
    min-width: 56px;
}
QPushButton#ReaderTool {
    padding: 0;
    min-width: 30px;
    min-height: 30px;
    border: 1px solid transparent;
    background: transparent;
    border-radius: 6px;
}
QPushButton#ReaderTool:hover:enabled, QPushButton#ReaderTool:focus {
    background: #e7ece2;
    border-color: #b3c0b0;
}
QPushButton#ImageFit {
    padding: 3px 9px;
    min-height: 28px;
    border: 1px solid transparent;
    background: transparent;
    border-radius: 6px;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 12.5px;
    color: #24392d;
}
QPushButton#ImageFit:hover:enabled, QPushButton#ImageFit:focus {
    background: #e7ece2;
    border-color: #b3c0b0;
}
QScrollArea#PaperView { background: #f3f2ec; border: none; }
QWidget#PaperSurface { background: #f3f2ec; }
QLabel#RenderedPaper { background: #ffffff; }
QFrame#AskFooter { border-top: 1px solid #dcdfd6; background: #f7f5f1; }
QPushButton#AskFile {
    min-width: 210px;
    min-height: 36px;
    padding: 0 16px;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 13.5px;
    font-weight: 600;
    color: #194331;
    background: #ffffff;
    border: 1px solid #30684d;
    border-radius: 8px;
}
QPushButton#AskFile:hover:enabled { background: #e8f0e4; }
QPushButton#AskFile:disabled { color: #7a8a80; background: #f1f2ee; border-color: #c4cdc3; }
QPlainTextEdit#SourcePreview {
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 14px;
    padding: 14px 18px;
    background: #fcfbf8;
    border: none;
    border-top: 1px solid #e4e6df;
    border-radius: 0;
    selection-background-color: #dce9d5;
    selection-color: #16221b;
}
QTextBrowser#AnswerText {
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 13.5px;
    padding: 10px 12px;
    background: #ffffff;
    color: #1c3026;
    border: 1px solid #d4dcd0;
    border-radius: 8px;
}
QFrame#ScopeBanner {
    background: #e9f0e4;
    border: 1px solid #c5d5be;
    border-radius: 7px;
}
QLabel#ScopeLabel {
    color: #194331;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 12.5px;
    font-weight: 600;
}
QPushButton#ClearScope, QPushButton#BackToSearch {
    padding: 3px 9px;
    min-height: 24px;
    border-radius: 6px;
    background: #ffffff;
    border: 1px solid #b5c6b0;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 12px;
    color: #194331;
}
QPushButton#ClearScope:hover, QPushButton#BackToSearch:hover {
    background: #dce8d6;
    border-color: #6c9778;
}
QListWidget#SearchResults { background: #f8f7f3; border: none; padding: 4px 2px; }
#OrganizationTabs QTabBar::tab {
    background: #f3f2eb;
    color: #475b4d;
    border-bottom: 2px solid #d6dbd0;
    padding: 6px 14px;
    font-family: "Microsoft YaHei UI", "Segoe UI";
    font-size: 13px;
}
#OrganizationTabs QTabBar::tab:selected {
    background: #eaf0e4;
    color: #193f30;
    border-bottom-color: #426b4b;
    font-weight: 600;
}
QScrollBar:vertical {
    background: transparent;
    width: 9px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background: #c7cfc3;
    border-radius: 4px;
    min-height: 28px;
}
QScrollBar::handle:vertical:hover { background: #9fae9c; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal {
    background: transparent;
    height: 9px;
    margin: 2px;
}
QScrollBar::handle:horizontal {
    background: #c7cfc3;
    border-radius: 4px;
    min-width: 28px;
}
QScrollBar::handle:horizontal:hover { background: #9fae9c; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
"""


def application_icon() -> QIcon:
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    for points, color in (
        (((7, 54), (18, 17), (54, 5)), "#dfead4"),
        (((7, 54), (42, 40), (54, 5)), "#a9c5a8"),
        (((7, 54), (42, 40), (48, 54)), "#f3f1dd"),
    ):
        fold = QPainterPath()
        fold.moveTo(*points[0])
        for point in points[1:]:
            fold.lineTo(*point)
        fold.closeSubpath()
        painter.fillPath(fold, QColor(color))
    painter.end()
    return QIcon(pixmap)


def line_icon(name: str, color: str = "#151b17") -> QIcon:
    pixmap = QPixmap(72, 72)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.scale(3, 3)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(
        QColor(color),
        1.55,
        Qt.PenStyle.SolidLine,
        Qt.PenCapStyle.RoundCap,
        Qt.PenJoinStyle.RoundJoin,
    )
    painter.setPen(pen)
    path = QPainterPath()

    def stroke(*points):
        path.moveTo(*points[0])
        for point in points[1:]:
            path.lineTo(*point)

    if name == "search":
        painter.drawEllipse(QRectF(2, 2, 15.5, 15.5))
        stroke((15, 15), (21.5, 21.5))
    elif name == "caption_minimize":
        stroke((5, 12), (19, 12))
    elif name == "caption_maximize":
        painter.drawRoundedRect(QRectF(5, 5, 14, 14), 0.7, 0.7)
    elif name == "caption_restore":
        stroke((8, 5), (19, 5), (19, 16), (16, 16))
        painter.drawRoundedRect(QRectF(5, 8, 11, 11), 0.7, 0.7)
    elif name in ("close", "caption_close"):
        stroke((6, 6), (18, 18))
        stroke((18, 6), (6, 18))
    elif name == "folder":
        stroke(
            (2, 19),
            (2, 5),
            (3, 4),
            (9, 4),
            (12, 7),
            (21, 7),
            (22, 8),
            (22, 19),
            (21, 20),
            (3, 20),
            (2, 19),
        )
    elif name == "layers":
        stroke((2, 7.5), (12, 2.3), (22, 7.5), (12, 12.7), (2, 7.5))
        stroke((2, 12), (12, 17.2), (22, 12))
        stroke((2, 16.5), (12, 21.7), (22, 16.5))
    elif name == "settings":
        for y, knob in ((6, 9), (12, 15), (18, 11)):
            stroke((3, y), (knob - 2.2, y))
            stroke((knob + 2.2, y), (21, y))
            painter.drawEllipse(QRectF(knob - 2.2, y - 2.2, 4.4, 4.4))
    elif name == "book":
        stroke(
            (12, 6),
            (9, 4),
            (4, 4),
            (2, 5),
            (2, 20),
            (5, 19),
            (9, 19),
            (12, 21),
            (15, 19),
            (19, 19),
            (22, 20),
            (22, 5),
            (20, 4),
            (15, 4),
            (12, 6),
            (12, 21),
        )
    elif name == "previous":
        stroke((14.5, 5), (8.5, 12), (14.5, 19))
    elif name == "next":
        stroke((9.5, 5), (15.5, 12), (9.5, 19))
    elif name == "down":
        stroke((4, 9), (12, 16), (20, 9))
    elif name in ("zoom_out", "zoom_in"):
        painter.drawEllipse(QRectF(2, 2, 15.5, 15.5))
        stroke((15.2, 15.2), (21.5, 21.5))
        painter.drawLine(QLineF(6, 9.75, 13.5, 9.75))
        if name == "zoom_in":
            painter.drawLine(QLineF(9.75, 6, 9.75, 13.5))
    elif name == "fullscreen":
        stroke((3, 8), (3, 3), (8, 3))
        stroke((16, 3), (21, 3), (21, 8))
        stroke((21, 16), (21, 21), (16, 21))
        stroke((8, 21), (3, 21), (3, 16))
    elif name == "bubble":
        path.moveTo(4, 17)
        path.cubicTo(-1, 11, 4, 3, 12, 3)
        path.cubicTo(26, 3, 26, 20, 12, 20)
        path.lineTo(8, 19.5)
        path.lineTo(3, 22)
        path.closeSubpath()
    painter.drawPath(path)
    painter.end()
    return QIcon(pixmap)


class NavigationDelegate(QStyledItemDelegate):
    """Paint the sidebar rows while keeping native list selection and navigation."""

    def paint(self, painter, option, index):
        row = QStyleOptionViewItem(option)
        self.initStyleOption(row, index)
        selected = bool(row.state & QStyle.StateFlag.State_Selected)
        hovered = bool(row.state & QStyle.StateFlag.State_MouseOver)
        keyboard_focus = (
            row.state & QStyle.StateFlag.State_HasFocus
            and row.widget is not None
            and row.widget.window().testAttribute(Qt.WidgetAttribute.WA_KeyboardFocusChange)
        )

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        bounds = QRectF(row.rect).adjusted(0.5, 0.5, -0.5, -0.5)
        if selected or hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#2c553f" if selected else "#234632"))
            painter.drawRoundedRect(bounds, 7, 7)
        if selected:
            painter.setBrush(QColor("#b5d6ad"))
            marker = QRectF(bounds.left() + 4, bounds.center().y() - 8, 2.5, 16)
            painter.drawRoundedRect(marker, 1.25, 1.25)
        if keyboard_focus:
            painter.setPen(QPen(QColor("#b5d6ad"), 1, Qt.PenStyle.DashLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(bounds.adjusted(1.5, 1.5, -1.5, -1.5), 6, 6)

        icon_size = row.decorationSize
        icon_x = row.rect.left() + 17
        icon_y = row.rect.top() + (row.rect.height() - icon_size.height()) // 2
        row.icon.paint(painter, QRect(icon_x, icon_y, icon_size.width(), icon_size.height()))
        font = QFont(row.font)
        if selected:
            font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        painter.setPen(QColor("#f5f8f1" if selected else "#d4e1d8"))
        label_rect = row.rect.adjusted(48, 0, -12, 0)
        text = QFontMetrics(font).elidedText(
            row.text, Qt.TextElideMode.ElideRight, label_rect.width()
        )
        painter.drawText(
            label_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text
        )
        painter.restore()


class ChevronComboBox(QComboBox):
    def __init__(self):
        super().__init__()
        self.chevron = line_icon("down")

    def paintEvent(self, event):
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        option.currentText = ""
        painter = QStylePainter(self)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option)
        painter.setPen(self.palette().windowText().color())
        painter.drawText(
            self.rect().adjusted(6, 0, -24, 0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            self.currentText(),
        )
        self.chevron.paint(painter, QRect(self.width() - 20, (self.height() - 16) // 2, 16, 16))
        painter.end()
