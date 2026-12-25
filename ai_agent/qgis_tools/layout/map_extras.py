import math
from contextlib import suppress
from typing import Any

from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsLayoutItemMapGrid, QgsProject
from qgis.PyQt.QtGui import QColor

from ai_agent.qgis_tools.layout.items import ITEM_MAP, find_item, item_handle, item_kind

OVERVIEW, GRID = "overview_of", "grid"
GRID_KEYS = ("interval", "crs", "labels")
DEGREES = "EPSG:4326"
LINES_PER_MAP = 5
MINUTES = (1, 2, 5, 10, 15, 20, 30)
WHOLE_DEGREES = (1, 2, 5, 10, 15, 30)
PLAIN_STEPS = (1, 2, 5, 10)
MINUTES_IN_DEGREE = 60
SECONDS_IN_DEGREE = 3600
GRID_COLOR = QColor(90, 90, 90)
GRID_WIDTH_MM = 0.15
LABEL_POINTS = 7
MIN_SPACING_MM, MAX_SPACING_MM = 25.0, 60.0
DECIMALS = 3
WHOLE = 1e-6
WIDER = 2
UNMARKED = "This map covers the area of '{other}' but does not mark it. An overview map needs {key}: '{other}'."


def check_extras(properties: dict[str, Any], own_id: str = "") -> None:
    # The other map may still be queued in this batch: the link itself is checked when the step runs.
    if properties.get(OVERVIEW) and str(properties[OVERVIEW]).strip() == own_id:
        raise ValueError(f"{OVERVIEW} names another map of the layout: the one whose area this map marks.")
    _grid_spec(properties.get(GRID))


def apply_extras(layout: Any, item: Any, properties: dict[str, Any]) -> None:
    if properties.get(OVERVIEW):
        item.overview().setLinkedMap(_overview_map(layout, properties))
        item.overview().setEnabled(True)
    if GRID in properties:
        _apply_grid(item, _grid_spec(properties[GRID]))
    item.update()


def describe_extras(item: Any) -> dict[str, Any]:
    shown = item.extent()
    described: dict[str, Any] = {
        "scale": round(item.scale()),
        "shows": [round(edge, 4) for edge in (shown.xMinimum(), shown.yMinimum(), shown.xMaximum(), shown.yMaximum())],
    }
    if item.overviews().size() and item.overview().linkedMap() is not None:
        described[OVERVIEW] = item.overview().linkedMap().id()
    described.update(unmarked_map(item))
    if item.grids().size() and item.grid().enabled():
        grid = item.grid()
        described[GRID] = {"interval": grid.intervalX(), "crs": grid.crs().authid(), "labels": grid.annotationEnabled()}
        if _is_dynamic(grid):
            described[GRID]["interval"] = "auto"
    if item.atlasDriven():
        described["follows_atlas"] = True
    return described


def unmarked_map(item: Any) -> dict[str, Any]:
    if item.overviews().size() and item.overview().linkedMap() is not None:
        return {}
    for other in item.layout().items():
        if item_kind(other) != ITEM_MAP or other is item or other.scale() * WIDER > item.scale():
            continue
        to_item = QgsCoordinateTransform(other.crs(), item.crs(), QgsProject.instance())
        with suppress(Exception):
            if item.extent().contains(to_item.transformBoundingBox(other.extent())):
                return {"note": UNMARKED.format(other=item_handle(other), key=OVERVIEW)}
    return {}


def has_fixed_grid(item: Any) -> bool:
    return bool(item.grids().size() and item.grid().enabled() and not _is_dynamic(item.grid()))


def _is_dynamic(grid: Any) -> bool:
    return bool(grid.units() == QgsLayoutItemMapGrid.DynamicPageSizeBased)


def _overview_map(layout: Any, properties: dict[str, Any]) -> Any:
    wanted = str(properties[OVERVIEW]).strip()
    found = find_item(layout, wanted)
    if item_kind(found) != ITEM_MAP:
        raise ValueError(f"Item '{wanted}' is a {item_kind(found)}, not a map.")
    return found


