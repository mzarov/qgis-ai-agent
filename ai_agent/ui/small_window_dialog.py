from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ai_agent.core.llm.context_window import WORKABLE_WINDOW_LABEL
from ai_agent.i18n import tr
from ai_agent.ui import failure_card, style
from ai_agent.ui import settings_fields as fields

PLUGIN_NAME = "AI Agent"
WIDTH = 480
MARGINS = (20, 20, 20, 16)
TITLE_SCALE = 1.15
TITLE = tr("The context window is too small")
BODY = tr(
    "This model works with {0} tokens, and the agent needs {1} or more. With less, the model does not see "
    "its instructions and tools, and its answers are wrong."
)
ADVICE = tr("Raise the context length on the model's server first. In Ollama: Settings → Context length.")


class SmallWindowDialog(QDialog):
    def __init__(self, parent: QWidget, tokens: int):
        super().__init__(parent)
        style.apply_palette(self)
        palette = self.palette()
        self.setWindowTitle(PLUGIN_NAME)
        column = QVBoxLayout(self)
        column.setContentsMargins(*MARGINS)
        column.setSpacing(18)
        top = QHBoxLayout()
        top.setSpacing(14)
        column.addLayout(top)
        top.addWidget(failure_card.tile("alert", style.warning(palette), palette), 0, Qt.AlignmentFlag.AlignTop)
        words = QVBoxLayout()
        words.setSpacing(8)
        top.addLayout(words, 1)
        lines = ((TITLE, style.text), (BODY.format(tokens, WORKABLE_WINDOW_LABEL), style.text), (ADVICE, style.muted))
        for text, colour in lines:
            label = QLabel(text)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            style.scale_font(label, TITLE_SCALE if text == TITLE else 1.0, bold=text == TITLE)
            style.ink(label, colour(palette))
            words.addWidget(label)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addStretch(1)
        column.addLayout(buttons)
        self.save = QPushButton(tr("Save anyway"))
        self.save.setStyleSheet(fields.plain_button(palette))
        self.save.setAutoDefault(False)
        self.save.clicked.connect(self.accept)
        buttons.addWidget(self.save)
        self.back = QPushButton(tr("Back to settings"))
        self.back.setStyleSheet(fields.accent_button(palette))
        self.back.setDefault(True)
        self.back.clicked.connect(self.reject)
        buttons.addWidget(self.back)
        # Wrapped labels ask for a narrow, tall window by themselves.
        self.setFixedSize(WIDTH, column.totalHeightForWidth(WIDTH))


def confirm_small_window(parent: QWidget, tokens: int) -> bool:
    dialog = SmallWindowDialog(parent, tokens)
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()
