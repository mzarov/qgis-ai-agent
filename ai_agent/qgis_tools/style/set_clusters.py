from typing import Any

from qgis.core import QgsPointClusterRenderer, QgsSingleSymbolRenderer
from qgis.PyQt.QtGui import QColor

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.common import params
from ai_agent.qgis_tools.common.colors import parse_color
from ai_agent.qgis_tools.common.layers import bind_layer_reference, geometry_type_name, layer_reference
from ai_agent.qgis_tools.common.renderers import renderer_type
from ai_agent.qgis_tools.style.apply import base_symbol, refresh, require_vector_layer

CLUSTER = "pointCluster"
# Renderers that draw no single points, so a lone one would have no symbol.
NOT_EMBEDDED = frozenset({"heatmapRenderer", "pointDisplacement", "nullSymbol"})
DEFAULT_RADIUS = 8.0
MIN_RADIUS, MAX_RADIUS = 1.0, 100.0
DEFAULT_COLOR = "#1f78b4"
CIRCLE_SIZE = 7.0
LIGHT = 150
BRIGHTNESS = (0.3, 0.59, 0.11)


class SetClustersTool(BaseTool):
    name = "set_clusters"
    description = (
        "Group points that sit close together on the map into one circle with their number inside; "
        "zooming in splits the groups. Lone points keep the layer's present styling. "
        "enabled=false shows every point again."
    )
    skill = "style"
    safety = SAFETY_WRITE
    egress = EGRESS_METADATA
    external_effect = False
    network_access = False
    constraints = ["The layer must hold points"]
    examples = ["Cluster the nearby schools with a count inside", "Stop clustering the stations"]
    params_schema = [
        params.layer_name(),
        {
            "name": "enabled",
            "type": "boolean",
            "description": "false removes the clusters and brings the styling of the points back",
            "required": False,
        },
        {
            "name": "radius",
            "type": "number",
            "description": f"How close points must be on the map to join, in mm; default {DEFAULT_RADIUS:g}",
            "required": False,
        },
        {"name": "color", "type": "string", "description": "Colour of the circle", "required": False},
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = require_vector_layer(params)
        if geometry_type_name(layer) != "point":
            raise ValueError(f"Layer '{layer.name()}' does not hold points; only points are grouped into clusters.")
        prepared = bind_layer_reference(params, layer)
        prepared["enabled"] = params.get("enabled") is not False
        if not prepared["enabled"]:
            if renderer_type(layer) != CLUSTER:
                raise ValueError(f"Layer '{layer.name()}' is not clustered, so there is nothing to switch off.")
            return prepared
        prepared["radius"] = _radius(params.get("radius"))
        parse_color(params.get("color") or DEFAULT_COLOR, "Cluster colour")
        return prepared

    def summarize_call(self, params: dict[str, Any]) -> str:
        layer_name = (params.get("layer_name") or "").strip()
        if params.get("enabled") is False:
            return tr("Showing every point of '{0}' again.").format(layer_name)
        return tr("Grouping nearby points of '{0}' into clusters.").format(layer_name)

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = require_vector_layer(params)
        points = _point_renderer(layer)
        if params.get("enabled") is False:
            layer.setRenderer(points)
            refresh(layer)
            return {**layer_reference(layer), "clusters": False, "renderer": renderer_type(layer)}
        renderer = QgsPointClusterRenderer()
        renderer.setEmbeddedRenderer(points)
        renderer.setTolerance(_radius(params.get("radius")))
        _paint(renderer, parse_color(params.get("color") or DEFAULT_COLOR, "Cluster colour"))
        layer.setRenderer(renderer)
        refresh(layer)
        return {
            **layer_reference(layer),
            "clusters": True,
            "radius_mm": renderer.tolerance(),
            "lone_points": renderer.embeddedRenderer().type(),
        }


def _point_renderer(layer: Any) -> Any:
    renderer = layer.renderer()
    kind = renderer_type(layer)
    if kind == CLUSTER:
        return renderer.embeddedRenderer().clone()
    if renderer is None or kind in NOT_EMBEDDED:
        return QgsSingleSymbolRenderer(base_symbol(layer))
    return renderer.clone()


def _paint(renderer: QgsPointClusterRenderer, color: QColor) -> None:
    # The default symbol is a circle under the number: painting it whole would hide the number.
    symbol = renderer.clusterSymbol().clone()
    symbol.setSize(CIRCLE_SIZE)
    symbol.symbolLayer(0).setColor(color)
    symbol.symbolLayer(1).setColor(QColor("black" if _brightness(color) > LIGHT else "white"))
    renderer.setClusterSymbol(symbol)


def _brightness(color: QColor) -> float:
    return sum(share * part for share, part in zip(BRIGHTNESS, color.getRgb()[:3], strict=True))


def _radius(raw: Any) -> float:
    try:
        radius = float(DEFAULT_RADIUS if raw is None else raw)
    except (TypeError, ValueError):
        raise ValueError(f"radius is a number of millimetres, got '{raw}'.") from None
    if not MIN_RADIUS <= radius <= MAX_RADIUS:
        raise ValueError(f"radius is in millimetres on the map, from {MIN_RADIUS:g} to {MAX_RADIUS:g}.")
    return radius
