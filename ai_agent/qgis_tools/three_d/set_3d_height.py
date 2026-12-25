from typing import Any

from qgis.core import Qgis, QgsProperty, QgsPropertyCollection, QgsVectorLayer
from qgis.PyQt.QtGui import QColor

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.common import params
from ai_agent.qgis_tools.common.colors import parse_color
from ai_agent.qgis_tools.common.expressions import build_context, evaluate, field_as_expression, prepared
from ai_agent.qgis_tools.common.layers import bind_layer_reference, find_layer_by_id, find_layer_by_name, pinned_layer
from ai_agent.qgis_tools.common.three_d import load_3d
from ai_agent.qgis_tools.three_d.view import NOT_SUPPORTED

MAX_CHECKED = 5000
WALL_WIDTH = 1.0
DEFAULT_COLOR = "#c8c0b4"
SHAPES = (Qgis.GeometryType.Polygon, Qgis.GeometryType.Line)


class Set3dHeightTool(BaseTool):
    name = "set_3d_height"
    description = (
        "Raise the polygons or lines of a layer to a height in 3D views: buildings from a field with floors or "
        "metres, walls. The 2D map does not change."
    )
    skill = "three_d"
    safety = SAFETY_WRITE
    egress = EGRESS_METADATA
    external_effect = False
    network_access = False
    constraints = ["Polygons and lines only; buffer points first", "Seen only in a 3D view"]
    examples = ["Raise the buildings by their number of floors", "Show the parcels as blocks 10 m high"]
    params_schema = [
        params.layer_name(),
        params.layer_id(),
        {
            "name": "height",
            "type": "string",
            "description": 'Metres above the terrain: a number or a QGIS expression, "floors" * 3; 0 lays it flat',
        },
        {
            "name": "color",
            "type": "string",
            "description": "Colour of the blocks, default the one of the 2D symbol",
            "required": False,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        if load_3d() is None:
            raise ValueError(NOT_SUPPORTED)
        layer = _shape_layer(params)
        height = _checked_height(layer, params)
        if params.get("color"):
            parse_color(params["color"])
        bound = bind_layer_reference(params, layer)
        bound["height"] = height
        return bound

    def summarize_call(self, params: dict[str, Any]) -> str:
        return tr("Raising '{0}' in 3D: {1} m.").format(
            str(params.get("layer_name") or "").strip(), str(params.get("height") or "").strip()
        )

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        module = load_3d()
        if module is None:
            raise ValueError(NOT_SUPPORTED)
        layer = _shape_layer(params)
        height = _checked_height(layer, params)
        low, high, empty = _heights(layer, height)
        polygons = layer.geometryType() == Qgis.GeometryType.Polygon
        symbol = module.QgsPolygon3DSymbol() if polygons else module.QgsLine3DSymbol()
        if not polygons:
            symbol.setWidth(WALL_WIDTH)
        # Heights count from the ground: absolute ones would leave the blocks under the terrain.
        symbol.setAltitudeClamping(Qgis.AltitudeClamping.Relative)
        symbol.setAltitudeBinding(Qgis.AltitudeBinding.Centroid)
        symbol.setExtrusionHeight(0)
        driven = QgsPropertyCollection()
        driven.setProperty(type(symbol).PropertyExtrusionHeight, QgsProperty.fromExpression(height))
        symbol.setDataDefinedProperties(driven)
        material = module.QgsPhongMaterialSettings()
        color = parse_color(params["color"]) if params.get("color") else _drawn_color(layer)
        material.setDiffuse(color)
        material.setAmbient(color.darker())
        symbol.setMaterialSettings(material)
        renderer = module.QgsVectorLayer3DRenderer(symbol)
        renderer.setLayer(layer)
        layer.setRenderer3D(renderer)
        payload = {"layer": layer.name(), "height": height, "lowest_m": low, "highest_m": high}
        if empty:
            payload["without_height"] = empty
        return payload

    def confirm_applied(self, params: dict[str, Any], payload: dict[str, Any]) -> bool | None:
        layer = pinned_layer(params)
        renderer = layer.renderer3D() if layer is not None else None
        return renderer is not None and hasattr(renderer.symbol(), "extrusionHeight")


def _shape_layer(params: dict[str, Any]) -> QgsVectorLayer:
    layer_id = params.get("layer_id")
    layer = find_layer_by_id(layer_id) if layer_id else find_layer_by_name(params.get("layer_name") or "")
    if not isinstance(layer, QgsVectorLayer) or layer.geometryType() not in SHAPES:
        raise ValueError(
            f"Layer '{layer.name()}' has no polygons or lines to raise. Buffer points into polygons first."
        )
    return layer


def _checked_height(layer: QgsVectorLayer, params: dict[str, Any]) -> str:
    text = field_as_expression(str(params.get("height") or "").strip(), layer)
    if not text:
        raise ValueError('height is required: metres, or an expression such as "floors" * 3.')
    _heights(layer, text)
    return text


def _heights(layer: QgsVectorLayer, text: str) -> tuple[float, float, int]:
    context = build_context(layer)
    expression = prepared(text, "height", context, layer)
    heights, empty = [], 0
    for index, feature in enumerate(layer.getFeatures()):
        if index >= MAX_CHECKED:
            break
        value = evaluate(expression, context, feature)
        try:
            heights.append(float(value))
        except (TypeError, ValueError):
            if value is not None:
                raise ValueError(
                    f"height gives {value!r}, which is not a number of metres. Convert it in the expression, "
                    "e.g. to_real(regexp_substr(\"height\", '([0-9.]+)'))."
                ) from None
            empty += 1
    if not heights:
        raise ValueError("height is empty for every feature; use another field or a constant number of metres.")
    return round(min(heights), 2), round(max(heights), 2), empty


def _drawn_color(layer: QgsVectorLayer) -> QColor:
    symbol = getattr(layer.renderer(), "symbol", None)
    drawn = symbol() if callable(symbol) else None
    return drawn.color() if drawn is not None else QColor(DEFAULT_COLOR)
