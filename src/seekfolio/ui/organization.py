"""Dialog for reviewing and editing a file's tags."""

from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLineEdit, QVBoxLayout, QWidget

from seekfolio.storage import FileRecord
from seekfolio.ui.pages import _actions, button, label


class TagDialog(QDialog):
    def __init__(
        self, parent: QWidget, file: FileRecord, tags: tuple[str, ...], suggestions: tuple[str, ...]
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("编辑标签")
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        layout.addWidget(label(file.name, "SectionTitle", wrap=True))
        layout.addWidget(label("多个标签用逗号分隔。", "Hint"))
        self.editor = QLineEdit("，".join(tags))
        self.editor.setAccessibleName("文件标签")
        layout.addWidget(self.editor)

        choices = []
        for tag in suggestions:
            action = button(f"+ {tag}", "SuggestedTag")
            action.setAccessibleName(f"添加建议标签 {tag}")
            action.setAutoDefault(False)
            action.clicked.connect(lambda _checked=False, tag=tag: self._add_suggestion(tag))
            choices.append(action)
        if choices:
            layout.addWidget(label("根据格式和文件名建议", "Hint"))
            layout.addLayout(_actions(*choices))

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def tags(self) -> list[str]:
        return [part.strip() for part in self.editor.text().replace("，", ",").split(",")]

    def _add_suggestion(self, tag: str) -> None:
        tags = [value for value in self.tags() if value]
        if tag.casefold() not in {value.casefold() for value in tags}:
            self.editor.setText("，".join([*tags, tag]))
        self.editor.setFocus()
