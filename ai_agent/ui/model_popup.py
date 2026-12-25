from typing import Any

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtWidgets import QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout, QWidget

from ai_agent.i18n import tr
from ai_agent.ui import controls, icons, style
from ai_agent.ui import settings_fields as fields

FIND_MODEL = tr("Find a model")
NOTHING = tr("Nothing found")
MAX_ROWS = 12
MAX_WIDTH = 520
ROW_HEIGHT = 30
ROW_PADDING = 8
ICON = 14
BAR_WIDTH = 10
BAR_GAP = 4
BAR_RADIUS = 3
# The check, its gap, the row's padding and the scroll bar.
ROW_EXTRA = 60
PADDING = 6
CHOOSE_KEYS = (Qt.Key.Key_Return, Qt.Key.Key_Enter)


def matching(names: list[str], typed: str) -> list[str]:
    words = typed.casefold().split()
    found = [name for name in names if all(word in name.casefold() for word in words)]
    return sorted(found, key=lambda name: not name.casefold().startswith(tuple(words)))


class ModelPopup(controls.RoundedFrame):
    chosen = pyqtSignal(str)

    def __init__(self, names: list[str], typed: str, palette: Any, parent: QWidget):
        super().__init__(controls.MENU_RADIUS, parent)
        controls.as_popup(self)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        # Without it the click on the field's arrow that closes the list opens it again.
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay, True)
        self.set_look(style.surface(palette).name(), style.border_strong(palette).name())
        self._names = names
        self._current = typed.strip()
        self._check = icons.drawn("check", style.accent(palette), ICON) or icons.blank(ICON)
        self._blank = icons.blank(ICON)
        column = QVBoxLayout(self)
        column.setContentsMargins(PADDING, PADDING, PADDING, PADDING)
        column.setSpacing(PADDING)
        self.search = QLineEdit()
        self.search.setPlaceholderText(FIND_MODEL)
        self.search.setClearButtonEnabled(True)
        self.search.setStyleSheet(fields.input_style(palette))
        style.field_inks(self.search, palette)
        glass = icons.drawn("search", style.faint(palette), ICON)
        if glass is not None:
            self.search.addAction(glass, QLineEdit.ActionPosition.LeadingPosition)
        column.addWidget(self.search)
        self.list = QListWidget()
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.setUniformItemSizes(True)
        self.list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        # The highlight follows the mouse; a half-shown row under it must not pull the list along.
        self.list.setAutoScroll(False)
        self.list.setMouseTracking(True)
        self.list.setStyleSheet(_list_style(palette))
        self.list.itemEntered.connect(self.list.setCurrentItem)
        self.list.itemClicked.connect(lambda item: self._choose(item.text()))
        column.addWidget(self.list, 1)
        self.empty = controls.small(NOTHING, palette)
        self.empty.setContentsMargins(ROW_PADDING, ROW_PADDING, ROW_PADDING, ROW_PADDING)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignTop)
        column.addWidget(self.empty, 1)
        # A name the list does not hold narrows it; one that finds nothing keeps every choice.
        if self._current not in names and matching(names, self._current):
            self.search.setText(self._current)
            self.search.selectAll()
        self.search.textChanged.connect(self._fill)

    def open_beside(self, anchor: QWidget) -> None:
        longest = max(self.list.fontMetrics().horizontalAdvance(name) for name in self._names)
        self.setFixedWidth(max(anchor.width(), min(MAX_WIDTH, longest + ROW_EXTRA + 2 * PADDING)))
        rows = min(MAX_ROWS, len(self._names))
        self.setFixedHeight(self.search.sizeHint().height() + rows * ROW_HEIGHT + 3 * PADDING)
        corner = controls.beside(anchor, self.height())
        controls.move_on_screen(self, anchor, corner.x(), corner.y())
        self.show()
        self.search.setFocus()
        self._fill(self.search.text())

    def keyPressEvent(self, event: Any) -> None:
        key = event.key()
        page = max(1, self.list.viewport().height() // ROW_HEIGHT - 1)
        steps = {Qt.Key.Key_Up: -1, Qt.Key.Key_Down: 1, Qt.Key.Key_PageUp: -page, Qt.Key.Key_PageDown: page}
        if key in steps:
            self._go_to(self.list.currentRow() + steps[key], QListWidget.ScrollHint.EnsureVisible)
        elif key in CHOOSE_KEYS:
            item = self.list.currentItem()
            if item is not None:
                self._choose(item.text())
        else:
            super().keyPressEvent(event)

    def _fill(self, typed: str) -> None:
        found = matching(self._names, typed)
        metrics = self.list.fontMetrics()
        room = self.width() - ROW_EXTRA - 2 * PADDING
        self.list.clear()
        for name in found:
            item = QListWidgetItem(self._check if name == self._current else self._blank, name)
            if metrics.horizontalAdvance(name) > room:
                item.setToolTip(controls.plain_tip(name))
            self.list.addItem(item)
        self.list.setVisible(bool(found))
        self.empty.setVisible(not found)
        at_current = not typed.strip() and self._current in found
        self._go_to(found.index(self._current) if at_current else 0, QListWidget.ScrollHint.PositionAtCenter)

    def _go_to(self, row: int, hint: Any) -> None:
        self.list.setCurrentRow(max(0, min(row, self.list.count() - 1)))
        self.list.scrollToItem(self.list.currentItem(), hint)

    def _choose(self, name: str) -> None:
        self.close()
        self.chosen.emit(name)


def _list_style(palette: Any) -> str:
    return (
        f"QListWidget {{ background: {style.css_color(style.surface(palette))}; border: none; outline: none;"
        f"color: {style.css_color(style.text(palette))}; }}"
        f"QListWidget::item {{ height: {ROW_HEIGHT}px; padding: 0px {ROW_PADDING}px; border: none;"
        f"border-radius: {controls.MENU_ITEM_RADIUS}px; color: {style.css_color(style.text(palette))}; }}"
        "QListWidget::item:hover { background: transparent; }"
        f"QListWidget::item:selected {{ background: {style.css_color(style.card(palette))}; }}"
        f"QScrollBar:vertical {{ background: transparent; border: none; margin: 0px; width: {BAR_WIDTH}px; }}"
        f"QScrollBar::handle:vertical {{ background: {style.css_color(style.border_strong(palette))};"
        f"border-radius: {BAR_RADIUS}px; min-height: {ROW_HEIGHT}px; margin-left: {BAR_GAP}px; }}"
        "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }"
        "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }"
    )
