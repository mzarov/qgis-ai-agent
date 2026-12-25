from typing import Any

from qgis.PyQt.QtGui import QPainter

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.common import params
from ai_agent.qgis_tools.common.layers import (
    bind_layer_reference,
    find_layer_by_name,
    layer_reference,
    pinned_layer,
    target_reference,
)
from ai_agent.qgis_tools.style.apply import refresh

NORMAL = "normal"
# As the QGIS dialog names them.
BLEND_MODES = {
    NORMAL: "SourceOver",
    "lighten": "Lighten",
    "screen": "Screen",
    "dodge": "ColorDodge",
    "addition": "Plus",
    "darken": "Darken",
    "multiply": "Multiply",
    "burn": "ColorBurn",
    "overlay": "Overlay",
    "soft_light": "SoftLight",
    "hard_light": "HardLight",
    "difference": "Difference",
    "subtract": "Exclusion",
}


class SetBlendModeTool(BaseTool):
    name = "set_blend_mode"
    description = (
        "Set how a layer's colours mix with the layers below it, e.g. multiply to lay a hillshade over a coloured map. "
        "Works for vector and raster layers and leaves the rest of the styling alone."
    )
    skill = "style"
    safety = SAFETY_WRITE
    egress = EGRESS_METADATA
    external_effect = False
    network_access = False
    constraints = ["A layer with this name must exist in the project"]
    examples = ["Multiply the hillshade with the layers below", "Put the blending back to normal"]
    params_schema = [
        params.layer_name(),
        {
            "name": "mode",
            "type": "string",
            "enum": list(BLEND_MODES),
            "description": "Blending mode",
            "required": True,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = find_layer_by_name(target_reference(params))
        prepared = bind_layer_reference(params, layer)
        prepared["mode"] = _checked_mode(params.get("mode"))
        return prepared

    def summarize_call(self, params: dict[str, Any]) -> str:
        layer_name = (params.get("layer_name") or "").strip()
        return tr("Setting the blending of '{0}' to {1}.").format(layer_name, str(params.get("mode") or "").strip())

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = find_layer_by_name(target_reference(params))
        mode = _checked_mode(params.get("mode"))
        layer.setBlendMode(getattr(QPainter.CompositionMode, f"CompositionMode_{BLEND_MODES[mode]}"))
        refresh(layer)
        return {**layer_reference(layer), "mode": mode}

    def confirm_applied(self, params: dict[str, Any], payload: dict[str, Any]) -> bool | None:
        layer = pinned_layer(params)
        return layer is not None and blend_mode(layer) == params.get("mode")


def blend_mode(layer: Any) -> str:
    try:
        current = layer.blendMode().name.removeprefix("CompositionMode_")
    except Exception:
        return NORMAL
    return next((name for name, member in BLEND_MODES.items() if member == current), current)


def _checked_mode(raw: Any) -> str:
    mode = str(raw or "").strip().lower().replace(" ", "_").replace("-", "_")
    if mode not in BLEND_MODES:
        raise ValueError(f"Unknown blending mode '{raw}'. Available: {', '.join(BLEND_MODES)}.")
    return mode
