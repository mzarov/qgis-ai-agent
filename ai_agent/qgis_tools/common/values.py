import difflib
from typing import Any

from qgis.core import QgsMapLayer
from qgis.PyQt.QtCore import QDate, QDateTime, Qt, QTime

MAX_LISTED_FIELDS = 25
CLOSE_MATCH_CUTOFF = 0.6
MAX_VALUE_CHARS = 120
ALL_FIELDS = "*"
FIELD_SEPARATOR = ","


def plain_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    try:
        if value.isNull():
            return None
    except AttributeError:
        pass
    # The text QGIS itself gives these, so a category or a comparison built on it matches the field.
    if isinstance(value, QDate):
        return value.toString(Qt.DateFormat.ISODate)
    if isinstance(value, (QDateTime, QTime)):
        return value.toString(Qt.DateFormat.ISODateWithMs)
    return str(value)


def clamp_limit(raw: Any, default: int, maximum: int, minimum: int = 1) -> int:
    try:
        value = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(value, maximum))


def short_value(value: Any) -> Any:
    if not isinstance(value, str) or len(value) <= MAX_VALUE_CHARS:
        return value
    return value[:MAX_VALUE_CHARS] + "…"


def wanted_fields(layer: QgsMapLayer, raw: Any) -> list[str] | None:
    if not isinstance(raw, list) or not raw:
        return None
    available = list(layer.fields().names())
    wanted = [_field_as_written(part, available) for name in raw for part in _named(str(name), available)]
    if ALL_FIELDS in wanted:
        return None
    unknown = [name for name in wanted if name not in available]
    if unknown:
        listed = ", ".join(repr(name) for name in unknown)
        raise ValueError(f"No field named {listed}. {suggest_fields(unknown, available)}")
    return wanted


def _named(text: str, available: list[str]) -> list[str]:
    if text in available or FIELD_SEPARATOR not in text:
        return [text.strip()]
    return [part.strip() for part in text.split(FIELD_SEPARATOR) if part.strip()]


def _field_as_written(name: str, available: list[str]) -> str:
    same = [field for field in available if field.lower() == name.lower()]
    return same[0] if name not in available and len(same) == 1 else name


def suggest_fields(unknown: list[str], available: list[str]) -> str:
    close: list[str] = []
    for name in unknown:
        close.extend(difflib.get_close_matches(name, available, n=3, cutoff=CLOSE_MATCH_CUTOFF))
    if close:
        return "Similar fields: " + ", ".join(dict.fromkeys(close)) + "."
    ordered = sorted(available)
    shown = ", ".join(ordered[:MAX_LISTED_FIELDS])
    if len(ordered) > MAX_LISTED_FIELDS:
        return (
            f"First {MAX_LISTED_FIELDS} fields: {shown}. "
            f"There are {len(ordered)} fields in total, call describe_layer for the full list."
        )
    return f"Available fields: {shown}."
