from typing import Any

from qgis.core import Qgis, QgsAggregateCalculator, QgsExpression, QgsFeatureRequest

from ai_agent.qgis_tools.common.expressions import (
    build_context,
    evaluate,
    field_as_expression,
    parse_order_by,
    plain_value,
    prepared,
    sort_key,
)
from ai_agent.qgis_tools.common.layers import feature_count_if_cheap
from ai_agent.qgis_tools.common.values import clamp_limit, wanted_fields
from ai_agent.qgis_tools.inspect.aggregates import ROUND_DIGITS, compute

MAX_SCAN = 50000
DEFAULT_ROW_LIMIT = 20
MAX_ROW_LIMIT = 200
MAX_GROUPS = 50
MEASURES = frozenset({"$x", "$y", "$area", "$length", "$perimeter", "$id"})
# Not native: concatenate (item cap) and count_distinct (QGIS counts NULL as a distinct value).
NATIVE_AGGREGATES = {
    "sum": "Sum",
    "mean": "Mean",
    "median": "Median",
    "min": "Min",
    "max": "Max",
    "stdev": "StDevSample",
}
COUNT_EXPRESSION = "1"
EVERY_FEATURE = "*"
NEEDS_EXPRESSION = (
    "aggregate={aggregate} needs a value in the expression parameter: the field or expression to compute "
    'it over, for example "population" or "$area".'
)
NULLS_FIRST = False
_FAILED = object()
SCAN_LIMIT_MESSAGE = (
    "More than {limit} features match the condition, and group_by, count_distinct, concatenate and a "
    "computed order_by read them one by one, so an exact answer cannot be computed. Narrow the selection "
    "down with the filter parameter; count, sum, mean, median, min, max and stdev without group_by have "
    "no such limit and can be run once per group value."
)
FAILING_FILTER = "Could not evaluate the expression in 'filter': {reason}. The expression was: {text}"


def refuse_failing_filter(layer, text: str) -> None:
    # A provider reads a failing filter as "no match": the first feature tells the two apart.
    try:
        expression = QgsExpression(text)
        context = build_context(layer)
        expression.prepare(context)
        for feature in layer.getFeatures(QgsFeatureRequest().setLimit(1)):
            context.setFeature(feature)
            expression.evaluate(context)
        reason = expression.evalErrorString() if expression.hasEvalError() is True else ""
    except Exception:
        return
    if isinstance(reason, str) and reason.strip():
        raise ValueError(FAILING_FILTER.format(reason=reason.strip().rstrip("."), text=text))


def run_aggregate(layer, request, context, params, aggregate: str, selected: list[int] | None = None) -> dict[str, Any]:
    expression_text = field_as_expression((params.get("expression") or "").strip(), layer)
    if aggregate == "count" and expression_text == EVERY_FEATURE:
        expression_text = ""
    if not expression_text and aggregate != "count":
        raise ValueError(NEEDS_EXPRESSION.format(aggregate=aggregate))
    group_text = field_as_expression((params.get("group_by") or "").strip(), layer)
    value_expression = prepared(expression_text, "expression", context, layer) if expression_text else None
    group_expression = prepared(group_text, "group_by", context, layer) if group_text else None

    if group_expression is None:
        native = _native_aggregate(layer, context, params, aggregate, expression_text, selected)
        if native is not None:
            return native
    if value_expression is None and group_expression is None:
        return _bare_count(layer, request, aggregate)

    matched = 0
    values: list[Any] = []
    groups: dict[Any, list[Any]] = {}
    for feature in layer.getFeatures(request):
        matched += 1
        if matched > MAX_SCAN:
            raise ValueError(SCAN_LIMIT_MESSAGE.format(limit=MAX_SCAN))
        value = evaluate(value_expression, context, feature) if value_expression else None
        if group_expression is None:
            values.append(value)
        else:
            groups.setdefault(evaluate(group_expression, context, feature), []).append(value)

    info: dict[str, Any] = {"aggregate": aggregate, "matched": matched}
    if expression_text:
        info["expression"] = expression_text
    if group_expression is None:
        info["value"] = compute(aggregate, values, _counted(values, matched, value_expression is not None))
        return info
    info["group_by"] = group_text
    info["groups"] = _build_groups(aggregate, groups, value_expression is not None)
    if len(groups) > MAX_GROUPS:
        info["groups_note"] = f"showing the first {MAX_GROUPS} groups out of {len(groups)}"
    return info


def _native_aggregate(
    layer, context, params, aggregate: str, expression_text: str, fids: list[int] | None
) -> dict[str, Any] | None:
    if expression_text and aggregate != "count" and aggregate not in NATIVE_AGGREGATES:
        return None
    # Beside a filter QgsVectorLayer.aggregate ignores ids; selected ids passed the filter already.
    filter_text = "" if fids is not None else (params.get("filter") or "").strip()
    matched = feature_count_if_cheap(layer) if not filter_text and fids is None else None
    if matched is None:
        counted = _native_value(layer, context, "Count", COUNT_EXPRESSION, filter_text, fids)
        if not isinstance(counted, (int, float)):
            return None
        matched = int(counted)
    info: dict[str, Any] = {"aggregate": aggregate, "matched": matched}
    if aggregate == "count" and expression_text and matched:
        return _native_count(layer, context, info, expression_text, filter_text, fids)
    if not expression_text or aggregate == "count" or not matched:
        if expression_text:
            info["expression"] = expression_text
        info["value"] = compute(aggregate, [], matched)
        return info
    value = _native_value(layer, context, NATIVE_AGGREGATES[aggregate], expression_text, filter_text, fids)
    if value is _FAILED:
        return None
    info["expression"] = expression_text
    info["value"] = _rounded(plain_value(value))
    return info


