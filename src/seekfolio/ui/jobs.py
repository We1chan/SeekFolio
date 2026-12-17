"""Worker shared by desktop actions. Results are applied on the GUI thread."""

import logging
from collections.abc import Callable
from threading import Event
from typing import Any

from PySide6.QtCore import QThread
from PySide6.QtWidgets import QWidget

from seekfolio.library import FileAccessError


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
