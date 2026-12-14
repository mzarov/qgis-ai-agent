from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import Any

from qgis.core import QgsVectorLayer
from qgis.PyQt.QtCore import QMetaType

PARTIAL_COMMIT_NOTE = "The data source may already contain partial changes; inspect it before retrying."
TRUE_WORDS = frozenset({"true", "yes", "1"})
FALSE_WORDS = frozenset({"false", "no", "0"})
OPEN_EDITS = (
    "Layer '{name}' is in editing mode with a session the user opened in QGIS. Ask them to save or "
    "cancel those edits, then plan this step again."
)
NOT_EDITABLE = (
    "Layer '{name}' cannot be edited: its source is read-only or does not support this change "
    "(a delimited text file, a web service, a virtual layer). Export it to a GeoPackage with "
    "export_layer and edit that copy."
)


def refuse_uneditable(layer: Any, capability: Any, refusal: str = NOT_EDITABLE) -> None:
    # Checked while the step is queued: at Apply the user has confirmed, and the steps after a failure are skipped.
    try:
        editing = layer.isEditable() is True
    except Exception:
        editing = False
    if editing:
        raise ValueError(OPEN_EDITS.format(name=layer.name()))
    try:
        supported = layer.supportsEditing() is not False and bool(layer.dataProvider().capabilities() & capability)
    except Exception:
        return
    if not supported:
        raise ValueError(refusal.format(name=layer.name()))


def boolean_word(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    word = str(value).strip().lower()
    if word in TRUE_WORDS:
        return True
    if word in FALSE_WORDS:
        return False
    raise ValueError("not a boolean")


def fitted_value(
    layer: QgsVectorLayer,
    name: str,
    value: Any,
    where: str,
    when_null: str,
    check: Callable[[Any, Any], None] | None = None,
) -> Any:
    try:
        field = layer.fields().field(name)
        convert = field.convertCompatible
    except Exception:
        return value
    try:
        # Qt reads any text but "false" and "0" as true, "no" included.
        if isinstance(value, str) and _is_boolean(field):
            value = boolean_word(value)
        convert(value)
        if check is not None:
            check(field, value)
        return value
    except ValueError as err:
        kind = ""
        with suppress(Exception):
            kind = f" ({field.typeName()})" if field.typeName() else ""
        raise ValueError(
            f"Value {value!r} does not fit field '{name}'{kind}{where}: {err}. "
            f"Give a value of the field's type, or null to {when_null}."
        ) from None


def _is_boolean(field: Any) -> bool:
    try:
        return bool(field.type() == QMetaType.Type.Bool)
    except Exception:
        return False


@contextmanager
def edit_session(layer: QgsVectorLayer, operation: str) -> Iterator[None]:
    if layer.isEditable():
        raise ValueError(
            f"Layer '{layer.name()}' already has an active edit session. "
            "Commit or roll back those edits before applying this change."
        )
    if not layer.startEditing():
        raise ValueError(
            f"Layer '{layer.name()}' cannot be switched into editing mode. "
            "Its data source is read-only or does not support editing; use an editable copy."
        )
    commit_attempted = False
    stored = _provider_fields(layer)
    try:
        yield
        commit_attempted = True
        if not layer.commitChanges():
            reason = "; ".join(layer.commitErrors() or []) or "provider refused"
            raise ValueError(f"QGIS could not commit {operation}: {reason}.")
    except Exception as failure:
        message = str(failure).strip() or type(failure).__name__
        # The provider took a schema change before the commit failed: rollBack on that buffer crashes QGIS.
        moved = commit_attempted and _provider_fields(layer) != stored
        recovery = _close_note(layer) if moved else _rollback_note(layer)
        if commit_attempted:
            recovery = f"{recovery} {PARTIAL_COMMIT_NOTE}"
        raise ValueError(f"{message} {recovery}") from failure


def _provider_fields(layer: QgsVectorLayer) -> list[str]:
    try:
        return [str(name) for name in layer.dataProvider().fields().names()]
    except Exception:
        return []


def _close_note(layer: QgsVectorLayer) -> str:
    with suppress(Exception):
        if layer.commitChanges():
            return "The data source kept the part it had already written and the edit session was closed."
    return "The edit session is still open. Save or reload the layer in QGIS before continuing."


def _rollback_note(layer: QgsVectorLayer) -> str:
    try:
        if layer.rollBack():
            return "Uncommitted edits were discarded."
    except Exception as failure:
        reason = str(failure).strip() or type(failure).__name__
        return f"Rollback failed: {reason}. Inspect the layer's edit session before continuing."
    return "QGIS could not roll back the edit session. Inspect the layer before continuing."
