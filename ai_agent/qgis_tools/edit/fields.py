from contextlib import suppress
from typing import Any

from qgis.core import Qgis, QgsVectorLayer

from ai_agent.qgis_tools.common.values import plain_value, suggest_fields

VIRTUAL_FIELD = (
    "Field '{name}' is a virtual field: an expression computes it and it stores no values. "
    "Add a real field with add_field and update that one."
)
KEY_FIELD = "Field '{name}' is the layer's primary key: the source numbers the features with it and refuses a change."
JOINED_FIELD = (
    "Field '{name}' comes from a joined table, so it cannot be edited through layer '{layer}'. "
    "Update it on the joined table's own layer."
)


def check_stored_fields(layer: QgsVectorLayer, wanted: list[str]) -> None:
    names = layer.fields().names()
    unknown = sorted(name for name in wanted if name not in names)
    if unknown:
        raise ValueError(
            f"Layer '{layer.name()}' has no field(s) {', '.join(unknown)}. {suggest_fields(unknown, names)} "
            "A field added in this run exists only once applied: call apply_now first."
        )
    for name in wanted:
        refuse_unstored(layer, name)


def named(names: list[str], changes: dict[str, Any]) -> dict[str, Any]:
    # QGIS reads a field name in any letter case; the write needs the name as the layer has it.
    lowered = {name.lower(): name for name in names}
    return {name if name in names else lowered.get(str(name).lower(), name): value for name, value in changes.items()}


def refuse_unstored(layer: QgsVectorLayer, name: str) -> None:
    # Such a field passes the existence check and then fails at Apply, after the user confirmed.
    try:
        index = layer.fields().indexFromName(name)
        origin = layer.fields().fieldOrigin(index)
    except Exception:
        return
    with suppress(AttributeError, TypeError):
        if index in list(layer.primaryKeyAttributes()):
            raise ValueError(KEY_FIELD.format(name=name))
    if origin == Qgis.FieldOrigin.Expression:
        raise ValueError(VIRTUAL_FIELD.format(name=name))
    if origin == Qgis.FieldOrigin.Join:
        raise ValueError(JOINED_FIELD.format(name=name, layer=layer.name()))


def stored(layer: QgsVectorLayer, name: str, value: Any) -> Any:
    # As the field calculator does: a date reaches a date field as a date, and text as the field's type.
    try:
        return layer.fields().field(name).convertCompatible(value)
    except ValueError:
        raise
    except Exception:
        return value if value is None or isinstance(value, (str, int, float, bool)) else plain_value(value)
