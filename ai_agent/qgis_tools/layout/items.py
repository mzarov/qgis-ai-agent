import os
from contextlib import suppress
from typing import Any

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsLayoutItemLabel,
    QgsLayoutItemLegend,
    QgsLayoutItemMap,
    QgsLayoutItemPicture,
    QgsLayoutItemScaleBar,
    QgsLayoutPoint,
    QgsLayoutSize,
    QgsTextFormat,
)

from ai_agent.qgis_tools.common.layers import find_layer_by_name
from ai_agent.qgis_tools.layout.pages import MM, MM_DECIMALS, current_page_mm, in_mm

ITEM_MAP = "map"
ITEM_LEGEND = "legend"
ITEM_SCALE_BAR = "scale_bar"
ITEM_LABEL = "label"
ITEM_NORTH_ARROW = "north_arrow"
ITEM_PICTURE = "picture"
ITEM_TYPES = (ITEM_MAP, ITEM_LEGEND, ITEM_SCALE_BAR, ITEM_LABEL, ITEM_NORTH_ARROW, ITEM_PICTURE)
TYPE_CLASSES = {
    ITEM_MAP: QgsLayoutItemMap,
    ITEM_LEGEND: QgsLayoutItemLegend,
    ITEM_SCALE_BAR: QgsLayoutItemScaleBar,
    ITEM_LABEL: QgsLayoutItemLabel,
    ITEM_NORTH_ARROW: QgsLayoutItemPicture,
    ITEM_PICTURE: QgsLayoutItemPicture,
}
NORTH_ARROWS = {
    "simple": "arrows/NorthArrow_02.svg",
    "compass": "arrows/NorthArrow_04.svg",
    "triangle": "arrows/NorthArrow_11.svg",
}
DEFAULT_NORTH_ARROW = "simple"
SCALE_BAR_STYLES = {
    "single_box": "Single Box",
    "double_box": "Double Box",
    "ticks": "Line Ticks Middle",
    "numeric": "Numeric",
}
DEFAULT_SIZES_MM = {
    ITEM_MAP: (180.0, 150.0),
    ITEM_LEGEND: (50.0, 60.0),
    ITEM_SCALE_BAR: (60.0, 12.0),
    ITEM_LABEL: (120.0, 12.0),
    ITEM_NORTH_ARROW: (18.0, 18.0),
    ITEM_PICTURE: (40.0, 40.0),
}


def item_kind(item: Any) -> str:
    if isinstance(item, QgsLayoutItemPicture):
        return ITEM_NORTH_ARROW if _is_north_arrow(item) else ITEM_PICTURE
    for kind, klass in TYPE_CLASSES.items():
        if isinstance(item, klass):
            return kind
    return ""


def _is_north_arrow(item: Any) -> bool:
    try:
        return "northarrow" in str(item.picturePath() or "").lower().replace("_", "")
    except Exception:
        return False


def north_arrow_path(style: str) -> str:
    wanted = (style or DEFAULT_NORTH_ARROW).strip().lower()
    if wanted not in NORTH_ARROWS:
        raise ValueError(f"Unknown north arrow style '{style}'. Available: {', '.join(sorted(NORTH_ARROWS))}.")
    relative = NORTH_ARROWS[wanted]
    try:
        folders = [str(folder) for folder in QgsApplication.svgPaths()]
    except Exception:
        folders = []
    for folder in folders:
        candidate = os.path.normpath(os.path.join(folder, relative))
        if os.path.isfile(candidate):
            return candidate
    return os.path.join(folders[0], relative) if folders else ""


def layout_items(layout: Any) -> list[Any]:
    found = []
    for item in layout.items():
        if item_kind(item):
            found.append(item)
    return found


def item_handle(item: Any) -> str:
    # An item made in the layout designer has no id: its uuid is the only way to address it.
    identifier = str(item.id() or "")
    if identifier:
        return identifier
    try:
        return str(item.uuid() or "")
    except Exception:
        return ""


def find_item(layout: Any, item_id: str) -> Any:
    wanted = (item_id or "").strip()
    handles = [(item_handle(item), item) for item in layout_items(layout)]
    known = ", ".join(f"'{handle}'" for handle, _ in handles if handle)
    hint = known or "the layout has no addressable items"
    if not wanted:
        raise ValueError(f"item_id is empty. Pass an id from describe_layout. Available: {hint}.")
    for handle, item in handles:
        if handle == wanted:
            return item
    raise ValueError(f"No item with id '{wanted}' in this layout. Available: {hint}.")


