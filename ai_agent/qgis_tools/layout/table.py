from dataclasses import dataclass
from typing import Any

from qgis.core import (
    QgsLayoutFrame,
    QgsLayoutItemAttributeTable,
    QgsLayoutSize,
    QgsLayoutTableColumn,
    QgsPrintLayout,
    QgsProject,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import Qt

from ai_agent.qgis_tools.common.expressions import build_request, compile_expression
from ai_agent.qgis_tools.common.layers import find_layer_by_name
from ai_agent.qgis_tools.common.values import suggest_fields, wanted_fields
from ai_agent.qgis_tools.layout.pages import MM, current_page_mm

TABLE_KEYS = ("layer", "fields", "headings", "sort_by", "descending", "limit", "filter", "font_size")
MAX_ROWS = 200
TRIAL_HEIGHT = 5000.0
STEP = 0.1
FEATURE_ID = "fid"
SMALLER = "Show fewer rows with limit or filter, fewer fields, or a smaller font_size."


@dataclass(frozen=True)
class TableSpec:
    layer: QgsVectorLayer
    fields: list[str]
    headings: list[str]
    sort_by: str
    descending: bool
    limit: int
    filter: str
    font_size: float | None


def table_spec(properties: dict[str, Any]) -> TableSpec:
    unknown = sorted(str(key) for key in properties if key not in TABLE_KEYS)
    if unknown:
        raise ValueError(f"A table has no property {', '.join(unknown)}. It takes {', '.join(TABLE_KEYS)}.")
    name = str(properties.get("layer") or "").strip()
    if not name:
        raise ValueError("A table needs properties.layer — the layer or table whose rows it shows.")
    layer = find_layer_by_name(name)
    if not isinstance(layer, QgsVectorLayer):
        raise ValueError(f"Layer '{layer.name()}' has no attribute table.")
    available = [field.name() for field in layer.fields()]
    fields = wanted_fields(layer, properties.get("fields")) or [name for name in available if name != FEATURE_ID]
    headings = [str(item) for item in properties.get("headings") or []]
    if headings and len(headings) != len(fields):
        raise ValueError(f"There are {len(headings)} headings for {len(fields)} fields: give one per field.")
    sort_by = str(properties.get("sort_by") or "").strip()
    if sort_by and sort_by not in available:
        raise ValueError(f"Layer '{layer.name()}' has no field '{sort_by}'. {suggest_fields([sort_by], available)}")
    filter_text = str(properties.get("filter") or "").strip()
    if filter_text:
        compile_expression(filter_text, "filter", layer)
    return TableSpec(
        layer,
        fields,
        headings or fields,
        sort_by,
        bool(properties.get("descending")),
        _row_limit(layer, properties.get("limit"), filter_text),
        filter_text,
        _font_size(properties.get("font_size")),
    )


def add_table(layout: Any, spec: TableSpec, height: float) -> Any:
    table = QgsLayoutItemAttributeTable(layout)
    layout.addMultiFrame(table)
    table.setVectorLayer(spec.layer)
    table.setMaximumNumberOfFeatures(spec.limit)
    if spec.filter:
        table.setFilterFeatures(True)
        table.setFeatureFilter(spec.filter)
    table.setColumns([_column(spec, *pair) for pair in zip(spec.fields, spec.headings, strict=True)])
    # The rows still hold a cell per field: measured against fewer columns, QGIS writes past its memory.
    table.refreshAttributes()
    if spec.sort_by:
        order = QgsLayoutTableColumn()
        order.setAttribute(spec.sort_by)
        order.setSortOrder(Qt.SortOrder.DescendingOrder if spec.descending else Qt.SortOrder.AscendingOrder)
        table.setSortColumns([order])
    if spec.font_size:
        for read, write in (
            (table.contentTextFormat, table.setContentTextFormat),
            (table.headerTextFormat, table.setHeaderTextFormat),
        ):
            text_format = read()
            text_format.setSize(spec.font_size)
            write(text_format)
    frame = QgsLayoutFrame(layout, table)
    frame.attemptResize(QgsLayoutSize(TRIAL_HEIGHT, height, MM))
    table.addFrame(frame)
    table.refresh()
    return frame


def table_size(layout: Any, spec: TableSpec, x: float, y: float, given: tuple[Any, Any]) -> tuple[float, float]:
    # Measured on a sheet of its own: a frame that is too low silently drops the last rows.
    trial = QgsPrintLayout(QgsProject.instance())
    trial.initializeDefaults()
    frame = add_table(trial, spec, TRIAL_HEIGHT)
    width, height = round(frame.multiFrame().totalSize().width() + STEP, 1), _full_height(frame)
    page_width, page_height = current_page_mm(layout)
    room = float(given[0] or page_width - x), float(given[1] or page_height - y)
    if width > room[0] or height > room[1]:
        raise ValueError(
            f"The table needs {width:g} x {height:g} mm and has {room[0]:g} x {room[1]:g} mm at ({x:g};{y:g}). "
            f"{SMALLER}"
        )
    return width, height


def _full_height(frame: Any) -> float:
    # QGIS tells the height only of rows that found no room, so the lowest frame that leaves none is searched for.
    low, high = 0, round(TRIAL_HEIGHT / STEP)
    while high - low > 1:
        middle = (low + high) // 2
        height = middle * STEP
        frame.attemptResize(QgsLayoutSize(TRIAL_HEIGHT, height, MM))
        frame.multiFrame().refresh()
        if frame.multiFrame().totalSize().height() > height + STEP / 2:
            low = middle
        else:
            high = middle
    return round(high * STEP, 1)


def remove_table(layout: Any, frame: Any) -> None:
    table = frame.multiFrame()
    table.deleteFrames()
    layout.removeMultiFrame(table)


def describe_table(frame: Any) -> dict[str, Any]:
    table = frame.multiFrame()
    layer = table.vectorLayer()
    return {
        "layer": layer.name() if layer is not None else "",
        "fields": [column.attribute() for column in table.columns()],
        "rows": len(table.contents()),
    }


def _column(spec: TableSpec, field: str, heading: str) -> QgsLayoutTableColumn:
    column = QgsLayoutTableColumn(heading)
    column.setAttribute(field)
    if spec.layer.fields().field(field).isNumeric():
        column.setHAlignment(Qt.AlignmentFlag.AlignRight)
    return column


def _row_limit(layer: QgsVectorLayer, raw: Any, filter_text: str) -> int:
    if raw is not None:
        try:
            limit = int(raw)
        except (TypeError, ValueError):
            limit = 0
        if not 1 <= limit <= MAX_ROWS:
            raise ValueError(f"limit is a number of rows from 1 to {MAX_ROWS}, got '{raw}'.")
        return limit
    request = build_request(filter_text, layer)
    request.setLimit(MAX_ROWS + 1)
    count = sum(1 for _ in layer.getFeatures(request))
    if not count:
        raise ValueError(f"Layer '{layer.name()}' has no rows for this table.")
    if count > MAX_ROWS:
        raise ValueError(f"Layer '{layer.name()}' has over {MAX_ROWS} rows for this table. {SMALLER}")
    return count


def _font_size(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        size = float(raw)
    except (TypeError, ValueError):
        size = 0.0
    if size <= 0:
        raise ValueError("font_size must be a positive number of points.")
    return size
