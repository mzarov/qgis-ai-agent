from typing import Any

from qgis.core import QgsRuleBasedRenderer

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.common import params
from ai_agent.qgis_tools.common.expressions import build_context, build_request, compile_expression, prepared
from ai_agent.qgis_tools.common.layers import (
    bind_layer_reference,
    feature_count_if_cheap,
    geometry_type_name,
    layer_reference,
)
from ai_agent.qgis_tools.common.properties import CLOSER_THAN, FARTHER_THAN, as_scale, check_scales, properties_of
from ai_agent.qgis_tools.style.apply import refresh, require_vector_layer
from ai_agent.qgis_tools.style.legend import with_legend
from ai_agent.qgis_tools.style.symbol_build import build_symbol, checked_properties, note_for
from ai_agent.qgis_tools.style.symbol_catalogue import SYMBOLS

ELSE = "ELSE"
MAX_RULES = 30
MAX_COUNTED = 50_000
RULE_KEYS = ("filter", "label", "properties", CLOSER_THAN, FARTHER_THAN)
RULES_NEEDED = 'rules is a list such as [{"filter": "\\"places\\" > 1000", "properties": {"color": "red", "size": 6}}].'
FILTER_NEEDED = (
    f"Rule {{number}} has no filter while others do. Give it {ELSE} for the features no other rule takes, "
    "or TRUE to draw every feature with it as well."
)
UNMATCHED_NOTE = f"No rule takes these features, so the map does not show them; a rule with the filter {ELSE} would."


class SetRulesTool(BaseTool):
    name = "set_rules"
    description = (
        "Style a layer by rules: each draws the features its expression matches with its own colour, size and "
        "shape, optionally only at some map scales. Replaces the styling of the layer."
    )
    skill = "style"
    safety = SAFETY_WRITE
    egress = EGRESS_METADATA
    external_effect = False
    network_access = False
    constraints = ["The layer must be a vector layer", "All rules go in one call"]
    examples = [
        "Schools over 1000 places large and red, 500 to 1000 medium and yellow, the rest small and grey",
        "Draw the main roads always and the lanes only closer than 1:25000",
    ]
    params_schema = [
        params.layer_name(),
        {
            "name": "rules",
            "type": "array",
            "items": {"type": "object"},
            "description": (
                "Rules in legend order, each an object: filter (a QGIS expression, or "
                f"{ELSE} for the features no other rule takes), label (legend text), properties (symbol "
                f"properties as in set_symbol), {CLOSER_THAN} and {FARTHER_THAN} (drawn only when the map "
                "is closer or farther out than 1:N). A feature that fits two rules is drawn by both."
            ),
            "required": True,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = require_vector_layer(params)
        prepared_params = bind_layer_reference(params, layer)
        prepared_params["rules"] = _checked_rules(layer, params.get("rules"))
        return prepared_params

    def summarize_call(self, params: dict[str, Any]) -> str:
        layer_name = (params.get("layer_name") or "").strip()
        rules = params.get("rules")
        listed = [rule for rule in rules if isinstance(rule, dict)] if isinstance(rules, list) else []
        names = "; ".join(str(rule.get("label") or rule.get("filter") or "") for rule in listed)
        return tr("Styling '{0}' by rules: {1}.").format(layer_name, names)

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = require_vector_layer(params)
        rules = _checked_rules(layer, params.get("rules"))
        root = QgsRuleBasedRenderer.Rule(None)
        skipped: set[str] = set()
        for rule in rules:
            symbol, outcome = build_symbol(layer, rule["properties"])
            skipped.update(outcome["skipped"])
            root.appendChild(_rule(symbol, rule))
        layer.setRenderer(QgsRuleBasedRenderer(root))
        refresh(layer)
        payload = {
            **layer_reference(layer),
            "renderer": "RuleRenderer",
            "rules": [{"label": rule["label"], "filter": rule["filter"]} for rule in rules],
            **_counted(layer, rules),
        }
        note = note_for(sorted(skipped), geometry_type_name(layer))
        if note:
            payload.update(skipped=sorted(skipped), skipped_note=note)
        return with_legend(payload, layer)


def _rule(symbol: Any, rule: dict[str, Any]) -> Any:
    made = QgsRuleBasedRenderer.Rule(symbol)
    made.setLabel(rule["label"])
    if rule["filter"] == ELSE:
        made.setIsElse(True)
    else:
        made.setFilterExpression(rule["filter"])
    made.setMinimumScale(rule[CLOSER_THAN])
    made.setMaximumScale(rule[FARTHER_THAN])
    return made


def _checked_rules(layer: Any, raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw or not all(isinstance(rule, dict) for rule in raw):
        raise ValueError(RULES_NEEDED)
    if len(raw) > MAX_RULES:
        raise ValueError(f"{len(raw)} rules are too many to read on a map: at most {MAX_RULES}.")
    rules = [_checked_rule(layer, rule, number) for number, rule in enumerate(raw, start=1)]
    bare = [number for number, rule in enumerate(rules, start=1) if not rule["filter"]]
    if bare and len(bare) < len(rules):
        raise ValueError(FILTER_NEEDED.format(number=bare[0]))
    if sum(rule["filter"] == ELSE for rule in rules) > 1:
        raise ValueError(f"Only one rule can have the filter {ELSE}.")
    return rules


def _checked_rule(layer: Any, rule: dict[str, Any], number: int) -> dict[str, Any]:
    unknown = [str(key) for key in rule if key not in RULE_KEYS]
    if unknown:
        raise ValueError(
            f"Rule {number} has no key {', '.join(unknown)}. Its keys: {', '.join(RULE_KEYS)}; "
            "colours and sizes go inside properties."
        )
    text = str(rule.get("filter") or "").strip()
    if text.upper() == ELSE:
        text = ELSE
    elif text:
        compile_expression(text, f"rule {number}", layer)
    low, high = (as_scale(key, rule.get(key) or 0) for key in (CLOSER_THAN, FARTHER_THAN))
    check_scales(low, high)
    return {
        "filter": text,
        "label": str(rule.get("label") or "").strip() or text,
        "properties": checked_properties(layer, properties_of(rule, SYMBOLS.subject)),
        CLOSER_THAN: low,
        FARTHER_THAN: high,
    }


def _counted(layer: Any, rules: list[dict[str, Any]]) -> dict[str, Any]:
    total = feature_count_if_cheap(layer)
    if total is None or total > MAX_COUNTED:
        return {}
    context = build_context(layer)
    filters = [
        None if rule["filter"] in ("", ELSE) else prepared(rule["filter"], "filter", context, layer) for rule in rules
    ]
    counts = [0] * len(rules)
    unmatched = 0
    for feature in layer.getFeatures(build_request("", layer)):
        context.setFeature(feature)
        taken = [
            bool(expression.evaluate(context)) if expression is not None else rule["filter"] == ""
            for expression, rule in zip(filters, rules, strict=True)
        ]
        if not any(taken):
            unmatched += 1
        counts = [count + int(hit) for count, hit in zip(counts, taken, strict=True)]
    rest = next((index for index, rule in enumerate(rules) if rule["filter"] == ELSE), None)
    if rest is not None:
        counts[rest], unmatched = unmatched, 0
    result: dict[str, Any] = {"features_per_rule": counts}
    if unmatched:
        result.update(not_drawn=unmatched, not_drawn_note=UNMATCHED_NOTE)
    return result
