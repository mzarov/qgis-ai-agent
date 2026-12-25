from typing import Any

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_FEATURE_VALUES, SAFETY_READ, BaseTool
from ai_agent.qgis_tools.common import params
from ai_agent.qgis_tools.common.extents import layer_extent
from ai_agent.qgis_tools.common.layers import extent_dict
from ai_agent.qgis_tools.project.tree import find_layer


class ZoomToLayerTool(BaseTool):
    name = "zoom_to_layer"
    description = (
        "Show a layer on the map: fit the view to all of it, or to the features a filter picks. "
        "Changes the view only, touches neither the project nor the data."
    )
    skill = "project"
    safety = SAFETY_READ
    external_effect = False
    network_access = False
    egress = EGRESS_FEATURE_VALUES
    constraints = ["A layer with this name must exist in the project"]
    examples = ["Show me the cities layer", "Zoom to the roads", "Show the Sokol district"]
    params_schema = [
        params.layer_name(),
        {
            "name": "filter",
            "type": "string",
            "description": "QGIS expression: show only the matching features, e.g. \"name\" = 'Sokol'",
            "required": False,
        },
    ]

    def summarize_call(self, params: dict[str, Any]) -> str:
        layer_name = (params.get("layer_name") or "").strip()
        if not layer_name:
            return tr("Fitting the map view.")
        if str(params.get("filter") or "").strip():
            return tr("Showing the matching features of layer '{0}'.").format(layer_name)
        return tr("Showing the whole of layer '{0}'.").format(layer_name)

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = find_layer(params.get("layer_name") or "")
        extent = layer_extent(layer, str(params.get("filter") or "").strip())
        if extent is None:
            raise ValueError(f"Layer '{layer.name()}' has no extent — it may be empty.")
        if not _apply_extent(layer, extent):
            raise ValueError("The map is not available: the plugin is running without a QGIS window.")
        return {"layer": layer.name(), "extent": extent_dict(extent)}


def _apply_extent(layer: Any, extent: Any) -> bool:
    try:
        from qgis.utils import iface

        canvas = iface.mapCanvas()
    except Exception:
        return False
    try:
        canvas.setExtent(canvas.mapSettings().layerExtentToOutputExtent(layer, extent))
        canvas.refresh()
    except Exception:
        return False
    return True
