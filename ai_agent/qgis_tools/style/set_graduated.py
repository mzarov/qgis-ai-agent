import math
from typing import Any

from qgis.core import QgsGraduatedSymbolRenderer

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.common import params
from ai_agent.qgis_tools.common.layers import bind_layer_reference, layer_reference
from ai_agent.qgis_tools.common.values import plain_value
from ai_agent.qgis_tools.style.apply import (
    base_symbol,
    refresh,
    require_field,
    require_vector_layer,
    resolve_ramp,
)
from ai_agent.qgis_tools.style.legend import with_legend

MODES = {
    "equal": "EqualInterval",
    "quantile": "Quantile",
    "jenks": "Jenks",
    "pretty": "Pretty",
    "stddev": "StdDev",
}
DEFAULT_MODE = "quantile"
DEFAULT_CLASSES = 5
MIN_CLASSES = 2
MAX_CLASSES = 20
DEFAULT_RAMPS = ("Viridis", "Blues", "Spectral")
EXACT_MODE = "equal"
NO_RANGE = (
    "QGIS could not build graduated classes on field '{field}': its values are all equal or all empty. "
    "Pick a field that varies, or style the layer with set_symbol."
)
CLASS_COUNT_NOTE = (
    "{made} classes came out, not the {asked} asked for: the {mode} mode picks its own breaks. "
    "Only mode=equal always makes exactly the number given."
)


class SetGraduatedTool(BaseTool):
    name = "set_graduated"
    description = (
        "Colour a layer with graduated classes over a numeric field: split the values "
        "into classes and fill them from a ramp. Replaces the styling of the layer."
    )
    skill = "style"
    safety = SAFETY_WRITE
    egress = EGRESS_METADATA
    external_effect = False
    network_access = False
    constraints = [
        "The field must exist and hold numbers",
        f"The number of classes runs from {MIN_CLASSES} to {MAX_CLASSES}",
    ]
    examples = ["Colour the districts by population", "Graduate by area, 7 classes, Viridis"]
    params_schema = [
        params.layer_name(),
        {
            "name": "field",
            "type": "string",
            "description": "Numeric field the graduation is built on",
            "required": True,
        },
        {
            "name": "ramp",
            "type": "string",
            "description": (
                "Name of a QGIS colour ramp, for example Viridis or Reds. Without it a "
                "sensible default is used; an unknown name comes back with the available list."
            ),
            "required": False,
        },
        {
            "name": "classes",
            "type": "integer",
            "description": f"How many classes, {DEFAULT_CLASSES} by default",
            "required": False,
        },
        {
            "name": "mode",
            "type": "string",
            "enum": sorted(MODES),
            "description": (
                "How to split: quantile for an equal number of features per class, equal "
                "for equal intervals, jenks for natural breaks, pretty for round numbers, "
                "stddev for standard deviation."
            ),
            "required": False,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = require_vector_layer(params)
        field = require_field(layer, (params.get("field") or "").strip())
        _require_numeric(layer, field)
        _require_range(layer, field)
        prepared = bind_layer_reference(params, layer)
        prepared["field"] = field
        prepared["classes"] = _class_count(params.get("classes"))
        prepared["mode"] = _mode_name(params.get("mode"))
        resolve_ramp(params.get("ramp") or "", DEFAULT_RAMPS)
        return prepared

    def summarize_call(self, params: dict[str, Any]) -> str:
        layer_name = (params.get("layer_name") or "").strip()
        classes = params.get("classes") or DEFAULT_CLASSES
        return tr("Graduating '{0}' by '{1}', classes: {2}.").format(layer_name, params.get("field", ""), classes)

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = require_vector_layer(params)
        field = params.get("field") or ""
        classes = _class_count(params.get("classes"))
        mode = _mode_name(params.get("mode"))
        _require_range(layer, field)
        renderer = QgsGraduatedSymbolRenderer.createRenderer(
            layer,
            field,
            classes,
            getattr(QgsGraduatedSymbolRenderer, MODES[mode]),
            base_symbol(layer),
            resolve_ramp(params.get("ramp") or "", DEFAULT_RAMPS),
        )
        if renderer is None:
            raise ValueError(NO_RANGE.format(field=field))
        _round_labels(renderer)
        layer.setRenderer(renderer)
        refresh(layer)
        made = len(renderer.ranges())
        payload = {
            **layer_reference(layer),
            "renderer": "graduatedSymbol",
            "class_attribute": field,
            "class_count": made,
            "mode": mode,
        }
        if made != classes and mode != EXACT_MODE:
            payload["note"] = CLASS_COUNT_NOTE.format(made=made, asked=classes, mode=mode)
        return with_legend(payload, layer)


def _round_labels(renderer: Any) -> None:
    widths = [item.upperValue() - item.lowerValue() for item in renderer.ranges()]
    narrowest = min((width for width in widths if width > 0), default=0)
    if not narrowest:
        return
    method = renderer.classificationMethod()
    method.setLabelPrecision(max(0, 1 - math.floor(math.log10(narrowest))))
    method.setLabelTrimTrailingZeroes(True)
    renderer.updateRangeLabels()


def _require_numeric(layer: Any, field: str) -> None:
    index = layer.fields().indexFromName(field)
    if index < 0:
        return
    if not layer.fields().at(index).isNumeric():
        raise ValueError(
            f"Field '{field}' is not numeric, so graduated classes cannot be built on it. "
            "For text values use set_categories."
        )


def _require_range(layer: Any, field: str) -> None:
    # QGIS builds classes on such a field anyway: infinite or zero-width ranges that hide every feature.
    try:
        index = layer.fields().indexFromName(field)
        low, high = plain_value(layer.minimumValue(index)), plain_value(layer.maximumValue(index))
        float(low if low is not None else 0), float(high if high is not None else 0)
    except Exception:
        return
    # An all-empty field reads back as the largest float for its minimum and the smallest for its maximum.
    if low is None or high is None or not low < high:
        raise ValueError(NO_RANGE.format(field=field))


def _class_count(value: Any) -> int:
    if value is None:
        return DEFAULT_CLASSES
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"The number of classes is a whole number from {MIN_CLASSES} to {MAX_CLASSES}.") from None
    if number < MIN_CLASSES or number > MAX_CLASSES:
        raise ValueError(f"The number of classes must run from {MIN_CLASSES} to {MAX_CLASSES}.")
    return number


def _mode_name(value: Any) -> str:
    name = (str(value or DEFAULT_MODE)).strip().lower()
    if name not in MODES:
        raise ValueError(f"Unknown split mode '{value}'. Available: {', '.join(sorted(MODES))}.")
    return name
