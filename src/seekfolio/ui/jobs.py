"""Worker shared by desktop actions. Results are applied on the GUI thread."""

import logging
from collections.abc import Callable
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
    ) -> None:
        super().__init__(parent)
        self.operation = operation
        self.completed = completed
        self.result = None
        self.error = ""

    def run(self) -> None:
        try:
            self.result = self.operation(self.isInterruptionRequested)
        except FileAccessError as error:
            self.error = str(error)
        except Exception:
            logging.getLogger(__name__).exception("SeekFolio background task failed")
            self.error = "任务未完成。请检查资料库路径和本地存储，再重试。"
