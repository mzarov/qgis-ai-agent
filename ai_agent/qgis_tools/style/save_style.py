import os
from typing import Any

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.common import params
from ai_agent.qgis_tools.common.layers import (
    bind_layer_reference,
    find_layer_by_name,
    layer_reference,
    target_reference,
)
from ai_agent.qgis_tools.common.paths import check_overwrite, output_path, output_safety
from ai_agent.qgis_tools.style.style_file import SUFFIX


class SaveStyleTool(BaseTool):
    name = "save_style"
    description = "Save the styling of a layer, vector or raster, to a QGIS style file (.qml) for use elsewhere."
    skill = "style"
    safety = SAFETY_WRITE
    egress = EGRESS_METADATA
    network_access = False
    external_effect = True
    constraints = ["The target folder must exist", "An existing target is never replaced unless overwrite=true"]
    examples = ["Save the style of the districts to /maps/districts.qml"]
    params_schema = [
        params.layer_name(),
        {"name": "path", "type": "string", "description": f"Target file path ending in {SUFFIX}", "required": True},
        {
            "name": "overwrite",
            "type": "boolean",
            "description": "Replace an existing target file. Requires an additional destructive confirmation.",
            "required": False,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        prepared = bind_layer_reference(params, find_layer_by_name(target_reference(params)))
        prepared["path"] = _checked_path(params)
        return prepared

    def safety_for(self, params: dict[str, Any]) -> str:
        return output_safety(str(params.get("path") or ""), bool(params.get("overwrite")))

    def summarize_call(self, params: dict[str, Any]) -> str:
        layer_name = (params.get("layer_name") or "").strip()
        path = (params.get("path") or "").strip()
        if params.get("overwrite"):
            return tr("Overwriting {0} with the style of '{1}'.").format(path, layer_name)
        return tr("Saving the style of '{1}' to {0}.").format(path, layer_name)

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = find_layer_by_name(target_reference(params))
        path = _checked_path(params)
        message, saved = layer.saveNamedStyle(path)
        if not saved:
            raise ValueError(f"QGIS could not write '{path}': {message}")
        return {**layer_reference(layer), "path": path}

    def confirm_applied(self, params: dict[str, Any], payload: dict[str, Any]) -> bool | None:
        path = str(payload.get("path") or "")
        return bool(path) and os.path.isfile(path) and os.path.getsize(path) > 0


def _checked_path(params: dict[str, Any]) -> str:
    path = output_path(params.get("path") or "")
    if not path.lower().endswith(SUFFIX):
        raise ValueError(f"The path must end in {SUFFIX}, got '{path}'.")
    folder = os.path.dirname(path)
    if not os.path.isdir(folder):
        raise ValueError(f"The folder '{folder}' does not exist — create it or pick another path.")
    return check_overwrite(path, bool(params.get("overwrite")))
