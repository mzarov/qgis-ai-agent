from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QFontDatabase
from qgis.PyQt.QtWidgets import QDialog, QDialogButtonBox, QLabel, QMessageBox, QPlainTextEdit, QVBoxLayout, QWidget

from ai_agent.core.llm.context_window import WORKABLE_WINDOW_LABEL
from ai_agent.core.orchestrator.notices import REWIND_BOTH, REWIND_CONVERSATION, REWIND_PROJECT
from ai_agent.core.orchestrator.planning import CodeDetails
from ai_agent.i18n import tr

REWIND_PROPERTY = "rewindChoice"


def confirm_destructive(parent: QWidget, lines: list[str], details: str = "") -> bool:
    if isinstance(details, CodeDetails) and details.strip():
        return _confirm_code(parent, lines, details)
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(tr("Destructive steps"))
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(destructive_confirmation_text(lines, details))
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
    box.setDefaultButton(QMessageBox.StandardButton.No)
    # Our own words: the standard Yes/No stay English when QGIS ships no Qt translation.
    box.button(QMessageBox.StandardButton.Yes).setText(tr("Apply"))
    box.button(QMessageBox.StandardButton.No).setText(tr("Cancel"))
    return box.exec() == QMessageBox.StandardButton.Yes


def choose_rewind(parent: QWidget, project_available: bool) -> str | None:
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle(tr("Rewind to before this message?"))
    box.setTextFormat(Qt.TextFormat.PlainText)
    if project_available:
        box.setText(
            tr(
                "The conversation can go back to before this message, and the project to how it was "
                "before its changes. Edits written into data sources are not undone."
            )
        )
    else:
        box.setText(
            tr(
                "The conversation can go back to before this message. The project cannot: no snapshot "
                "from that point is kept in this QGIS session."
            )
        )
    options = [(tr("Conversation only"), REWIND_CONVERSATION)]
    if project_available:
        options = [(tr("Conversation and project"), REWIND_BOTH), *options, (tr("Project only"), REWIND_PROJECT)]
    for text, key in options:
        # The answer rides on the button: clickedButton() may hand back a different Python wrapper.
        box.addButton(text, QMessageBox.ButtonRole.AcceptRole).setProperty(REWIND_PROPERTY, key)
    # A button of our own: the standard Cancel stays English when QGIS ships no Qt translation.
    box.addButton(tr("Cancel"), QMessageBox.ButtonRole.RejectRole)
    box.exec()
    clicked = box.clickedButton()
    chosen = clicked.property(REWIND_PROPERTY) if clicked is not None else None
    return str(chosen) if chosen else None


def confirm_delete_conversation(parent: QWidget, title: str) -> bool:
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(tr("Delete the conversation?"))
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(tr("“{0}” will be deleted for good: it cannot be restored.").format(title))
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
    box.setDefaultButton(QMessageBox.StandardButton.No)
    box.button(QMessageBox.StandardButton.Yes).setText(tr("Delete"))
    return box.exec() == QMessageBox.StandardButton.Yes


def confirm_small_window(parent: QWidget, tokens: int) -> bool:
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(tr("The context window is too small"))
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(
        tr(
            "This model runs with a context window of {0} tokens. The agent needs {1} or more: with less, the model "
            "does not see its instructions and tools, and its answers are wrong.\n\n"
            "Raise the context length on the model's server first (in Ollama: Settings → Context length).\n\n"
            "Save this connection anyway?"
        ).format(tokens, WORKABLE_WINDOW_LABEL)
    )
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
    box.setDefaultButton(QMessageBox.StandardButton.No)
    box.button(QMessageBox.StandardButton.Yes).setText(tr("Save anyway"))
    box.button(QMessageBox.StandardButton.No).setText(tr("Cancel"))
    return box.exec() == QMessageBox.StandardButton.Yes


def confirm_data_sharing(parent: QWidget, endpoint: str) -> bool:
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle(tr("Share project data?"))
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(
        tr(
            "Send the request to {0}?\n\n"
            "The provider receives your prompt and everything the agent reads to answer it: layer and "
            "field names, feature values, extents, layer sources and rendered map images. For data that "
            "must stay on this computer, use a local model server."
        ).format(endpoint)
    )
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
    box.setDefaultButton(QMessageBox.StandardButton.Yes)
    return box.exec() == QMessageBox.StandardButton.Yes


def _confirm_code(parent: QWidget, lines: list[str], details: str) -> bool:
    dialog = QDialog(parent)
    dialog.setWindowTitle(tr("Destructive steps"))
    dialog.setMinimumWidth(720)
    column = QVBoxLayout(dialog)
    summary = QLabel(_destructive_steps_text(lines))
    summary.setTextFormat(Qt.TextFormat.PlainText)
    summary.setWordWrap(True)
    column.addWidget(summary)
    code_title = QLabel(tr("\n\nExact code to be executed:\n\n{0}").format("").strip())
    code_title.setTextFormat(Qt.TextFormat.PlainText)
    column.addWidget(code_title)
    code = QPlainTextEdit((details or "").strip())
    code.setReadOnly(True)
    code.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
    code.setMinimumHeight(240)
    column.addWidget(code)
    question = QLabel(tr("\n\nApply them?").strip())
    question.setTextFormat(Qt.TextFormat.PlainText)
    column.addWidget(question)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Yes | QDialogButtonBox.StandardButton.No)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    buttons.button(QDialogButtonBox.StandardButton.No).setDefault(True)
    buttons.button(QDialogButtonBox.StandardButton.Yes).setText(tr("Apply"))
    buttons.button(QDialogButtonBox.StandardButton.No).setText(tr("Cancel"))
    column.addWidget(buttons)
    return dialog.exec() == QDialog.DialogCode.Accepted


def _destructive_steps_text(lines: list[str]) -> str:
    listed = "\n".join(f"• {line}" for line in lines)
    return tr("These steps change or delete data and cannot be undone:\n\n{0}").format(listed)


def destructive_confirmation_text(lines: list[str], details: str = "") -> str:
    message = _destructive_steps_text(lines)
    exact = (details or "").strip()
    if exact and isinstance(details, CodeDetails):
        message += tr("\n\nExact code to be executed:\n\n{0}").format(exact)
    elif exact:
        message += "\n\n" + exact
    return message + tr("\n\nApply them?")
