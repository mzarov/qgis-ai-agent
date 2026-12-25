import os
from contextlib import suppress
from typing import Any

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.layout.describe import describe_item
from ai_agent.qgis_tools.layout.items import (
    DEFAULT_NORTH_ARROW,
    DEFAULT_SIZES_MM,
    ITEM_LABEL,
    ITEM_LEGEND,
    ITEM_MAP,
    ITEM_NORTH_ARROW,
    ITEM_PICTURE,
    ITEM_SCALE_BAR,
    ITEM_TABLE,
    ITEM_TYPES,
    NORTH_ARROWS,
    SCALE_BAR_STYLES,
    TYPE_CLASSES,
    apply_label_text,
    check_bounds,
    legend_layers,
    limit_legend,
    linked_map,
    north_arrow_path,
    place,
    unique_item_id,
)
from ai_agent.qgis_tools.layout.map_extras import OVERVIEW, apply_extras, check_extras, unmarked_map
from ai_agent.qgis_tools.layout.map_view import map_view, zoom_map
from ai_agent.qgis_tools.layout.pages import find_layout
from ai_agent.qgis_tools.layout.table import add_table, remove_table, table_size, table_spec


class AddLayoutItemTool(BaseTool):
    name = "add_layout_item"
    description = (
        "Add one item to a print layout: a map (also an overview map, with a coordinate grid), a legend, "
        "a scale bar, a text label, a picture or a table of a layer's attributes. "
        "Position and size are millimetres from the top-left page corner. "
        "Type-specific settings go into the properties object."
    )
    skill = "layout"
    safety = SAFETY_WRITE
    egress = EGRESS_METADATA
    external_effect = False
    network_access = False
    constraints = [
        "The layout must exist; the item must fit inside the page",
        "A label requires properties.text; a legend and a scale bar need a map in the layout",
    ]
    examples = ["Add a map over most of the page", "Add a table with the population of the districts"]
    params_schema = [
        {
            "name": "layout_name",
            "type": "string",
            "description": "Layout name exactly as in list_layouts",
            "required": True,
        },
        {
            "name": "item_type",
            "type": "string",
            "enum": list(ITEM_TYPES),
            "description": "What to add",
            "required": True,
        },
        {"name": "x", "type": "number", "description": "Left edge, mm", "required": True},
        {"name": "y", "type": "number", "description": "Top edge, mm", "required": True},
        {"name": "width", "type": "number", "description": "Width, mm (type default when omitted)", "required": False},
        {
            "name": "height",
            "type": "number",
            "description": "Height, mm (type default when omitted)",
            "required": False,
        },
        {
            "name": "id",
            "type": "string",
            "description": "Item id for later changes; auto like map-1 when omitted",
            "required": False,
        },
        {
            "name": "properties",
            "type": "object",
            "description": (
                "Type-specific settings. label: {text, font_size}. "
                "map: {extent: 'canvas' or a layer name, filter: expression — frame only its matching features, "
                "grid: true or {interval, crs, labels}, overview_of: id of the main map "
                "whose place this small map marks, required for an overview map}. "
                "legend: {title, map_id, layers: [layer names to show, all when omitted]}. "
                f"scale_bar: {{style: {'/'.join(sorted(SCALE_BAR_STYLES))}, map_id}}. "
                f"north_arrow: {{style: {'/'.join(sorted(NORTH_ARROWS))}}}. "
                "picture: {path: an image file on disk}. "
                "table: {layer, fields, headings, sort_by, descending, limit, filter, font_size}; it takes the "
                "size its rows need."
            ),
            "required": False,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        layout = find_layout(params.get("layout_name") or "")
        kind = _checked_kind(params.get("item_type"))
        properties = _checked_properties(kind, params.get("properties"))
        x, y, width, height = _frame(layout, params, kind, properties)
        check_bounds(layout, x, y, width, height)
        if kind == ITEM_MAP:
            _check_map(properties)
        if kind == ITEM_LEGEND:
            legend_layers(properties)
        prepared = dict(params)
        prepared["layout_name"] = layout.name()
        prepared["item_type"] = kind
        prepared["width"] = width
        prepared["height"] = height
        given = str(params.get("id") or "").strip()
        if given:
            prepared["id"] = unique_item_id(layout, kind, given)
        prepared["properties"] = properties
        return prepared

    def summarize_call(self, params: dict[str, Any]) -> str:
        kind = str(params.get("item_type") or "").strip()
        name = (params.get("layout_name") or "").strip()
        return tr("Adding a {0} to layout '{1}'.").format(kind, name)

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layout = find_layout(params.get("layout_name") or "")
        kind = _checked_kind(params.get("item_type"))
        properties = _checked_properties(kind, params.get("properties"))
        x, y, width, height = _frame(layout, params, kind, properties)
        check_bounds(layout, x, y, width, height)
        if kind == ITEM_TABLE:
            return _placed_table(layout, properties, str(params.get("id") or ""), (x, y, width, height))
        if kind == ITEM_MAP:
            _check_map(properties)
        view = map_view(properties) if kind == ITEM_MAP else None
        identifier = unique_item_id(layout, kind, str(params.get("id") or ""))
        item = TYPE_CLASSES[kind](layout)
        item.setId(identifier)
        _configure(layout, item, kind, properties)
        if view is not None and view[1] is not None:
            item.setCrs(view[1])
        try:
            layout.addLayoutItem(item)
            place(item, x, y, width, height)
            if view is not None:
                zoom_map(item, view[0])
                apply_extras(layout, item, properties)
        except Exception:
            layout.removeLayoutItem(item)
            raise
        added = {"layout": layout.name(), "id": str(item.id()), "type": kind}
        return {**added, **unmarked_map(item)} if kind == ITEM_MAP else added


def _check_map(properties: dict[str, Any]) -> None:
    check_extras(properties)
    if properties.get(OVERVIEW) and not properties.get("extent"):
        raise ValueError("An overview map needs extent: the layer that covers the wider area it shows.")
    map_view(properties)


def _placed_table(layout: Any, properties: dict[str, Any], given: str, frame: tuple[float, ...]) -> dict[str, Any]:
    x, y, width, height = frame
    identifier = unique_item_id(layout, ITEM_TABLE, given)
    item = add_table(layout, table_spec(properties), height)
    try:
        item.setId(identifier)
        place(item, x, y, width, height)
    except Exception:
        remove_table(layout, item)
        raise
    return {"layout": layout.name(), **describe_item(item)}


def _checked_kind(raw: Any) -> str:
    kind = str(raw or "").strip().lower()
    if kind not in ITEM_TYPES:
        raise ValueError(f"Unknown item type '{raw}'. Available: {', '.join(ITEM_TYPES)}.")
    return kind


def _checked_properties(kind: str, raw: Any) -> dict[str, Any]:
    properties = dict(raw) if isinstance(raw, dict) else {}
    if kind == ITEM_LABEL and not str(properties.get("text") or "").strip():
        raise ValueError("A label needs properties.text — the words to put on the page.")
    style = str(properties.get("style") or "").strip().lower()
    if kind == ITEM_SCALE_BAR and style and style not in SCALE_BAR_STYLES:
        raise ValueError(f"Unknown scale bar style '{style}'. Available: {', '.join(sorted(SCALE_BAR_STYLES))}.")
    if kind == ITEM_NORTH_ARROW and style and style not in NORTH_ARROWS:
        raise ValueError(f"Unknown north arrow style '{style}'. Available: {', '.join(sorted(NORTH_ARROWS))}.")
    if kind == ITEM_PICTURE:
        path = str(properties.get("path") or "").strip()
        if not path:
            raise ValueError("A picture needs properties.path — the image file to place on the page.")
        if not os.path.isfile(path):
            raise ValueError(f"There is no file '{path}' on disk. Check the path.")
    return properties


def _frame(
    layout: Any, params: dict[str, Any], kind: str, properties: dict[str, Any]
) -> tuple[float, float, float, float]:
    try:
        x = float(params.get("x"))
        y = float(params.get("y"))
    except (TypeError, ValueError):
        raise ValueError("x and y are required numbers in millimetres.") from None
    if kind == ITEM_TABLE:
        given = params.get("width"), params.get("height")
        return x, y, *table_size(layout, table_spec(properties), x, y, given)
    default_width, default_height = DEFAULT_SIZES_MM[kind]
    width = _size(params.get("width"), default_width)
    height = _size(params.get("height"), default_height)
    return x, y, width, height


def _size(raw: Any, default: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _configure(layout: Any, item: Any, kind: str, properties: dict[str, Any]) -> None:
    if kind == ITEM_MAP:
        item.setFrameEnabled(True)
    elif kind == ITEM_LABEL:
        apply_label_text(item, str(properties.get("text") or ""), properties.get("font_size"))
    elif kind == ITEM_LEGEND:
        item.setLinkedMap(linked_map(layout, properties))
        title = str(properties.get("title") or "").strip()
        if title:
            item.setTitle(title)
        limit_legend(item, legend_layers(properties))
    elif kind == ITEM_SCALE_BAR:
        item.setLinkedMap(linked_map(layout, properties))
        style = str(properties.get("style") or "single_box").strip().lower()
        item.setStyle(SCALE_BAR_STYLES.get(style, SCALE_BAR_STYLES["single_box"]))
        _apply_default_scale(item)
    elif kind == ITEM_NORTH_ARROW:
        _configure_north_arrow(layout, item, properties)
    elif kind == ITEM_PICTURE:
        item.setPicturePath(str(properties.get("path") or "").strip())


def _configure_north_arrow(layout: Any, item: Any, properties: dict[str, Any]) -> None:
    path = north_arrow_path(str(properties.get("style") or DEFAULT_NORTH_ARROW))
    if path:
        item.setPicturePath(path)
    with suppress(Exception):
        item.setLinkedMap(linked_map(layout, properties))


def _apply_default_scale(item: Any) -> None:
    with suppress(Exception):
        item.applyDefaultSize()
