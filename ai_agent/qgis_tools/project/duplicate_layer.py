from typing import Any

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.common import params
from ai_agent.qgis_tools.common.layers import bind_layer_reference, layer_reference, target_reference
from ai_agent.qgis_tools.project.layer_source import MEMORY, apply_filter, checked_filter, counts
from ai_agent.qgis_tools.project.tree import (
    find_layer,
    follow_in_drawing_order,
    layer_names,
    parent_of,
    project,
    tree_node,
)

SHARED_NOTE = (
    "Both layers read the same data: an edit in one shows in the other. "
    "For separate data use export_layer to a new file."
)


class DuplicateLayerTool(BaseTool):
    name = "duplicate_layer"
    description = (
        "Copy a layer inside the project with its styling, labels and filter, to show the same data in another way. "
        "The copy lands right above the original and reads the same source."
    )
    skill = "project"
    safety = SAFETY_WRITE
    egress = EGRESS_METADATA
    external_effect = False
    network_access = False
    constraints = ["A layer with this name must exist in the project"]
    examples = ["Make a copy of the roads layer", "Duplicate the schools as 'Large schools' with only the large ones"]
    params_schema = [
        params.layer_name(),
        {
            "name": "new_name",
            "type": "string",
            "description": "Name of the copy. Made from the original's name when omitted.",
            "required": False,
        },
        {
            "name": "filter",
            "type": "string",
            "description": 'Show only the matching features in the copy, e.g. "places" > 1000. '
            "An empty string shows the whole layer; without it the copy keeps the original's filter.",
            "required": False,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = find_layer(target_reference(params))
        tree_node(layer)
        _copy_name(params, layer)
        prepared = bind_layer_reference(params, layer)
        if params.get("filter") is not None:
            prepared["filter"] = checked_filter(layer, str(params["filter"]).strip())
        return prepared

    def summarize_call(self, params: dict[str, Any]) -> str:
        layer_name = (params.get("layer_name") or "").strip()
        new_name = (params.get("new_name") or "").strip()
        summary = tr("Copying layer '{0}'.").format(layer_name)
        if new_name:
            summary = tr("Copying layer '{0}' as '{1}'.").format(layer_name, new_name)
        if params.get("filter"):
            summary += " " + tr("The copy shows only {0}.").format(params["filter"])
        return summary

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = find_layer(target_reference(params))
        node = tree_node(layer)
        copy = layer.clone()
        copy.setName(_copy_name(params, layer))
        if params.get("filter") is not None:
            apply_filter(copy, checked_filter(layer, str(params["filter"]).strip()))
        project().addMapLayer(copy, False)
        parent = parent_of(node)
        placed = parent.insertLayer(list(parent.children()).index(node), copy)
        placed.setItemVisibilityChecked(node.itemVisibilityChecked())
        follow_in_drawing_order(placed)
        result = {**layer_reference(copy), "copy_of": layer.name()}
        if params.get("filter") is not None:
            result.update(counts(copy))
        if layer.providerType() != MEMORY:
            result["note"] = SHARED_NOTE
        return result

    def confirm_applied(self, params: dict[str, Any], payload: dict[str, Any]) -> bool | None:
        copy = project().mapLayer(str(payload.get("layer_id") or ""))
        if copy is None or not copy.isValid() or copy.name() != payload.get("layer_name"):
            return False
        return params.get("filter") is None or copy.subsetString() == params["filter"]


def _copy_name(params: dict[str, Any], layer: Any) -> str:
    wanted, original, taken = str(params.get("new_name") or "").strip(), layer.name(), layer_names()
    if wanted:
        if wanted in taken:
            raise ValueError(f"A layer named '{wanted}' is already in the project — pick another name.")
        return wanted
    number = 2
    while f"{original} {number}" in taken:
        number += 1
    return f"{original} {number}"
