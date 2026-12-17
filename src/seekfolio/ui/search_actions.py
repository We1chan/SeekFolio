"""Desktop search, document tools and cancellation of obsolete requests."""

from dataclasses import replace
from threading import Event

from PySide6.QtWidgets import QInputDialog

from seekfolio.qa import RemoteSettings
from seekfolio.ui.jobs import Task


class SearchActions:
    def _answer_mode_changed(self):
        self._conversation = None
        if self._active_query and self._active_ask:
            self._cancel_search(True)

    def _office_preview(self):
        from seekfolio.office_preview import SUPPORTED, convert

        file = self._result_file()
        if file is None or file.extension not in SUPPORTED:
            self.statusBar().showMessage("请先选择 DOCX、XLSX 或 PPTX 文件。", 4000)
            return
        self._reset_detail(release_pdf=False)
        self.detail_hint.setText("正在用本机 Office 转换只读副本…")

        def show(data):
            selected = self._result_file()
            if self.pages.currentIndex() != 1 or not selected or selected.id != file.id:
                return
            self.detail_placeholder.hide()
            self.detail_title.hide()
            self.detail_hint.hide()
            self.pdf.open_page(data, 1, self.search_page.query.text().strip())
            self.pdf.setToolTip("Office 版式副本，页码仅供阅读，引用仍使用原文位置。")

        self._start_preview(lambda stop: None if stop() else convert(self.library, file), show)

    def _study(self, title):
        page = self.search_page
        if not page.file_ids:
            file = self._result_file()
            if file:
                page.set_file_scope((file.id,), file.name, refresh=False)
        if (
            not page.file_ids
            or len(page.file_ids) > 8
            or ("对比" in title and len(page.file_ids) < 2)
        ):
            self.statusBar().showMessage(
                "请先通过筛选指定 1 至 8 份文件，对比需要至少 2 份。", 5000
            )
            return
        prompt = f"根据所选资料整理{title}，每个要点注明来源。"
        page.query.setText(prompt)
        self._search(True, study=prompt)

    def _follow(self):
        if not self._conversation:
            self.statusBar().showMessage("请先在当前范围完成一次问答。", 3500)
            return
        text, ok = QInputDialog.getText(self, "继续追问", "保留当前范围和最近三个问题")
        if ok and text.strip():
            self.search_page.query.setText(text)
            self._search(True, follow=True)

    def _show_evidence(self, request, answer):
        if request == self._search_id and self._active_query and not self.closing:
            self._display_result(answer, partial=True)

    def _cancel_search(self, notify=False):
        self._search_id += 1
        self._pending_search = None
        self._display_result = None
        self._active_query = ""
        for task in self.search_tasks:
            task.interrupt()
        self.search_page.cancel.hide()
        self.cancel_search.setEnabled(False)
        if notify:
            message = self._cancel_notice or "已取消检索或问答。"
            note = self.search_page.note
            previous = note.text() if note.text().startswith("上一轮结果") else ""
            note.setText(f"{previous}\n{message}" if previous else message)
            self.statusBar().showMessage(message, 8000)

    def _launch_search(self):
        # A new query may run while an interrupted request winds down.
        if self._pending_search is None or len(self.search_tasks) >= 2 or self.closing:
            return
        operation, completed, cancel_event = self._pending_search
        self._pending_search = None
        task = Task(self, operation, completed, cancel_event)
        task.request_id = self._search_id
        self.search_tasks.add(task)
        if not self._busy_states:
            self._set_search_busy(True)
        task.finished.connect(self._search_done)
        task.start()

    def _search_done(self):
        task = self.sender()
        task.wait()
        self.search_tasks.discard(task)
        if not self.closing and task.request_id == self._search_id:
            self._active_query = ""
            self._display_result = None
            self.search_page.cancel.hide()
            self.cancel_search.setEnabled(False)
            self.statusBar().clearMessage()
            self.settings_page.model_status.setText(self.search.semantic.status)
            if task.error:
                self.search_page.note.setText(task.error)
            elif task.result is not None:
                task.completed(task.result)
        task.deleteLater()
        if self.closing:
            self.close()
            return
        self._launch_search()
        if not self.search_tasks:
            self._set_search_busy(False)
            self.cancel_search.hide()
            self.statusBar().setVisible(bool(self.statusBar().currentMessage()))
            self._start_catalog_task()

    def _search_scope_changed(self) -> None:
        page = self.search_page
        self._conversation = None
        if self._active_query:
            if self._active_ask:
                self._cancel_search(True)
            else:
                self._search(False, query=self._active_query)
        elif page.last_search is not None:
            self._search(False, query=page.last_search.query)

    def _search(
        self,
        ask: bool,
        *,
        query: str | None = None,
        limit=30,
        study=None,
        follow=False,
        within_file=False,
    ) -> None:
        if self.closing:
            return
        page = self.search_page
        if self.task is not None:
            self.statusBar().showMessage("当前操作尚未结束，请先取消或等待完成。", 5000)
            return
        input_at_start = page.query.text().strip()
        query = (input_at_start if query is None else query).strip()
        if not query:
            page.query.setFocus()
            return
        self._cancel_search()
        selected = page.results.currentRow() if limit > 30 else 0
        scroll = page.results.verticalScrollBar().value() if limit > 30 else 0
        mode, scope = page.filters()
        sort = page.sort.currentIndex()
        message = "正在核对证据…" if ask else "正在检索…"
        if page.last_search is not None or page.results.count() or page.answer.toPlainText():
            self._mark_previous_search()
        else:
            page.note.setText(message)
        page.cancel.show()
        self.cancel_search.setEnabled(True)
        self.cancel_search.show()
        self.statusBar().showMessage(message)
        self._active_query = query
        self._active_ask = ask
        remote = self.remote if self.settings_page.remote.isChecked() else None
        if self.settings_page.local.isChecked():
            remote = RemoteSettings.local()
        self._cancel_notice = (
            "已取消等待，已发送的远程请求可能仍在处理。"
            if ask and remote and self.settings_page.remote.isChecked()
            else ""
        )
        request = self._search_id
        cancel_event = Event()

        def evidence(result):
            self.evidence_ready.emit(request, result)

        wait = self.monitor is None
        if not ask:
            self.tools.record("recent", self.tools.entry(query))
            self._conversation = None
        history = ()
        if follow and self._conversation and self._conversation[0] == scope:
            history = self._conversation[1]

        def run(stop):
            if stop():
                return None
            if ask:
                if study:
                    return self.questions.study(
                        study, scope, remote, stop, evidence, cancel_event=cancel_event
                    )
                return self.questions.ask(
                    query,
                    mode,
                    scope,
                    remote,
                    stop,
                    wait_for_vectors=wait,
                    on_evidence=evidence,
                    history=history,
                    cancel_event=cancel_event,
                )
            if within_file:
                return self.search.find_in_file(query, scope, limit + 1, stop)
            return self.search.find(
                query,
                mode,
                scope,
                limit=limit + 1,
                sort=sort,
                cancelled=stop,
                wait_for_vectors=wait,
            )

        def show(result, *, partial=False):
            if page.query.text().strip() != input_at_start or page.filters() != (mode, scope):
                if not partial:
                    self.statusBar().showMessage("检索条件已改变，请重新检索。", 5000)
                    if page.note.text() == message:
                        page.note.setText("检索条件已改变，请重新检索。")
                return
            if self.pages.currentWidget() is page:
                self._reset_detail()
            self._displayed_search_context = (query, mode, scope)
            if ask:
                if not partial:
                    self._conversation = (scope, (*history, query[:400])[-3:])
                page.show_answer(result)
            else:
                page.shown_limit = limit
                page.show_search(
                    replace(result, hits=result.hits[:limit], has_more=len(result.hits) > limit),
                    query,
                    scope,
                    selected=selected,
                )
                if scroll:
                    page.results.verticalScrollBar().setValue(scroll)

        self._display_result = show
        self._pending_search = (run, show, cancel_event)
        self._launch_search()
