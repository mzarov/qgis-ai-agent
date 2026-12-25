from collections.abc import Sequence

from qgis.core import QgsProject

from ai_agent.core.llm.turns import ToolCall
from ai_agent.qgis_tools.common.layers import pinned_ids, target_reference
from ai_agent.qgis_tools.project.tree import find_layer

REMOVE_TOOL = "remove_layer"
# Queued beside a removal, none of these puts another result in its place.
TIDY_TOOLS = frozenset({REMOVE_TOOL, "remove_join", "reorder_layers", "configure_layer"})
LAST_RESULT = (
    "'{name}' is the only layer of this task left in the project, so it is the user's result: keep it. "
    "If it is wrong, queue the corrected layer first, then remove this one."
)


class TaskLayers:
    def __init__(self) -> None:
        self._before: frozenset[str] = frozenset()

    def begin(self) -> None:
        self._before = _layer_ids()

    def keep_last(self, call: ToolCall, pending: Sequence[ToolCall]) -> None:
        if call.name != REMOVE_TOOL or any(queued.name not in TIDY_TOOLS for queued in pending):
            return
        layer = find_layer(target_reference(call.arguments))
        going = {str(layer.id())}
        for queued in pending:
            if queued.name == REMOVE_TOOL:
                going.update(pinned_ids(queued.arguments))
        made = _layer_ids() - self._before
        if str(layer.id()) in made and made <= going:
            raise ValueError(LAST_RESULT.format(name=layer.name()))


def _layer_ids() -> frozenset[str]:
    return frozenset(str(identifier) for identifier in QgsProject.instance().mapLayers())
