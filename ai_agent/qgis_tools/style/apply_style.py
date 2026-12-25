import os
from typing import Any

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.common import params
from ai_agent.qgis_tools.common.layers import (
    bind_layer_reference,
    find_layer_by_name,
    layer_identifier,
    layer_reference,
    target_reference,
)
from ai_agent.qgis_tools.common.renderers import renderer_type
from ai_agent.qgis_tools.style.apply import refresh
from ai_agent.qgis_tools.style.legend import with_legend
from ai_agent.qgis_tools.style.style_file import apply_style, check_fits, style_of_file, style_of_layer

ONE_SOURCE = "Give either from_layer, a layer to copy the style of, or path, a .qml file."


class ApplyStyleTool(BaseTool):
    name = "apply_style"
    description = (
        "Give a layer a ready style: the one of another layer in the project, or one saved in a .qml file. "
        "Takes the symbols, labels, opacity and scale limits; the layer's data, name and forms stay."
    )
    skill = "style"
    safety = SAFETY_WRITE
    egress = EGRESS_METADATA
    external_effect = False
    network_access = False
    constraints = ["The geometry must match, and the fields the style uses must be in the layer"]
    examples = ["Style the new districts like the old ones", "Apply /maps/roads.qml to the roads"]
    params_schema = [
        params.layer_name(),
        {
            "name": "from_layer",
            "type": "string",
            "description": "Layer whose style is copied",
            "required": False,
        },
        {"name": "path", "type": "string", "description": "Style file, .qml", "required": False},
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = find_layer_by_name(target_reference(params))
        if bool(params.get("from_layer")) == bool(params.get("path")):
            raise ValueError(ONE_SOURCE)
        check_fits(layer, _style(params))
        prepared = bind_layer_reference(params, layer)
        if params.get("from_layer"):
            prepared["from_layer"] = layer_identifier(find_layer_by_name(str(params["from_layer"])))
        return prepared

    def summarize_call(self, params: dict[str, Any]) -> str:
        source = str(params.get("from_layer") or params.get("path") or "")
        return tr("Giving '{0}' the style of {1}.").format((params.get("layer_name") or "").strip(), source)

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = find_layer_by_name(target_reference(params))
        document = _style(params)
        check_fits(layer, document)
        apply_style(layer, document)
        refresh(layer)
        return with_legend({**layer_reference(layer), "renderer": renderer_type(layer)}, layer)


def _style(params: dict[str, Any]) -> Any:
    if params.get("from_layer"):
        return style_of_layer(find_layer_by_name(str(params["from_layer"])))
    return style_of_file(os.path.expanduser(str(params.get("path") or "").strip()))
