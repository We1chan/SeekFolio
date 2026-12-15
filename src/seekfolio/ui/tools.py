"""Optional desktop shortcuts and local-only recents."""

import ctypes
import json
import sys
from ctypes import wintypes
from dataclasses import asdict

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QDialog, QInputDialog, QLabel, QLineEdit, QVBoxLayout

from seekfolio.storage import SearchScope

HISTORY_KEY = "local_recents_v1"
_HOTKEY = 0x5312
_KEYS = {
    "关闭": (0, 0),
    "Alt + Space": (1, 32),
    "Ctrl + Alt + F": (3, 70),
    "Ctrl + Shift + Space": (6, 32),
}


class DesktopTools:
    def __init__(self, window):
        self.window = window
        self.page = window.search_page
        self.active = False
        self.data = json.loads(window.store.get_preference(HISTORY_KEY) or "{}")
        self.page.recent_menu.aboutToShow.connect(self.populate)
        self.quick = QDialog(window, Qt.WindowType.Tool)
        self.quick.setWindowTitle("SeekFolio · 快速搜索")
        layout = QVBoxLayout(self.quick)
        self.field = QLineEdit()
        self.field.setPlaceholderText("输入关键词或文件名，回车查看结果")
        self.field.setMaxLength(1500)
        self.field.setMinimumWidth(456)
        layout.addWidget(self.field)
        layout.addWidget(QLabel("Enter  搜索全部资料    ·    Esc  关闭"))
        self.field.returnPressed.connect(self.submit)
        self.shortcut = QShortcut(QKeySequence("Ctrl+K"), window, activated=self.open)
        self.find = QShortcut(QKeySequence("Ctrl+F"), window, activated=self.find_text)
        self.precise = self.page.study_menu.addAction("启用 BGE 精排")
        self.precise.setCheckable(True)
        self.precise.setEnabled(window.search.reranker.installed())
        self.precise.setChecked(
            self.precise.isEnabled() and window.store.get_preference("rerank") == "1"
        )
        window.search.use_reranker = self.precise.isChecked()
        self.precise.toggled.connect(self._rerank)
        self.page.study_menu.addAction("在当前文件中查找  Ctrl+F", self.find_text)
        self.page.study_menu.addAction("快速搜索  Ctrl+K", self.open)
        self.page.study_menu.addAction("设置全局快捷键…", self.configure)
        self.key = window.store.get_preference("hotkey") or "关闭"
        self.register(self.key)

    def _rerank(self, enabled):
        self.window.search.use_reranker = enabled
        self.window.save_preference("rerank", "1" if enabled else "0")
        if self.page.last_search:
            self.window._search(False, query=self.page.last_search.query)

    def find_text(self):
        w = self.window
        file = w.library_page.selected_file() if w.pages.currentIndex() == 0 else w._result_file()
        if file is None:
            w.statusBar().showMessage("先选择一份有正文的文件。", 3500)
            return
        text, ok = QInputDialog.getText(w, "查找原文", file.name)
        if not (ok and text.strip()):
            return
        w.navigation.setCurrentRow(1)
        page = self.page
        page.set_file_scope((file.id,), file.name, refresh=False)
        page.query.setText(text.strip())
        page.mode.setCurrentIndex(page.mode.findData("keyword"))
        self.window._search(False, within_file=True)

    def configure(self):
        options = list(_KEYS)
        key, ok = QInputDialog.getItem(
            self.window, "全局快捷键", "呼出快速搜索", options, options.index(self.key), False
        )
        if ok and key != self.key:
            old = self.key
            self.release()
            if self.register(key):
                self.window.save_preference("hotkey", key)
                self.key = key
            else:
                self.register(old)
                self.window.statusBar().showMessage("系统未能注册快捷键，请检查是否被占用。", 5000)

    def register(self, key):
        if key == "关闭":
            return True
        if sys.platform != "win32" or key not in _KEYS:
            return False
        mods, code = _KEYS[key]
        self.active = bool(
            ctypes.windll.user32.RegisterHotKey(
                wintypes.HWND(int(self.window.winId())), _HOTKEY, mods | 0x4000, code
            )
        )
        return self.active

    def release(self):
        if self.active:
            ctypes.windll.user32.UnregisterHotKey(wintypes.HWND(int(self.window.winId())), _HOTKEY)
            self.active = False

    def handle(self, addr):
        if self.active:
            msg = wintypes.MSG.from_address(addr)
            if msg.message == 0x312 and msg.wParam == _HOTKEY:
                self.open()
                return True
        return False

    def open(self):
        self.quick.show()
        self.quick.raise_()
        self.quick.activateWindow()
        self.field.setFocus()
        self.field.selectAll()

    def submit(self):
        if not self.field.text().strip():
            return
        self.quick.hide()
        self.window.reveal()
        self.window.navigation.setCurrentRow(1)
        self.restore({"query": self.field.text().strip(), "mode": "hybrid"})

    def save(self):
        self.window.save_preference(HISTORY_KEY, json.dumps(self.data, ensure_ascii=False))

    def record(self, key, entry):
        rows = self.data.setdefault(key, [])
        if entry in rows:
            rows.remove(entry)
        rows.insert(0, entry)
        del rows[30:]
        self.save()

    def entry(self, query):
        mode, scope = self.page.filters()
        return {
            "query": query,
            "mode": mode,
            "filter": self.page.file_type.currentIndex(),
            "days": getattr(self.page, "_days_index", 0),
            "scope": json.loads(json.dumps(asdict(scope))),
        }

    def restore(self, entry):
        p = self.page
        scope = dict(entry.get("scope", {}))
        for attr in ("extensions", "file_ids"):
            if scope.get(attr) is not None:
                scope[attr] = tuple(scope[attr])
        scope = SearchScope(**scope)
        origin = scope.source_id or scope.source
        i = p.source.findData(origin) if origin is not None else 0
        if i < 0:
            self.window.statusBar().showMessage("原检索来源已取消关联。", 4000)
            return
        from PySide6.QtCore import QSignalBlocker

        with QSignalBlocker(p.file_type), QSignalBlocker(p.source):
            p.file_type.setCurrentIndex(entry.get("filter", 0))
            p.source.setCurrentIndex(i)
        p._days_index = entry.get("days", 0)
        p.extra = {
            k: v
            for k, v in asdict(scope).items()
            if k in {"tag", "min_size", "max_size", "modified_after", "modified_before"} and v
        }
        p.set_file_scope(scope.file_ids, refresh=False)
        p.mode.setCurrentIndex(max(0, p.mode.findData(entry["mode"])))
        p.query.setText(entry["query"])
        self.window._search(False)

    def populate(self):
        menu = self.page.recent_menu
        menu.clear()
        p = self.page
        entry = self.entry(p.query.text().strip())
        saved = entry in self.data.get("stars", [])
        action = menu.addAction("取消收藏" if saved else "收藏当前检索条件")
        action.setEnabled(bool(entry["query"]))

        def toggle():
            if saved:
                self.data["stars"].remove(entry)
                self.save()
            else:
                self.record("stars", entry)

        action.triggered.connect(toggle)
        for key, title in (("stars", "收藏"), ("recent", "最近检索"), ("opened", "最近预览")):
            sub = menu.addMenu(title)
            items = self.data.get(key, [])
            sub.setEnabled(bool(items))
            for item in items:
                text = item["query"].replace("&", "&&")[:72]
                sub.addAction(text, lambda checked=False, x=item: self.restore(x))
        menu.addAction("清除历史和最近预览", self.clear)

    def clear(self):
        self.data = {"stars": self.data.get("stars", [])}
        self.save()
