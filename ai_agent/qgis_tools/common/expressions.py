import re
from contextlib import suppress
from typing import Any

from qgis.core import (
    QgsExpression,
    QgsExpressionContext,
    QgsExpressionContextUtils,
    QgsFeatureRequest,
)

from ai_agent.qgis_tools.common.layers import COUNTABLE_PROVIDERS
from ai_agent.qgis_tools.common.values import plain_value, suggest_fields

ORDER_BY_PREFIX = re.compile(r"^order\s+by\s+", re.IGNORECASE)
# Empty values go last already.
NULLS_LAST_SUFFIX = re.compile(r"\s+nulls\s+last\s*$", re.IGNORECASE)
DESCENDING_MARKERS = ("desc", "descending")
ASCENDING_MARKERS = ("asc", "ascending")
SPECIAL_COLUMNS = {"*", "$geometry", "$id", "$area", "$length", "$perimeter", "$x", "$y"}
# An @parent aggregate references ALL_ATTRIBUTES; refusing it breaks valid expressions.
ALL_ATTRIBUTES = "#!allattributes!#"
# Model-written expressions run unconfirmed in reads and Auto mode: these write files, read secrets or run text.
UNSAFE_FUNCTIONS = frozenset(
    {"decode_uri", "env", "eval", "eval_template", "layer_property", "load_layer", "sqlite_fetch_and_increment"}
)
UNSAFE_ERROR = (
    "The function {name}() is not allowed in '{label}': it can write outside the project, read the environment "
    "or a layer's credentials, or run text as an expression. Use the layer's fields and other QGIS functions."
)
QUOTED_EXPRESSION_HINT = (
    "A name in double quotes is a field; an expression goes without quotes — inside aggregate, for one: "
    "aggregate('schools', 'count', $id, intersects($geometry, geometry(@parent)))."
)


# The parser only says "unexpected EQ": what a model brings over from SQL or Python is named instead.
SYNTAX_HINTS = (
    (re.compile(r"=="), "Equality is a single =."),
    (re.compile(r"&&"), "Write AND, not &&."),
    (re.compile(r"`"), 'A field name goes in double quotes: "name".'),
    (re.compile(r"^\s*where\b", re.IGNORECASE), "Give the condition alone, without WHERE."),
    (re.compile(r"\blimit\s+\d+\s*;?\s*$", re.IGNORECASE), "LIMIT is not part of a QGIS expression."),
    (re.compile(r";\s*$"), "Drop the semicolon at the end."),
    (re.compile(r"(?<![\w\"'])\w+:\w+"), 'A field name with a colon goes in double quotes: "addr:city".'),
    (re.compile(r"\bin\s*\[", re.IGNORECASE), "A list goes in parentheses: IN ('a', 'b')."),
    (re.compile(r"\bst_\w+\s*\(", re.IGNORECASE), "There are no ST_ functions: use $length, $area, intersects()."),
    (re.compile(r"\bavg\s*\(", re.IGNORECASE), "The average over the layer is mean()."),
)
BUILT_IN_HINTS = {
    "geometry": "The feature's geometry is $geometry.",
    "geom": "The feature's geometry is $geometry.",
    "fid": "The feature's id is $id.",
    "id": "The feature's id is $id.",
    "area": "The feature's area is $area.",
    "length": "The feature's length is $length.",
    "perimeter": "The feature's perimeter is $perimeter.",
}
# One value is its own largest: the model meant the largest over the layer.
ROW_EXTREME = re.compile(r"\b(max|min)\s*\(\s*(\"[^\"]+\"|[\w$]+)\s*\)", re.IGNORECASE)
ROW_EXTREME_ERROR = (
    "The expression in '{label}' compares nothing: {call} is the value itself. "
    "The {word} over the layer is {name}imum({argument})."
)


# highway = 'primary' OR 'motorway' parses, and the bare text counts as false: the second value is lost.
BARE_VALUE = re.compile(
    r"(?:\b(?:or|and)\s+('[^']*')\s*(?=$|\)|\b(?:or|and)\b))|(?:(?:^|\(|\b(?:or|and)\b)\s*('[^']*')\s+(?:or|and)\b)",
    re.IGNORECASE,
)
BARE_VALUE_ERROR = (
    "The expression in '{label}' compares nothing at {value}: a value alone is not a condition. "
    "Each side of OR and AND is a comparison; several values of one field go in \"field\" IN ('a', 'b')."
)


PARENT = re.compile(r"@parent\b", re.IGNORECASE)
PARENT_FUNCTIONS = ("aggregate", "relation_aggregate", "with_variable")
# QGIS takes it for NULL and says nothing: a count comes out as a confident 0.
PARENT_ERROR = (
    "@parent in '{label}' exists only inside aggregate(); here it is NULL and nothing would match. For the features "
    "of this layer inside some features of another layer, whatever the two CRS: "
    "overlay_within('districts', filter:=\"name\" = 'Arbat')."
)


def build_context(layer) -> QgsExpressionContext:
    context = QgsExpressionContext()
    with suppress(Exception):
        context.appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(layer))
    return context


