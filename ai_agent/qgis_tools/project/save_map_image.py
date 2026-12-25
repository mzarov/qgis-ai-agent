import os
from typing import Any

from qgis.core import QgsMapSettings
from qgis.PyQt.QtCore import QSize

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.common.map_image import height_for, rendered, require_canvas
from ai_agent.qgis_tools.common.paths import check_overwrite, output_path, output_safety
from ai_agent.qgis_tools.common.values import clamp_limit

SUPPORTED = (".png", ".jpg", ".jpeg")
DEFAULT_WIDTH = 2000
MIN_WIDTH = 200
MAX_WIDTH = 8000


class SaveMapImageTool(BaseTool):
    name = "save_map_image"
    description = (
        "Save the map as it is on screen to a PNG or JPG file. No title, legend or scale bar: "
        "for a sheet with those use the layout skill."
    )
    skill = "project"
    safety = SAFETY_WRITE
    egress = EGRESS_METADATA
    network_access = False
    external_effect = True
    constraints = [
        "The target folder must exist; the extension must be .png or .jpg",
        "An existing target is never replaced unless overwrite=true",
    ]
    examples = ["Save a picture of the map to /maps/city.png"]
    params_schema = [
        {
            "name": "path",
            "type": "string",
            "description": "Target file path ending in .png or .jpg",
            "required": True,
        },
        {
            "name": "width",
            "type": "integer",
            "description": f"Picture width in pixels, {MIN_WIDTH}-{MAX_WIDTH} (default {DEFAULT_WIDTH}); "
            "symbols and labels grow with it",
            "required": False,
        },
        {
            "name": "overwrite",
            "type": "boolean",
            "description": "Replace an existing target file. Requires an additional destructive confirmation.",
            "required": False,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        require_canvas()
        prepared = dict(params)
        prepared["path"] = _checked_path(params)
        prepared["width"] = clamp_limit(params.get("width"), DEFAULT_WIDTH, MAX_WIDTH, MIN_WIDTH)
        return prepared

    def safety_for(self, params: dict[str, Any]) -> str:
        return output_safety(str(params.get("path") or ""), bool(params.get("overwrite")))

    def summarize_call(self, params: dict[str, Any]) -> str:
        path = (params.get("path") or "").strip()
        if params.get("overwrite"):
            return tr("Overwriting {0} with a picture of the map.").format(path)
        return tr("Saving a picture of the map to {0}.").format(path)

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        path = _checked_path(params)
        settings = QgsMapSettings(require_canvas().mapSettings())
        width = clamp_limit(params.get("width"), DEFAULT_WIDTH, MAX_WIDTH, MIN_WIDTH)
        height = height_for(settings, width)
        # Sizes are in millimetres: without the matching resolution a larger picture gets smaller labels.
        # A high-density screen would double the picture asked for.
        settings.setDevicePixelRatio(1)
        settings.setOutputDpi(settings.outputDpi() * width / max(1, settings.outputSize().width()))
        settings.setOutputSize(QSize(width, height))
        if not rendered(settings).save(path):
            raise ValueError(f"QGIS could not write '{path}'. Check that the folder is writable.")
        return {"path": path, "width": width, "height": height, "scale": round(settings.scale())}

    def confirm_applied(self, params: dict[str, Any], payload: dict[str, Any]) -> bool | None:
        path = str(payload.get("path") or "")
        return bool(path) and os.path.isfile(path) and os.path.getsize(path) > 0


def _checked_path(params: dict[str, Any]) -> str:
    path = output_path(params.get("path") or "")
    if not path.lower().endswith(SUPPORTED):
        raise ValueError(f"The path must end in {' or '.join(SUPPORTED)}, got '{path}'.")
    folder = os.path.dirname(path)
    if not os.path.isdir(folder):
        raise ValueError(f"The folder '{folder}' does not exist — create it or pick another path.")
    return check_overwrite(path, bool(params.get("overwrite")))