def _grid_spec(raw: Any) -> dict[str, Any] | None:
    if raw is None or raw is False:
        return None
    given = {} if raw is True else raw
    if not isinstance(given, dict) or any(key not in GRID_KEYS for key in given):
        raise ValueError(
            'grid is true, false or an object such as {"interval": 0.1, "crs": "EPSG:4326", "labels": true}.'
        )
    crs = QgsCoordinateReferenceSystem(str(given.get("crs") or DEGREES))
    if not crs.isValid():
        raise ValueError(f"QGIS does not know the CRS '{given.get('crs')}' of the grid. Give a code such as {DEGREES}.")
    interval = given.get("interval")
    if interval is not None:
        try:
            interval = float(interval)
        except (TypeError, ValueError):
            interval = 0.0
        if interval <= 0:
            raise ValueError("The grid's interval is a positive number in the units of its crs: 0.1 for degrees.")
    return {"crs": crs, "interval": interval, "labels": given.get("labels") is not False}


def _apply_grid(item: Any, spec: dict[str, Any] | None) -> None:
    grid = item.grid()
    grid.setEnabled(spec is not None)
    if spec is None:
        return
    grid.setCrs(spec["crs"])
    grid.setGridLineColor(GRID_COLOR)
    grid.setGridLineWidth(GRID_WIDTH_MM)
    grid.setAnnotationEnabled(spec["labels"])
    text_format = grid.annotationTextFormat()
    text_format.setSize(LABEL_POINTS)
    grid.setAnnotationTextFormat(text_format)
    # Level text on the sides runs over the page edge.
    for side in (QgsLayoutItemMapGrid.Left, QgsLayoutItemMapGrid.Right):
        grid.setAnnotationDirection(QgsLayoutItemMapGrid.Vertical, side)
        grid.setAnnotationDisplay(QgsLayoutItemMapGrid.LatitudeOnly, side)
    # A line that runs along the frame would write its label on the side all the way.
    for side in (QgsLayoutItemMapGrid.Top, QgsLayoutItemMapGrid.Bottom):
        grid.setAnnotationDisplay(QgsLayoutItemMapGrid.LongitudeOnly, side)
    geographic = spec["crs"].isGeographic()
    if spec["interval"] is None and item.atlasDriven():
        # Every page of an atlas has its own scale.
        grid.setUnits(QgsLayoutItemMapGrid.DynamicPageSizeBased)
        grid.setMinimumIntervalWidth(MIN_SPACING_MM)
        grid.setMaximumIntervalWidth(MAX_SPACING_MM)
        _label_as(grid, QgsLayoutItemMapGrid.DecimalWithSuffix, DECIMALS if geographic else 0)
        return
    interval = spec["interval"] or _interval(item, spec["crs"])
    grid.setUnits(QgsLayoutItemMapGrid.MapUnit)
    grid.setIntervalX(interval)
    grid.setIntervalY(interval)
    if not geographic:
        _label_as(grid, QgsLayoutItemMapGrid.Decimal, _decimals(interval))
    elif _is_whole(interval * MINUTES_IN_DEGREE):
        _label_as(grid, QgsLayoutItemMapGrid.DegreeMinute, 0)
    elif _is_whole(interval * SECONDS_IN_DEGREE):
        _label_as(grid, QgsLayoutItemMapGrid.DegreeMinuteSecond, 0)
    else:
        _label_as(grid, QgsLayoutItemMapGrid.DecimalWithSuffix, _decimals(interval))


def _label_as(grid: Any, annotation_format: Any, precision: int) -> None:
    grid.setAnnotationFormat(annotation_format)
    grid.setAnnotationPrecision(precision)


def _interval(item: Any, crs: QgsCoordinateReferenceSystem) -> float:
    extent = QgsCoordinateTransform(item.crs(), crs, QgsProject.instance()).transformBoundingBox(item.extent())
    rough = max(extent.width(), extent.height()) / LINES_PER_MAP
    if not crs.isGeographic():
        return _nearest(rough, _plain(rough))
    if rough >= 1:
        return _nearest(rough, WHOLE_DEGREES)
    per_degree = MINUTES_IN_DEGREE if rough * MINUTES_IN_DEGREE >= 1 else SECONDS_IN_DEGREE
    return _nearest(rough * per_degree, MINUTES) / per_degree


def _plain(rough: float) -> tuple[float, ...]:
    power = 10.0 ** math.floor(math.log10(rough))
    return tuple(step * power for step in PLAIN_STEPS)


def _nearest(rough: float, steps: tuple[float, ...]) -> float:
    return float(min(steps, key=lambda step: abs(math.log(step / rough))))


def _is_whole(value: float) -> bool:
    return abs(value - round(value)) < WHOLE and round(value) > 0


def _decimals(interval: float) -> int:
    return next((places for places in range(6) if _is_whole(interval * 10**places)), 6)
