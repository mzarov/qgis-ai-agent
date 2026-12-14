from typing import Any

from qgis.PyQt.QtCore import QObject, pyqtSignal
from qgis.PyQt.QtWidgets import QLineEdit, QVBoxLayout, QWidget

from ai_agent.config import search
from ai_agent.i18n import tr
from ai_agent.ui import settings_fields as fields
from ai_agent.ui.choice_tiles import ChoiceTile, TileGrid

TITLE = tr("Web search")
LEAD = tr("Where the agent looks things up on the internet, as when you ask for a projection's code.")
SERVICE = tr("Service")
PARAMETERS = tr("Parameters")
KEY = tr("API key")
KEY_NOTE = tr("From serper.dev. Kept in the QGIS authentication database.")
KEY_REQUIRED = tr("Enter the Serper key, or choose the built-in search.")
CHOICES = (
    (search.SEARCH_BUILT_IN, tr("Built in"), tr("DuckDuckGo, then Wikipedia. No key, but it often finds nothing")),
    (search.SEARCH_SERPER, "Serper", tr("Google results, with your own key; the first searches are free")),
)
TILE_WIDTH = 180
MAX_COLUMNS = 3


class SearchSettings(QObject):
    changed = pyqtSignal()

    def __init__(self, palette: Any):
        super().__init__()
        self._provider = search.get_provider()
        holder, column = fields.page(TITLE, LEAD, palette)
        fields.section(column, SERVICE, palette)
        column.addSpacing(fields.WIDE_GAP)
        self.tiles = TileGrid(
            [ChoiceTile(key, title, note, palette) for key, title, note in CHOICES], TILE_WIDTH, MAX_COLUMNS
        )
        self.tiles.chosen.connect(self._choose)
        column.addWidget(self.tiles)
        self.key_edit = QLineEdit(search.get_key())
        self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_edit.textEdited.connect(lambda _text: self.changed.emit())
        self._parameters = QWidget()
        parameters = QVBoxLayout(self._parameters)
        parameters.setContentsMargins(0, 0, 0, 0)
        parameters.setSpacing(0)
        fields.section(parameters, PARAMETERS, palette)
        parameters.addWidget(fields.row(KEY, self.key_edit, KEY_NOTE, palette))
        column.addSpacing(fields.SECTION_GAP)
        column.addWidget(self._parameters)
        column.addStretch(1)
        self._show(self._provider)
        self.widget: QWidget = holder

    def save(self) -> None:
        key = self.key_edit.text().strip()
        if self._provider == search.SEARCH_SERPER and not key:
            raise ValueError(KEY_REQUIRED)
        search.set_key(key)
        search.set_provider(self._provider)

    def _choose(self, provider: str) -> None:
        if provider == self._provider:
            return
        self._provider = provider
        self._show(provider)
        self.changed.emit()

    def _show(self, provider: str) -> None:
        self.tiles.select(provider)
        self._parameters.setVisible(provider == search.SEARCH_SERPER)
