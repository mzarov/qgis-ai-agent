from contextlib import suppress
from typing import Any

from ai_agent.qgis_tools.layout.items import ITEM_LABEL, ITEM_LEGEND, ITEM_MAP, ITEM_TABLE, item_handle, item_kind
from ai_agent.qgis_tools.layout.map_extras import describe_extras
from ai_agent.qgis_tools.layout.pages import MM_DECIMALS, in_mm
from ai_agent.qgis_tools.layout.table import describe_table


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
    if item_kind(item) == ITEM_TABLE:
        described.update(describe_table(item))
    if item_kind(item) == ITEM_MAP:
        with suppress(Exception):
            described.update(describe_extras(item))
    return described
