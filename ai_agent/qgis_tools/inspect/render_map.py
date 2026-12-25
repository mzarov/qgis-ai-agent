from typing import Any

from qgis.core import QgsMapSettings
from qgis.PyQt.QtCore import QSize

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_IMAGE, RESULT_IMAGE_KEY, SAFETY_READ, BaseTool
from ai_agent.qgis_tools.common.images import encoded_png
from ai_agent.qgis_tools.common.layers import extent_dict, find_layer_by_name, safe_extent
from ai_agent.qgis_tools.common.map_image import height_for, rendered, require_canvas
from ai_agent.qgis_tools.common.values import clamp_limit

DEFAULT_WIDTH = 900
MIN_WIDTH = 200
MAX_WIDTH = 1600
POINT_MARGIN_DEGREES = 0.005
POINT_MARGIN_METRES = 500.0
LOOK_NOTE = "The rendered map is attached as an image. Look at it before judging colours, labels or layer visibility."


class RenderMapTool(BaseTool):
    name = "render_map"
    description = (
        "Render the current map view to an image and attach it to the reply, so "
        "the appearance can be judged by eye. Requires a model with vision. Call "
        "it after styling changes to check the visual result, or when the user "
        "asks what the map looks like."
    )
    skill = "inspect"
    safety = SAFETY_READ
    external_effect = False
    network_access = False
    egress = EGRESS_IMAGE
    returns_image = True
    constraints = ["Needs the QGIS window; unavailable in headless runs"]
    examples = ["Show me what the map looks like now", "Check that the rivers really turned blue"]
    params_schema = [
        {
            "name": "layer_name",
            "type": "string",
            "description": "Frame this layer's extent instead of the current view",
            "required": False,
        },
        {
            "name": "width",
            "type": "integer",
            "description": f"Image width in pixels, {MIN_WIDTH}-{MAX_WIDTH} (default {DEFAULT_WIDTH})",
            "required": False,
        },
    ]

    def summarize_call(self, params: dict[str, Any]) -> str:
        layer_name = (params.get("layer_name") or "").strip()
        if not layer_name:
            return tr("Rendering the map to an image.")
        return tr("Rendering layer '{0}' to an image.").format(layer_name)

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        canvas = require_canvas()
        settings = QgsMapSettings(canvas.mapSettings())
        layer_name = (params.get("layer_name") or "").strip()
        if layer_name:
            _frame_layer(canvas, settings, layer_name)
        width = clamp_limit(params.get("width"), DEFAULT_WIDTH, MAX_WIDTH, MIN_WIDTH)
        settings.setOutputSize(QSize(width, height_for(settings, width)))
        image = rendered(settings)
        encoded = encoded_png(image)
        return {
            "width": int(image.width()),
            "height": int(image.height()),
            "extent": extent_dict(settings.extent()),
            "note": LOOK_NOTE,
            RESULT_IMAGE_KEY: encoded,
        }


def _frame_layer(canvas: Any, settings: Any, layer_name: str) -> None:
    layer = find_layer_by_name(layer_name)
    extent = safe_extent(layer)
    if extent is None or extent.isNull():
        raise ValueError(f"Layer '{layer.name()}' has no extent — it may be empty.")
    framed = canvas.mapSettings().layerExtentToOutputExtent(layer, extent)
    if framed.width() <= 0 or framed.height() <= 0:
        geographic = settings.destinationCrs().isGeographic()
        framed.grow(POINT_MARGIN_DEGREES if geographic else POINT_MARGIN_METRES)
    settings.setExtent(framed)
