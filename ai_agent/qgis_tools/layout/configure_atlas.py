from typing import Any

from qgis.core import QgsLayoutItemMap, QgsVectorLayer

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.common import params
from ai_agent.qgis_tools.common.expressions import build_request, compile_expression, field_as_expression
from ai_agent.qgis_tools.common.layers import (
    bind_layer_reference,
    find_layer_by_name,
    is_spatial,
    pinned_layer,
    target_reference,
)
from ai_agent.qgis_tools.layout.atlas import MAX_PAGES, describe_atlas, has_atlas
from ai_agent.qgis_tools.layout.items import ITEM_MAP, item_kind, layout_items, linked_map
from ai_agent.qgis_tools.layout.map_extras import has_fixed_grid
from ai_agent.qgis_tools.layout.pages import find_layout

DEFAULT_MARGIN = 10.0
MAX_MARGIN = 200.0
PERCENT = 100
SINGLE_NOTE = "The map still shows the last page. Frame it anew with configure_layout_item and extent."
GRID_NOTE = (
    "The map's grid keeps one interval on every page, whatever the scale. "
    "configure_layout_item with grid: true fits it to each page."
)


class ConfigureAtlasTool(BaseTool):
    name = "configure_atlas"
    description = (
        "Turn a print layout into an atlas: one page for each feature of a layer, the map framed on that "
        "feature. export_layout then writes all pages into one PDF. enabled=false makes it a single sheet again."
    )
    skill = "layout"
    safety = SAFETY_WRITE
    egress = EGRESS_METADATA
    external_effect = False
    network_access = False
    constraints = ["The layout must exist and hold a map"]
    examples = ["A separate page for each district", "An atlas of the parks larger than 10 hectares"]
    params_schema = [
        {
            "name": "layout_name",
            "type": "string",
            "description": "Layout name exactly as in list_layouts",
            "required": True,
        },
        {**params.layer_name("Vector layer with one feature per page"), "required": False},
        {
            "name": "map_id",
            "type": "string",
            "description": "Map that follows the feature; the first map when omitted",
            "required": False,
        },
        {
            "name": "page_name",
            "type": "string",
            "description": "Field or expression that names a page; pages go in its order",
            "required": False,
        },
        {
            "name": "filter",
            "type": "string",
            "description": "Expression: pages only for the matching features",
            "required": False,
        },
        {
            "name": "margin",
            "type": "number",
            "description": f"Free space around the feature, percent; default {DEFAULT_MARGIN:g}",
            "required": False,
        },
        {"name": "enabled", "type": "boolean", "description": "false switches the atlas off", "required": False},
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        layout = find_layout(params.get("layout_name") or "")
        if params.get("enabled") is False:
            if not has_atlas(layout):
                raise ValueError(f"Layout '{layout.name()}' has no atlas to switch off.")
            return {**params, "layout_name": layout.name()}
        layer = _coverage(params)
        prepared = bind_layer_reference(params, layer)
        prepared["layout_name"] = layout.name()
        prepared["margin"] = _margin(params.get("margin"))
        prepared["page_name"] = _page_name(layer, params.get("page_name"))
        _check_pages(layer, str(params.get("filter") or "").strip())
        return prepared

    def summarize_call(self, params: dict[str, Any]) -> str:
        layout_name = (params.get("layout_name") or "").strip()
        if params.get("enabled") is False:
            return tr("Making layout '{0}' a single sheet again.").format(layout_name)
        layer_name = (params.get("layer_name") or "").strip()
        return tr("Making an atlas of layout '{0}': a page for each feature of '{1}'.").format(layout_name, layer_name)

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layout = find_layout(params.get("layout_name") or "")
        atlas = layout.atlas()
        if params.get("enabled") is False:
            atlas.setEnabled(False)
            for item in layout_items(layout):
                if item_kind(item) == ITEM_MAP:
                    item.setAtlasDriven(False)
            return {"layout": layout.name(), "atlas": False, "note": SINGLE_NOTE}
        layer = _coverage(params)
        item = linked_map(layout, params)
        page_name = _page_name(layer, params.get("page_name"))
        filter_text = str(params.get("filter") or "").strip()
        atlas.setCoverageLayer(layer)
        atlas.setFilterFeatures(bool(filter_text))
        atlas.setFilterExpression(filter_text)
        atlas.setPageNameExpression(page_name)
        atlas.setSortFeatures(bool(page_name))
        atlas.setSortExpression(page_name)
        atlas.setEnabled(True)
        item.setAtlasDriven(True)
        item.setAtlasScalingMode(QgsLayoutItemMap.AtlasScalingMode.Auto)
        item.setAtlasMargin(_margin(params.get("margin")) / PERCENT)
        atlas.updateFeatures()
        atlas.first()
        payload = {"layout": layout.name(), **describe_atlas(layout)}
        if has_fixed_grid(item):
            payload["note"] = GRID_NOTE
        return payload

    def confirm_applied(self, params: dict[str, Any], payload: dict[str, Any]) -> bool | None:
        layout = find_layout(params.get("layout_name") or "")
        if params.get("enabled") is False:
            return not has_atlas(layout)
        # Whether the pages read well only a look can tell.
        return None if has_atlas(layout) and layout.atlas().coverageLayer() == pinned_layer(params) else False


def _coverage(params: dict[str, Any]) -> QgsVectorLayer:
    layer = find_layer_by_name(target_reference(params))
    if not isinstance(layer, QgsVectorLayer) or not is_spatial(layer):
        raise ValueError(f"Layer '{layer.name()}' has no features with a shape to make pages of.")
    return layer


def _check_pages(layer: QgsVectorLayer, filter_text: str) -> None:
    request = build_request(filter_text, layer)
    request.setLimit(MAX_PAGES + 1)
    pages = sum(1 for _ in layer.getFeatures(request))
    if not pages:
        raise ValueError(f"No feature of layer '{layer.name()}' is left for the atlas, so it would have no pages.")
    if pages > MAX_PAGES:
        raise ValueError(f"The atlas would have over {MAX_PAGES} pages. Pick the features that matter with filter.")


def _page_name(layer: QgsVectorLayer, raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return str(layer.displayExpression() or "")
    text = field_as_expression(text, layer)
    compile_expression(text, "page_name", layer)
    return text


def _margin(raw: Any) -> float:
    try:
        margin = float(DEFAULT_MARGIN if raw is None else raw)
    except (TypeError, ValueError):
        margin = -1.0
    if not 0 <= margin <= MAX_MARGIN:
        raise ValueError(f"margin is a percentage from 0 to {MAX_MARGIN:g}, got '{raw}'.")
    return margin
