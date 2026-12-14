from typing import Any

from qgis.core import Qgis, QgsFeatureRequest, QgsVectorLayer

from ai_agent.i18n import tr, tr_n
from ai_agent.qgis_tools.base import EGRESS_FEATURE_VALUES, SAFETY_READ, BaseTool
from ai_agent.qgis_tools.common import params
from ai_agent.qgis_tools.common.expressions import build_context, build_request
from ai_agent.qgis_tools.common.layers import find_layer_by_name, layer_reference, target_reference
from ai_agent.qgis_tools.inspect.aggregates import AGGREGATE_FUNCTIONS, canonical
from ai_agent.qgis_tools.inspect.queries import DEFAULT_ROW_LIMIT, refuse_failing_filter, run_aggregate, run_rows


class QueryLayerTool(BaseTool):
    name = "query_layer"
    description = (
        "Query layer data with the QGIS expression language: count features matching a "
        "condition, aggregate, group, sort, take the first N. "
        "ANY question about how many, largest, average, total or top is answered by this tool. "
        "Length and area come straight from the geometry through the $length and $area "
        "expressions: a separate length field usually does NOT exist, so do not look for one."
    )
    skill = "inspect"
    safety = SAFETY_READ
    external_effect = False
    network_access = False
    egress = EGRESS_FEATURE_VALUES
    constraints = [
        "The layer must exist and be a vector layer",
        "Field names in expressions are case sensitive",
    ]
    examples = [
        "How many roads of type motorway are there?",
        "Top 5 cities by population",
        "Which river is the longest?",
        "Total area of the lakes",
    ]
    params_schema = [
        params.layer_name(),
        {
            "name": "filter",
            "type": "string",
            "description": "Selection condition as a QGIS expression: \"highway = 'motorway'\"",
            "required": False,
        },
        {
            "name": "aggregate",
            "type": "string",
            "description": "Aggregate function. Without it the features themselves are returned.",
            "required": False,
            "enum": list(AGGREGATE_FUNCTIONS),
        },
        {
            "name": "expression",
            "type": "string",
            "description": 'Field or expression to aggregate: "population", "$length", "$area"',
            "required": False,
        },
        {
            "name": "group_by",
            "type": "string",
            "description": "Field or expression to group the result by",
            "required": False,
        },
        {
            "name": "order_by",
            "type": "string",
            "description": 'Feature ordering: "population DESC". Only without aggregate.',
            "required": False,
        },
        {
            "name": "limit",
            "type": "integer",
            "description": f"How many features to return (default {DEFAULT_ROW_LIMIT})",
            "required": False,
        },
        {
            "name": "fields",
            "type": "array",
            "items": {"type": "string"},
            "description": "Which fields to show for the features. All of them by default.",
            "required": False,
        },
        {
            "name": "selected_only",
            "type": "boolean",
            "description": "Work only with the features the user selected on the map",
            "required": False,
        },
    ]

    def summarize_call(self, params: dict[str, Any]) -> str:
        layer_name = (params.get("layer_name") or "").strip()
        aggregate = (params.get("aggregate") or "").strip()
        condition = (params.get("filter") or "").strip()
        action = tr("computing {0}").format(aggregate) if aggregate else tr("selecting features")
        where = tr(" where {0}").format(condition) if condition else ""
        return tr("Layer '{0}': {1}{2}.").format(layer_name, action, where)

    def summarize_result(self, params: dict[str, Any], payload: dict[str, Any]) -> str:
        if "value" in payload:
            return f"{payload.get('aggregate') or ''}: {payload['value']}"
        if "groups" in payload:
            return tr_n("%n group(s)", len(payload.get("groups") or []))
        return tr_n("%n feature(s) matched", int(payload.get("matched") or 0))

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = find_layer_by_name(target_reference(params))
        if not isinstance(layer, QgsVectorLayer):
            raise ValueError(f"Layer '{layer.name()}' is not a vector layer, it cannot be queried.")

        context = build_context(layer)
        request = build_request(params.get("filter") or "", layer)
        selected = _restrict_to_selection(layer, request) if params.get("selected_only") else None
        # Groups without a function are a count per group, as GROUP BY reads in SQL.
        grouped = str(params.get("group_by") or "").strip()
        aggregate = canonical(params.get("aggregate"), required=False) or ("count" if grouped else "")

        result: dict[str, Any] = layer_reference(layer)
        condition = (params.get("filter") or "").strip()
        if condition:
            result["filter"] = condition
        if params.get("selected_only"):
            result["selected_only"] = True
        if aggregate:
            result.update(run_aggregate(layer, request, context, params, aggregate, selected))
        else:
            result.update(run_rows(layer, request, context, params))
        if condition and not result.get("matched"):
            refuse_failing_filter(layer, condition)
        return result


def _restrict_to_selection(layer: QgsVectorLayer, request: QgsFeatureRequest) -> list[int]:
    # A request holds one filter: setFilterFids drops the expression, aggregate drops ids beside one.
    try:
        ids = list(layer.selectedFeatureIds())
    except Exception:
        ids = []
    if not ids:
        raise ValueError(
            f"Nothing is selected on layer '{layer.name()}'. Ask the user to select "
            "features first, or drop selected_only."
        )
    if request.filterType() == Qgis.FeatureRequestFilterType.Expression:
        selection = QgsFeatureRequest().setFilterFids(ids)
        if not request.filterExpression().needsGeometry():
            selection.setFlags(Qgis.FeatureRequestFlag.NoGeometry)
        ids = [feature.id() for feature in layer.getFeatures(selection) if request.acceptFeature(feature)]
    request.setFilterFids(ids)
    return ids