def _native_count(layer, context, info, expression_text: str, filter_text: str, fids) -> dict[str, Any] | None:
    # A count of an expression counts its values, not the features: NULL is no value.
    if fids is not None:
        return None
    not_null = f"({expression_text}) IS NOT NULL"
    counted = _native_value(
        layer, context, "Count", COUNT_EXPRESSION, f"({filter_text}) AND {not_null}" if filter_text else not_null, None
    )
    if not isinstance(counted, (int, float)):
        return None
    return {**info, "expression": expression_text, "value": int(counted)}


def _counted(values: list[Any], matched: int, of_values: bool) -> int:
    return sum(value is not None for value in values) if of_values else matched


def _native_value(layer, context, member: str, expression_text: str, filter_text: str, fids) -> Any:
    try:
        parameters = QgsAggregateCalculator.AggregateParameters()
        if filter_text:
            parameters.filter = filter_text
        kind = getattr(Qgis.Aggregate, member)
        if fids is None:
            value, ok = layer.aggregate(kind, expression_text, parameters, context)
        else:
            value, ok = layer.aggregate(kind, expression_text, parameters, context, fids)
    except Exception:
        return _FAILED
    return value if ok is True else _FAILED


def _rounded(value: Any) -> Any:
    if isinstance(value, float):
        return round(value, ROUND_DIGITS)
    return value


def _bare_count(layer, request, aggregate: str) -> dict[str, Any]:
    matched = 0
    for _ in layer.getFeatures(request.setNoAttributes()):
        matched += 1
        if matched > MAX_SCAN:
            raise ValueError(SCAN_LIMIT_MESSAGE.format(limit=MAX_SCAN))
    return {"aggregate": aggregate, "matched": matched, "value": compute(aggregate, [], matched)}


def run_rows(layer, request, context, params) -> dict[str, Any]:
    order_text, ascending = parse_order_by(params.get("order_by") or "")
    order_text = field_as_expression(order_text, layer)
    order_expression = prepared(order_text, "order_by", context, layer) if order_text else None
    limit = clamp_limit(params.get("limit"), DEFAULT_ROW_LIMIT, MAX_ROW_LIMIT)
    named, measures = _measures(params.get("fields"))
    slots = _field_slots(layer, wanted_fields(layer, named)) if named or not measures else []
    measured = {text: prepared(text, "fields", context, layer) for text in measures}
    provider_ordered = _bound_request(request, order_text, ascending, limit, slots, layer)
    bounded = not order_text or provider_ordered

    collected = []
    for feature in layer.getFeatures(request):
        if len(collected) >= MAX_SCAN:
            raise ValueError(SCAN_LIMIT_MESSAGE.format(limit=MAX_SCAN))
        key = evaluate(order_expression, context, feature) if order_expression and not provider_ordered else None
        row = _attributes(feature, slots)
        row.update({text: evaluate(expression, context, feature) for text, expression in measured.items()})
        collected.append((key, row))

    if order_expression is not None and not provider_ordered:
        collected = _ordered(collected, ascending)
    has_more = bounded and len(collected) > limit
    info: dict[str, Any] = {
        "matched": len(collected),
        "shown": min(limit, len(collected)),
        "features": [attributes for _, attributes in collected[:limit]],
    }
    if has_more:
        info["matched_is_lower_bound"] = True
        info["has_more"] = True
        info["note"] = f"More than {limit} features match; use aggregate=count for an exact total."
    if order_text:
        info["order_by"] = f"{order_text} {'ASC' if ascending else 'DESC'}"
    return info


def _measures(raw: Any) -> tuple[Any, list[str]]:
    if not isinstance(raw, list):
        return raw, []
    measures = [str(name).strip() for name in raw if str(name).strip() in MEASURES]
    return [name for name in raw if str(name).strip() not in MEASURES], measures


def _ordered(collected: list[tuple[Any, dict[str, Any]]], ascending: bool) -> list[tuple[Any, dict[str, Any]]]:
    # Empty values go last either way: "top N" must not open with NULL rows.
    filled = [item for item in collected if item[0] is not None]
    filled.sort(key=lambda item: sort_key(item[0]), reverse=not ascending)
    return filled + [item for item in collected if item[0] is None]


def _bound_request(request, order_text: str, ascending: bool, limit: int, slots, layer) -> bool:
    provider_ordered = False
    if order_text:
        try:
            clause = QgsFeatureRequest.OrderByClause(order_text, ascending, NULLS_FIRST)
            request.setOrderBy(QgsFeatureRequest.OrderBy([clause]))
            provider_ordered = True
        except (AttributeError, TypeError, ValueError):
            provider_ordered = False
    if not order_text or provider_ordered:
        request.setLimit(limit + 1)
        if slots and not order_text:
            try:
                request.setSubsetOfAttributes([index for _, index in slots])
            except (AttributeError, TypeError, ValueError):
                pass
    return provider_ordered


def _build_groups(aggregate: str, groups: dict[Any, list[Any]], of_values: bool) -> list[dict[str, Any]]:
    ordered = sorted(groups.items(), key=lambda item: sort_key(item[0]))
    built = []
    for group, items in ordered[:MAX_GROUPS]:
        value = compute(aggregate, items, _counted(items, len(items), of_values))
        built.append({"group": group, "count": len(items), "value": value})
    return built


def _field_slots(layer, wanted: list[str] | None) -> list[tuple[str, int]]:
    try:
        names = layer.fields().names()
    except Exception:
        return []
    return [(name, index) for index, name in enumerate(names) if wanted is None or name in wanted]


def _attributes(feature, slots: list[tuple[str, int]]) -> dict[str, Any]:
    values = feature.attributes()
    return {name: plain_value(values[index]) for name, index in slots if index < len(values)}
