from typing import Any

from qgis.core import Qgis, QgsProperty, QgsSizeScaleTransformer, QgsSymbol
from qgis.PyQt.QtCore import Qt

from ai_agent.qgis_tools.common.colors import parse_color
from ai_agent.qgis_tools.common.properties import KIND_COLOR, KIND_ENUM, StyleProperty
from ai_agent.qgis_tools.style.apply import base_symbol, numeric_range, require_field
from ai_agent.qgis_tools.style.symbol_catalogue import (
    BRUSH_STYLES,
    PEN_STYLES,
    SHAPES,
    SIZE_FIELD,
    SIZE_MAX,
    SIZE_MIN,
    SYMBOLS,
    TARGET_LAYER,
    TARGET_SIZE,
    TARGET_SYMBOL,
)

ENUM_SOURCES = {
    "shape": (SHAPES, lambda name: getattr(Qgis.MarkerShape, name)),
    "stroke_style": (PEN_STYLES, lambda name: getattr(Qt.PenStyle, name)),
    "fill_style": (BRUSH_STYLES, lambda name: getattr(Qt.BrushStyle, name)),
}
# A simple line keeps a stroke colour it never draws: on lines it is reported, not claimed.
NOT_ON_LINES = frozenset({"stroke_color"})
POINT_SIZES = (2.0, 10.0)
LINE_WIDTHS = (0.3, 3.0)
DEFAULT_GROWTH = 4
NOT_APPLICABLE = (
    "does not apply to the '{geometry}' geometry of the layer: {listed}. "
    "This is not an error — the rest was applied; there is no need to repeat the call."
)


def build_symbol(layer: Any, properties: dict[str, Any]) -> tuple[QgsSymbol, dict[str, Any]]:
    symbol = base_symbol(layer)
    landed: set[str] = set()
    _run(symbol, SYMBOLS.targeted(properties, TARGET_SYMBOL), landed)
    layered = SYMBOLS.targeted(properties, TARGET_LAYER)
    if _is_line(symbol):
        layered = [(prop, value) for prop, value in layered if prop.name not in NOT_ON_LINES]
    for index in range(_layer_count(symbol)):
        _run(symbol.symbolLayer(index), layered, landed)
    _run_size(symbol, layer, properties, landed)
    asked = [key for key in properties if key in SYMBOLS.by_name]
    return symbol, {
        "applied": sorted(key for key in asked if key in landed),
        "skipped": sorted(key for key in asked if key not in landed),
    }


def checked_properties(layer: Any, raw: dict[str, Any]) -> dict[str, Any]:
    properties = SYMBOLS.coerce_all(raw)
    if not SYMBOLS.mentions(properties, TARGET_SIZE):
        return properties
    if not properties.get(SIZE_FIELD):
        raise ValueError(f"{SIZE_MIN} and {SIZE_MAX} need {SIZE_FIELD}: the numeric field the size grows with.")
    properties[SIZE_FIELD] = require_field(layer, properties[SIZE_FIELD])
    numeric_range(layer, properties[SIZE_FIELD])
    properties.pop("size", None)
    smallest, largest = _sizes(properties, POINT_SIZES)
    if smallest >= largest:
        raise ValueError(f"{SIZE_MIN} must be below {SIZE_MAX}, got {smallest:g} and {largest:g}.")
    return properties


def _run_size(symbol: QgsSymbol, layer: Any, properties: dict[str, Any], landed: set[str]) -> None:
    line = _is_line(symbol)
    set_size = getattr(symbol, "setDataDefinedWidth" if line else "setDataDefinedSize", None)
    values = numeric_range(layer, properties[SIZE_FIELD]) if properties.get(SIZE_FIELD) else None
    if set_size is None or values is None:
        return
    grown = QgsProperty.fromField(properties[SIZE_FIELD])
    # A reader compares the areas of points, and the widths of lines.
    kind = QgsSizeScaleTransformer.ScaleType.Linear if line else QgsSizeScaleTransformer.ScaleType.Area
    sizes = _sizes(properties, LINE_WIDTHS if line else POINT_SIZES)
    grown.setTransformer(QgsSizeScaleTransformer(kind, *values, *sizes))
    # A legend draws the symbol without a feature: the plain transformer gives it size 0, an empty space.
    set_size(QgsProperty.fromExpression(f"if(@id IS NULL, {sum(sizes) / 2:g}, {grown.asExpression()})"))
    landed.update(key for key in (SIZE_FIELD, SIZE_MIN, SIZE_MAX) if key in properties)


def unsized(layer: Any, field: str) -> dict[str, Any]:
    empty = layer.aggregate(Qgis.Aggregate.CountMissing, field)[0]
    if not empty:
        return {}
    return {"not_drawn": int(empty), "not_drawn_note": f"These features have no value in '{field}', so no size."}


def _sizes(properties: dict[str, Any], default: tuple[float, float]) -> tuple[float, float]:
    # One bound given far from the defaults must not cross the other.
    given_min, given_max = properties.get(SIZE_MIN), properties.get(SIZE_MAX)
    smallest = given_min if given_min is not None else min(default[0], (given_max or default[1]) / DEFAULT_GROWTH)
    largest = given_max if given_max is not None else max(default[1], smallest * DEFAULT_GROWTH)
    return float(smallest), float(largest)


def _run(subject: Any, pairs: list[tuple[StyleProperty, Any]], landed: set[str]) -> None:
    for prop, value in pairs:
        try:
            prop.apply(subject, native(prop, value))
        except (AttributeError, TypeError):
            continue
        landed.add(prop.name)


def native(prop: StyleProperty, value: Any) -> Any:
    if prop.kind == KIND_COLOR:
        return parse_color(value, f"Property '{prop.name}'")
    if prop.kind == KIND_ENUM:
        mapping, resolve = ENUM_SOURCES[prop.name]
        return resolve(mapping[value])
    return value


def note_for(skipped: list[str], geometry: str) -> str:
    if not skipped:
        return ""
    return NOT_APPLICABLE.format(geometry=geometry, listed=", ".join(skipped))


def _is_line(symbol: QgsSymbol) -> bool:
    try:
        return bool(symbol.type() == Qgis.SymbolType.Line)
    except Exception:
        return False


def _layer_count(symbol: QgsSymbol) -> int:
    try:
        return int(symbol.symbolLayerCount())
    except Exception:
        return 0
