from contextlib import suppress
from typing import Any

from qgis.core import Qgis, QgsFeatureRequest, QgsField, QgsVectorLayer
from qgis.PyQt.QtCore import QMetaType

from ai_agent.qgis_tools.common.editing import refuse_uneditable
from ai_agent.qgis_tools.common.expressions import build_context, compile_expression
from ai_agent.qgis_tools.common.layers import find_layer_by_id, find_layer_by_name
from ai_agent.qgis_tools.common.values import suggest_fields

FIELD_TYPES = {
    "text": (QMetaType.Type.QString, 255, 0),
    "integer": (QMetaType.Type.Int, 10, 0),
    "double": (QMetaType.Type.Double, 20, 6),
    "boolean": (QMetaType.Type.Bool, 1, 0),
    "date": (QMetaType.Type.QDate, 0, 0),
    "datetime": (QMetaType.Type.QDateTime, 0, 0),
}
VIRTUAL_TYPES = {
    "text": QMetaType.Type.QString,
    "integer": QMetaType.Type.LongLong,
    "double": QMetaType.Type.Double,
    "boolean": QMetaType.Type.Bool,
    "date": QMetaType.Type.QDate,
    "datetime": QMetaType.Type.QDateTime,
}
TYPE_ALIASES = {"string": "text", "int": "integer", "float": "double", "real": "double", "bool": "boolean"}
FALLBACK_VIRTUAL_TYPE = "text"
TYPE_SAMPLE_FEATURES = 20
DATE_CLASSES = {"QDate": "date", "QDateTime": "datetime"}
MAX_NAME_CHARS = 63
SHAPEFILE_STORAGE = "ESRI Shapefile"
SHAPEFILE_NAME_BYTES = 10
FIXED_SCHEMA = (
    "The fields of layer '{name}' cannot be changed: its source is read-only or does not support this change "
    "(a delimited text file, a web service, a virtual layer). A virtual field still works: pass an expression "
    "to add_field. Otherwise export the layer to a GeoPackage with export_layer and change that copy."
)


def require_vector(layer_name: str, layer_id: str = "") -> QgsVectorLayer:
    layer = find_layer_by_id(layer_id) if layer_id else find_layer_by_name(layer_name)
    if not isinstance(layer, QgsVectorLayer):
        raise ValueError(f"Layer '{layer.name()}' is not a vector layer, it has no attribute schema.")
    return layer


def field_names(layer: QgsVectorLayer) -> list[str]:
    try:
        return list(layer.fields().names())
    except Exception:
        return []


def require_field_index(layer: QgsVectorLayer, name: str) -> int:
    wanted = (name or "").strip()
    index = layer.fields().indexFromName(wanted)
    if index < 0:
        raise ValueError(
            f"Layer '{layer.name()}' has no field '{wanted}'. {suggest_fields([wanted], field_names(layer))}"
        )
    return index


def refuse_fixed_schema(layer: QgsVectorLayer, capability: Any) -> None:
    refuse_uneditable(layer, capability, FIXED_SCHEMA)


def is_key_field(layer: QgsVectorLayer, index: int) -> bool:
    try:
        return index in list(layer.primaryKeyAttributes())
    except Exception:
        return False


def is_virtual_field(layer: QgsVectorLayer, index: int) -> bool:
    try:
        return bool(layer.fields().fieldOrigin(index) == Qgis.FieldOrigin.Expression)
    except Exception:
        return False


def _is_shapefile(layer: QgsVectorLayer) -> bool:
    try:
        return str(layer.storageType()) == SHAPEFILE_STORAGE
    except Exception:
        return False


def checked_new_name(layer: QgsVectorLayer, name: Any, stored: bool = True) -> str:
    wanted = str(name or "").strip()
    if not wanted:
        raise ValueError("The field needs a name.")
    if len(wanted) > MAX_NAME_CHARS:
        raise ValueError(f"'{wanted}' is longer than {MAX_NAME_CHARS} characters — most formats will truncate it.")
    if stored and _is_shapefile(layer) and len(wanted.encode("utf-8")) > SHAPEFILE_NAME_BYTES:
        raise ValueError(
            f"'{wanted}' does not fit a Shapefile field name, which holds {SHAPEFILE_NAME_BYTES} bytes "
            f"({SHAPEFILE_NAME_BYTES} Latin letters). Pass a shorter name, or export the layer to GeoPackage first."
        )
    # GeoPackage and most databases read names without their case: a second "Name" fails at commit.
    taken = next((name for name in field_names(layer) if name.lower() == wanted.lower()), "")
    if taken:
        raise ValueError(f"Layer '{layer.name()}' already has a field named '{taken}'.")
    return wanted


def infer_virtual_type(layer: QgsVectorLayer, expression_text: str) -> str:
    # A virtual field of the wrong type silently shows NULL, so the type follows real values.
    expression = compile_expression(expression_text, "expression", layer)
    context = build_context(layer)
    with suppress(Exception):
        expression.prepare(context)
    try:
        features = layer.getFeatures(QgsFeatureRequest().setLimit(TYPE_SAMPLE_FEATURES))
    except Exception:
        return FALLBACK_VIRTUAL_TYPE
    for feature in features:
        context.setFeature(feature)
        kind = ""
        with suppress(Exception):
            kind = value_type_name(expression.evaluate(context))
        if kind:
            return kind
    return FALLBACK_VIRTUAL_TYPE


def value_type_name(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "double"
    with suppress(Exception):
        if value.isNull():
            return ""
    return DATE_CLASSES.get(type(value).__name__, FALLBACK_VIRTUAL_TYPE)


def field_kind(kind: Any) -> str:
    wanted = str(kind or "").strip().lower()
    return TYPE_ALIASES.get(wanted, wanted)


def build_virtual_field(name: str, kind: Any) -> QgsField:
    wanted = field_kind(kind)
    if wanted not in VIRTUAL_TYPES:
        raise ValueError(f"Unknown virtual field type '{kind}'. Available: {', '.join(sorted(VIRTUAL_TYPES))}.")
    return QgsField(name, VIRTUAL_TYPES[wanted])


def build_field(name: str, kind: Any) -> QgsField:
    wanted = field_kind(kind)
    if wanted not in FIELD_TYPES:
        raise ValueError(f"Unknown field type '{kind}'. Available: {', '.join(sorted(FIELD_TYPES))}.")
    variant, length, precision = FIELD_TYPES[wanted]
    return QgsField(name, variant, "", length, precision)
