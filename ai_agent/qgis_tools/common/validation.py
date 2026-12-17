import json
from collections.abc import Iterable
from typing import Any

JSON_KINDS = ("object", "array")
BOOLEAN_WORDS = {"true": True, "false": False}
LAYER_NAME, LAYER_ID = "layer_name", "layer_id"
# The names a model reaches for first; a tool adds its own in `argument_aliases`.
COMMON_ALIASES = {"layer": LAYER_NAME, "field": "field_name"}


def rename_aliases(params: dict[str, Any], schema: Iterable[dict[str, Any]], aliases: dict[str, str]) -> None:
    if not isinstance(params, dict):
        return
    known = {parameter.get("name") for parameter in schema}
    for alias, name in {**COMMON_ALIASES, **aliases}.items():
        if alias in params and alias not in known and name in known and params.get(name) is None:
            params[name] = params.pop(alias)


def validate_parameters(params: dict[str, Any], schema: Iterable[dict[str, Any]]) -> None:
    if not isinstance(params, dict):
        raise ValueError("Tool arguments must be an object of key-value pairs.")
    for parameter in schema:
        name = parameter.get("name")
        if not name or name not in params or params[name] is None:
            continue
        kind = parameter.get("type", "string")
        if kind in JSON_KINDS and isinstance(params[name], str):
            # Some models send an object as its JSON text: the call keeps the parsed value.
            params[name] = _parsed(params[name])
        params[name] = _read_loosely(params[name], parameter)
        if not _matches_type(params[name], kind):
            raise ValueError(f"Parameter '{name}' must be {'an' if kind[0] in 'aeio' else 'a'} {kind}.")


def check_argument_names(tool_name: str, params: dict[str, Any], schema: Iterable[dict[str, Any]]) -> None:
    parameters = [parameter for parameter in schema if parameter.get("name")]
    known = [parameter["name"] for parameter in parameters]
    required = [parameter["name"] for parameter in parameters if parameter.get("required")]
    given = {name for name, value in params.items() if value is not None}
    missing = [name for name in required if name not in given and not (name == LAYER_NAME and LAYER_ID in given)]
    unknown = [str(name) for name in params if name not in (*known, LAYER_ID) and not str(name).startswith("_")]
    # Only together: an extra argument alone is harmless, and a tool words a plain omission better itself.
    if missing and unknown:
        listed = ", ".join(f"{name} (required)" if name in required else name for name in known)
        raise ValueError(
            f"{tool_name} has no argument {', '.join(repr(name) for name in unknown)}, "
            f"and it needs {', '.join(missing)}. Its arguments: {listed}."
        )


def _read_loosely(value: Any, parameter: dict[str, Any]) -> Any:
    kind = parameter.get("type", "string")
    if kind == "string" and isinstance(value, list) and _is_one_line(value):
        return ", ".join(str(item) for item in value)
    if not isinstance(value, str):
        return value
    if kind == "boolean":
        return BOOLEAN_WORDS.get(value.strip().lower(), value)
    if kind == "array" and (parameter.get("items") or {}).get("type") == "string" and value.strip():
        return [value]
    return value


def _is_one_line(items: list[Any]) -> bool:
    # One item, or several bare words and numbers: lines of code or of a query are never joined.
    if not items or not all(isinstance(item, (str, int, float)) and not isinstance(item, bool) for item in items):
        return False
    return len(items) == 1 or all(len(str(item).split()) == 1 for item in items)


def _parsed(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text


def _matches_type(value: Any, kind: str) -> bool:
    if kind == "string":
        return isinstance(value, str)
    if kind == "object":
        return isinstance(value, dict)
    if kind == "array":
        return isinstance(value, (list, tuple))
    if kind == "boolean":
        return isinstance(value, bool)
    if kind in ("number", "integer"):
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return False
        try:
            int(value) if kind == "integer" else float(value)
        except (TypeError, ValueError, OverflowError):
            return False
    return True
