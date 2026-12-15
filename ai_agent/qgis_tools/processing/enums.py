import re
from typing import Any

MIN_ENUM_WORD = 3
# What a model writes for an option QGIS words differently.
ENUM_SYNONYMS = {
    "==": "=",
    "equals": "=",
    "equal": "=",
    "!=": "≠",
    "<>": "≠",
    ">=": "≥",
    "<=": "≤",
    "float": "double",
    "real": "double",
    "str": "string",
    "bool": "boolean",
    "inside": "within",
}
# "Integer List" next to "Integer (32 bit)": the plain word means the scalar type.
LIST_WORD = "list"


def parameter_options(parameter) -> list[str]:
    try:
        options = parameter.options()
    except AttributeError:
        return []
    return [str(option) for option in options] if options else []


def uses_static_strings(parameter: Any) -> bool:
    try:
        return parameter.usesStaticStrings() is True
    except AttributeError:
        return False


def coerce_enum(parameter: Any, value: Any) -> Any:
    options = parameter_options(parameter)
    if not options:
        return value
    coerce = _static_enum_value if uses_static_strings(parameter) else _coerce_enum_value
    if isinstance(value, list):
        return [coerce(options, item) for item in value]
    return coerce(options, value)


def _static_enum_value(options: list[str], value: Any) -> Any:
    # QGIS takes these enums by their text only: an index is turned back into it.
    index = _coerce_enum_value(options, value)
    if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(options):
        return options[index]
    return value


def _coerce_enum_value(options: list[str], value: Any) -> Any:
    if isinstance(value, (bool, int)):
        return value
    text = str(value).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    lowered = ENUM_SYNONYMS.get(text.lower(), text.lower())
    for index, option in enumerate(options):
        if option.lower() == lowered:
            return index
    close = [index for index, option in enumerate(options) if _reads_as(lowered, option.lower())]
    if len(close) > 1 and LIST_WORD not in lowered:
        close = [index for index in close if not _stands_alone(LIST_WORD, options[index].lower())] or close
    return close[0] if len(close) == 1 else value


def _reads_as(text: str, option: str) -> bool:
    # "hexagon" for "Hexagon (Polygon)", "intersects" for "intersect": only a single such option is taken.
    if len(text) < MIN_ENUM_WORD:
        return False
    longer = len(option) >= MIN_ENUM_WORD and text.startswith(option)
    return option.startswith(text) or longer or _stands_alone(text, option)


def _stands_alone(text: str, option: str) -> bool:
    # A whole word or a hyphenated one: "one-to-one" in "... only (one-to-one)".
    return re.search(rf"(?<![\w-]){re.escape(text)}(?![\w-])", option) is not None