def unique_item_id(layout: Any, kind: str, given: str) -> str:
    wanted = (given or "").strip()
    taken = {str(item.id() or "") for item in layout_items(layout)}
    if wanted:
        if wanted in taken:
            raise ValueError(f"An item with id '{wanted}' already exists in this layout.")
        return wanted
    number = 1
    while f"{kind}-{number}" in taken:
        number += 1
    return f"{kind}-{number}"


def place(item: Any, x: float, y: float, width: float, height: float) -> None:
    item.attemptMove(QgsLayoutPoint(x, y, MM))
    item.attemptResize(QgsLayoutSize(width, height, MM))


def describe_item(item: Any) -> dict[str, Any]:
    described: dict[str, Any] = {"id": item_handle(item), "type": item_kind(item)}
    # The frame as placed, not the scene bounds: those grow by the frame's stroke on every read.
    with suppress(Exception):
        position = in_mm(item.layout(), item.positionWithUnits())
        size = in_mm(item.layout(), item.sizeWithUnits())
        described.update(
            {
                "x": round(float(position.x()), MM_DECIMALS),
                "y": round(float(position.y()), MM_DECIMALS),
                "width": round(float(size.width()), MM_DECIMALS),
                "height": round(float(size.height()), MM_DECIMALS),
            }
        )
    if item_kind(item) == ITEM_LABEL:
        with suppress(Exception):
            described["text"] = str(item.text() or "")
    if item_kind(item) == ITEM_LEGEND:
        with suppress(Exception):
            described["layers"] = [str(node.name()) for node in item.model().rootGroup().findLayers()]
    return described


def legend_layers(properties: dict[str, Any]) -> list[str]:
    names = properties.get("layers")
    if names is None:
        return []
    if not isinstance(names, list) or not names:
        raise ValueError("A legend's layers is a list of layer names to show, such as ['districts'].")
    return [find_layer_by_name(str(name)).id() for name in names]


def limit_legend(item: Any, layer_ids: list[str]) -> None:
    if not layer_ids:
        return
    # A synced legend shows the project's own layer tree: only the manual copy may lose a node.
    item.setSyncMode(Qgis.LegendSyncMode.AllProjectLayers)
    item.setSyncMode(Qgis.LegendSyncMode.Manual)
    root = item.model().rootGroup()
    for node in list(root.findLayers()):
        if node.layerId() not in layer_ids:
            node.parent().removeChildNode(node)
    root.removeChildrenGroupWithoutLayers()
    item.adjustBoxSize()


def check_bounds(layout: Any, x: float, y: float, width: float, height: float) -> None:
    page_width, page_height = current_page_mm(layout)
    if x < 0 or y < 0 or x + width > page_width or y + height > page_height:
        raise ValueError(
            f"The item ({x};{y} size {width}x{height} mm) sticks out of the "
            f"{page_width}x{page_height} mm page. Keep it inside, with margins around 10 mm."
        )


def apply_label_text(item: Any, text: str, font_size: Any) -> None:
    item.setText(text)
    size = _as_float(font_size)
    if size is None:
        return
    with suppress(Exception):
        text_format = _current_text_format(item)
        text_format.setSize(size)
        item.setTextFormat(text_format)


def _current_text_format(item: Any) -> Any:
    try:
        return item.textFormat()
    except Exception:
        return QgsTextFormat()


def first_map(layout: Any) -> Any:
    for item in layout_items(layout):
        if item_kind(item) == ITEM_MAP:
            return item
    return None


def linked_map(layout: Any, properties: dict[str, Any]) -> Any:
    wanted = str(properties.get("map_id") or "").strip()
    if wanted:
        item = find_item(layout, wanted)
        if item_kind(item) != ITEM_MAP:
            raise ValueError(f"Item '{wanted}' is a {item_kind(item)}, not a map.")
        return item
    found = first_map(layout)
    if found is None:
        raise ValueError("The layout has no map yet — add a map item first, then link to it.")
    return found


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