def compile_expression(text: str, label: str, layer=None) -> QgsExpression:
    expression = QgsExpression(text)
    if expression.hasParserError():
        hints = " ".join(
            [hint for pattern, hint in SYNTAX_HINTS if pattern.search(text)] + _unquoted_field_hint(text, layer)
        )
        raise ValueError(
            f"Could not parse the expression in '{label}': {expression.parserErrorString().strip()}. "
            f"The expression was: {text}" + (f". {hints}" if hints else "")
        )
    refuse_unsafe_functions(expression, label)
    extreme = ROW_EXTREME.search(text)
    if extreme:
        name = extreme.group(1).lower()
        raise ValueError(
            ROW_EXTREME_ERROR.format(
                call=extreme.group(0),
                label=label,
                word="largest" if name == "max" else "smallest",
                name=name,
                argument=extreme.group(2),
            )
        )
    if PARENT.search(text) and not {str(name) for name in expression.referencedFunctions()} & set(PARENT_FUNCTIONS):
        raise ValueError(PARENT_ERROR.format(label=label))
    bare = BARE_VALUE.search(text)
    if bare:
        raise ValueError(BARE_VALUE_ERROR.format(label=label, value=bare.group(1) or bare.group(2)))
    if layer is not None:
        check_columns(expression, layer, label, text)
    return expression


def _unquoted_field_hint(text: str, layer) -> list[str]:
    try:
        names = [str(name) for name in layer.fields().names()]
    except Exception:
        return []
    # The colon has its own hint, which needs no layer.
    bare = [
        name
        for name in names
        if not name.isidentifier() and ":" not in name and re.search(rf'(?<![\w"]){re.escape(name)}(?![\w"])', text)
    ]
    if not bare:
        return []
    quoted = ", ".join(f'"{name}"' for name in bare)
    return [f"A field name that is not one plain word goes in double quotes: {quoted}."]


def refuse_unsafe_functions(expression: QgsExpression | str, label: str) -> None:
    parsed = QgsExpression(expression) if isinstance(expression, str) else expression
    for name in parsed.referencedFunctions():
        if str(name).lower() in UNSAFE_FUNCTIONS:
            raise ValueError(UNSAFE_ERROR.format(name=name, label=label))


def check_columns(expression: QgsExpression, layer, label: str, text: str) -> None:
    try:
        referenced = set(expression.referencedColumns())
    except Exception:
        return
    available = set(layer.fields().names())
    skipped = SPECIAL_COLUMNS | {ALL_ATTRIBUTES}
    unknown = sorted(name for name in referenced - skipped - available if name and not _named_loosely(layer, name))
    if not unknown:
        return
    quoted_call = any("(" in name for name in unknown)
    built_in = " ".join(dict.fromkeys(BUILT_IN_HINTS.get(name.lower(), "") for name in unknown)).strip()
    raise ValueError(
        f"The expression in '{label}' refers to fields that do not exist: {', '.join(unknown)}. "
        f"The expression was: {text}. {suggest_fields(unknown, sorted(available))} "
        + (
            QUOTED_EXPRESSION_HINT
            if quoted_call
            else built_in or "If this was meant as a text value, write it in single quotes: highway = 'motorway'."
        )
    )


def _named_loosely(layer, name: str) -> bool:
    # QGIS finds a field without its letter case; a database is sent the name as written and would match nothing.
    with suppress(Exception):
        local = str(layer.providerType() or "").lower() in COUNTABLE_PROVIDERS
        return local and layer.fields().lookupField(name) >= 0
    return False


def field_as_expression(text: str, layer) -> str:
    # "name:ru" or "Area km2" given alone is a field, and reads as one only in double quotes.
    with suppress(Exception):
        if not text.isidentifier() and text in layer.fields().names():
            return '"' + text.replace('"', '""') + '"'
    return text


def prepared(text: str, label: str, context: QgsExpressionContext, layer=None) -> QgsExpression:
    expression = compile_expression(text, label, layer)
    with suppress(Exception):
        expression.prepare(context)
    return expression


def evaluate(expression: QgsExpression, context: QgsExpressionContext, feature) -> Any:
    return plain_value(evaluate_raw(expression, context, feature))


def evaluate_raw(expression: QgsExpression, context: QgsExpressionContext, feature) -> Any:
    context.setFeature(feature)
    value = expression.evaluate(context)
    if expression.hasEvalError():
        raise ValueError(
            f"Could not evaluate the expression '{expression.expression()}': {expression.evalErrorString().strip()}"
        )
    return value


def build_request(filter_text: str, layer=None) -> QgsFeatureRequest:
    request = QgsFeatureRequest()
    # Without the layer's scopes $area is flat in layer units and is_selected() matches nothing.
    if layer is not None:
        request.setExpressionContext(build_context(layer))
    text = (filter_text or "").strip()
    if not text:
        return request
    compile_expression(text, "filter", layer)
    request.setFilterExpression(text)
    return request


def parse_order_by(order_by: str) -> tuple[str, bool]:
    text = NULLS_LAST_SUFFIX.sub("", ORDER_BY_PREFIX.sub("", (order_by or "").strip()))
    if not text:
        return "", True
    parts = text.rsplit(None, 1)
    if len(parts) == 2:
        marker = parts[1].lower()
        if marker in DESCENDING_MARKERS:
            return parts[0].strip(), False
        if marker in ASCENDING_MARKERS:
            return parts[0].strip(), True
    return text, True


def sort_key(value: Any) -> tuple:
    if value is None:
        return (2, "", 0.0)
    if isinstance(value, bool):
        return (1, "bool", float(value))
    if isinstance(value, (int, float)):
        return (0, "", float(value))
    return (1, str(value).lower(), 0.0)
