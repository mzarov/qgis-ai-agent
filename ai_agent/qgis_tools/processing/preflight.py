import re
from typing import Any

from qgis.core import Qgis, QgsMapLayer, QgsRasterLayer, QgsVectorLayer

from ai_agent.qgis_tools.common.expressions import compile_expression
from ai_agent.qgis_tools.processing.utils import EXPRESSION_TYPE, ITEM_EXPRESSION_KEYS, resolve_layer

FIELD_TYPE = "field"
FIELD_SEPARATOR = ";"
COMMA = ","
# The raster calculator reads an unquoted dem@1 as a syntax error and says only "Error parsing formula".
BARE_BAND = re.compile(r'(?<!["\w.])[\w.]+@\d+\b(?!")')
BARE_BAND_ERROR = 'A raster band in {name} goes in double quotes: "{band}". The formula was: {text}'
LAYER_KINDS: dict[str, tuple[type, str]] = {
    "raster": (QgsRasterLayer, "raster"),
    "source": (QgsVectorLayer, "vector"),
    "vector": (QgsVectorLayer, "vector"),
}


def check_layer_kinds(algorithm: Any, arguments: dict[str, Any]) -> None:
    for parameter in algorithm.parameterDefinitions():
        wanted = LAYER_KINDS.get(str(parameter.type()).lower())
        layer = resolve_layer(arguments.get(parameter.name())) if wanted else None
        if layer is None or wanted is None or isinstance(layer, wanted[0]):
            continue
        raise ValueError(
            f"Layer '{layer.name()}' is not a {wanted[1]} layer: {parameter.name()} of {algorithm.id()} "
            f"takes a {wanted[1]} layer."
        )


def match_fields(algorithm: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    matched = dict(arguments)
    for parameter in algorithm.parameterDefinitions():
        name = parameter.name()
        layer = _parent_layer(parameter, arguments)
        if str(parameter.type()).lower() != FIELD_TYPE or layer is None or not matched.get(name):
            continue
        value = matched[name]
        if isinstance(value, (list, tuple)):
            matched[name] = [_field_name(layer, item, name) for item in value]
        elif isinstance(value, str) and _comma_separated(parameter, layer, value):
            matched[name] = [_field_name(layer, item.strip(), name) for item in value.split(COMMA) if item.strip()]
        elif isinstance(value, str) and FIELD_SEPARATOR not in value:
            matched[name] = _field_name(layer, value, name)
    return matched


def _comma_separated(parameter: Any, layer: QgsVectorLayer, value: str) -> bool:
    try:
        several = parameter.allowMultiple() is True
    except AttributeError:
        return False
    return several and COMMA in value and value not in layer.fields().names()


def _field_name(layer: QgsVectorLayer, wanted: Any, parameter_name: str) -> Any:
    names = list(layer.fields().names())
    if not isinstance(wanted, str) or wanted in names:
        return wanted
    same = [name for name in names if name.lower() == wanted.strip().lower()]
    if len(same) == 1:
        return same[0]
    raise ValueError(
        f"Field not found: '{wanted}' in layer '{layer.name()}' ({parameter_name}). Its fields are: {', '.join(names)}."
    )


def check_expressions(algorithm: Any, arguments: dict[str, Any]) -> None:
    for parameter in algorithm.parameterDefinitions():
        name = parameter.name()
        kind = str(parameter.type()).lower()
        value = arguments.get(name)
        layer = _parent_layer(parameter, arguments)
        if kind == EXPRESSION_TYPE and isinstance(value, str) and value.strip() and _is_qgis_expression(parameter):
            compile_expression(value, name, layer)
        elif kind == EXPRESSION_TYPE and isinstance(value, str) and BARE_BAND.search(value):
            band = BARE_BAND.search(value).group(0)
            raise ValueError(BARE_BAND_ERROR.format(name=name, band=band, text=value))
        elif kind in ITEM_EXPRESSION_KEYS and isinstance(value, list):
            key = ITEM_EXPRESSION_KEYS[kind]
            for item in value:
                if isinstance(item, dict) and isinstance(item.get(key), str) and item[key].strip():
                    compile_expression(item[key], name, layer)


def _is_qgis_expression(parameter: Any) -> bool:
    # The raster calculator and point clouds read their own syntax under the same parameter type.
    try:
        return parameter.expressionType() == Qgis.ExpressionType.Qgis
    except AttributeError:
        return True


def _parent_layer(parameter: Any, arguments: dict[str, Any]) -> QgsVectorLayer | None:
    try:
        parent = parameter.parentLayerParameterName() or ""
    except AttributeError:
        return None
    layer: QgsMapLayer | None = resolve_layer(arguments.get(parent)) if parent else None
    return layer if isinstance(layer, QgsVectorLayer) else None
