import re
from contextlib import suppress
from typing import Any

from qgis.core import QgsStyle, QgsSymbol, QgsVectorLayer
from qgis.PyQt.QtGui import QColor

from ai_agent.qgis_tools.common.layers import find_layer_by_name, is_spatial, target_reference
from ai_agent.qgis_tools.common.values import plain_value, suggest_fields

RAMPS_SHOWN = 24
NO_RANGE = (
    "Field '{field}' holds no range to draw: its values are all equal or all empty. "
    "Pick a field that varies, or style the layer with one symbol through set_symbol."
)
QUOTED_NAME = re.compile(r'^"([^"]+)"$')


def require_vector_layer(params: dict[str, Any]) -> QgsVectorLayer:
    layer = find_layer_by_name(target_reference(params))
    if not isinstance(layer, QgsVectorLayer):
        raise ValueError(f"Layer '{layer.name()}' is not a vector layer. Symbol styling applies to vector layers only.")
    if not is_spatial(layer):
        raise ValueError(f"Layer '{layer.name()}' is a table without geometry: it draws nothing, so it has no style.")
    return layer


def require_field(layer: QgsVectorLayer, field_name: str) -> str:
    # As QGIS reads a field in an expression: quoted or not, in any letter case.
    wanted = QUOTED_NAME.sub(r"\1", field_name.strip())
    names = field_names(layer)
    match = wanted if wanted in names else next((name for name in names if name.lower() == wanted.lower()), "")
    if match:
        return match
    raise ValueError(f"Layer '{layer.name()}' has no field '{wanted}'. {suggest_fields([wanted], names)}")


def field_names(layer: QgsVectorLayer) -> list[str]:
    try:
        return [field.name() for field in layer.fields()]
    except Exception:
        return []


def numeric_range(layer: QgsVectorLayer, field: str) -> tuple[float, float] | None:
    index = layer.fields().indexFromName(field)
    if index < 0:
        return None
    if not layer.fields().at(index).isNumeric():
        raise ValueError(
            f"Field '{field}' is not numeric, so neither classes nor sizes can be built on it. "
            "For text values use set_categories."
        )
    # QGIS builds classes on such a field anyway: infinite or zero-width ranges that hide every feature.
    try:
        low, high = plain_value(layer.minimumValue(index)), plain_value(layer.maximumValue(index))
        bounds = float(low if low is not None else 0), float(high if high is not None else 0)
    except Exception:
        return None
    # An all-empty field reads back as the largest float for its minimum and the smallest for its maximum.
    if low is None or high is None or not low < high:
        raise ValueError(NO_RANGE.format(field=field))
    return bounds


def resolve_ramp(name: str, fallbacks: tuple[str, ...] = ()) -> Any:
    style = QgsStyle.defaultStyle()
    available = sorted(style.colorRampNames())
    wanted = (name or "").strip()
    if wanted:
        match = next((ramp for ramp in available if ramp.lower() == wanted.lower()), "")
        if match:
            return style.colorRamp(match)
        raise ValueError(f"QGIS has no colour ramp called '{wanted}'. {describe_ramps(available)}")
    for candidate in fallbacks:
        if candidate in available:
            return style.colorRamp(candidate)
    if available:
        return style.colorRamp(available[0])
    raise ValueError("The QGIS library holds no colour ramps at all — pass the colours through colors instead.")


def describe_ramps(available: list[str]) -> str:
    if not available:
        return "The colour ramp library is empty — pass a list of colours instead of a ramp."
    shown = ", ".join(available[:RAMPS_SHOWN])
    if len(available) > RAMPS_SHOWN:
        return f"Available colour ramps (first {RAMPS_SHOWN} of {len(available)}): {shown}."
    return f"Available colour ramps: {shown}."


def base_symbol(layer: QgsVectorLayer) -> QgsSymbol:
    symbol = QgsSymbol.defaultSymbol(layer.geometryType())
    if symbol is None:
        raise ValueError(f"Could not build a symbol for layer '{layer.name()}'.")
    return symbol


def coloured_symbol(layer: QgsVectorLayer, color: QColor) -> QgsSymbol:
    symbol = base_symbol(layer)
    symbol.setColor(color)
    return symbol


def refresh(layer: QgsVectorLayer) -> None:
    with suppress(Exception):
        layer.triggerRepaint()
    with suppress(Exception):
        from qgis.utils import iface

        iface.layerTreeView().refreshLayerSymbology(layer.id())
