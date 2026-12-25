from typing import Any

from qgis.core import Qgis, QgsFeatureRequest, QgsGeometry, QgsGeometryParameters, QgsVectorLayer

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_DESTRUCTIVE, BaseTool
from ai_agent.qgis_tools.common import params
from ai_agent.qgis_tools.common.editing import edit_session, fitted_value, refuse_uneditable
from ai_agent.qgis_tools.common.expressions import build_request
from ai_agent.qgis_tools.common.layers import bind_layer_reference, find_layer_by_id, find_layer_by_name, pinned_layer
from ai_agent.qgis_tools.common.values import plain_value
from ai_agent.qgis_tools.edit.fields import check_stored_fields, named, stored
from ai_agent.qgis_tools.edit.pinned import chosen_features, chosen_ids

MAX_MERGE = 1000
DEGREE_GRID = 1e-8
METRE_GRID = 1e-3
CAPABILITIES = (
    Qgis.VectorProviderCapability.ChangeGeometries,
    Qgis.VectorProviderCapability.ChangeAttributeValues,
    Qgis.VectorProviderCapability.DeleteFeatures,
)


class MergeFeaturesTool(BaseTool):
    name = "merge_features"
    description = (
        "Merge the matching features into one inside their layer. The merged feature keeps the attributes of the "
        "largest one, or of the one keep picks; values sets fields and sum_fields adds numbers up. The other "
        "features are deleted from the underlying data."
    )
    skill = "edit"
    safety = SAFETY_DESTRUCTIVE
    egress = EGRESS_METADATA
    network_access = False
    external_effect = True
    argument_aliases = {"sum": "sum_fields"}
    constraints = [
        "The filter must match at least two features",
        "Parts that do not touch merge only in a layer of multipart geometry",
        "To merge by a field over a whole layer into a new layer, run native:dissolve instead",
    ]
    examples = ["Merge these two districts into one", "Join the pieces of Lenina street"]
    params_schema = [
        params.layer_name(),
        params.layer_id(),
        {
            "name": "filter",
            "type": "string",
            "description": "QGIS expression matching the features to merge: \"name\" IN ('A', 'B')",
        },
        {
            "name": "keep",
            "type": "string",
            "description": "QGIS expression matching the one of them whose attributes stay; default the largest",
            "required": False,
        },
        {
            "name": "values",
            "type": "object",
            "description": 'Fields to set on the merged feature, e.g. {"name": "Center"}',
            "required": False,
        },
        {
            "name": "sum_fields",
            "type": "array",
            "items": {"type": "string"},
            "description": "Numeric fields to add up over the merged features, e.g. a population",
            "required": False,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = _require_editable(params)
        ids = chosen_ids(layer, params.get("filter"), "merge", MAX_MERGE)
        features = chosen_features(layer, {**params, "_feature_ids": ids}, "merge", "merged", MAX_MERGE)
        values, sums = _checked_fields(layer, params)
        _kept(layer, params, features)
        _merged(layer, features)
        prepared = bind_layer_reference(params, layer)
        prepared["values"], prepared["sum_fields"] = values, sums
        prepared["matched_estimate"] = len(ids)
        prepared["_feature_ids"] = ids
        return prepared

    def summarize_call(self, params: dict[str, Any]) -> str:
        layer_name = str(params.get("layer_name") or "").strip()
        count = params.get("matched_estimate")
        if not isinstance(count, int):
            return tr("Merging features of '{0}' into one.").format(layer_name)
        return tr("Merging {0} features of '{1}' into one.").format(count, layer_name)

    def detail_call(self, params: dict[str, Any]) -> str:
        lines = [
            tr("Layer: {0}").format(str(params.get("layer_name") or "").strip()),
            tr("Filter: {0}").format(str(params.get("filter") or "").strip()),
            tr("Features to merge: {0}").format(params.get("matched_estimate") or "?"),
        ]
        if params.get("keep"):
            lines.append(tr("Attributes from: {0}").format(params["keep"]))
        else:
            lines.append(tr("Attributes from the largest one"))
        values = params.get("values")
        if isinstance(values, dict):
            lines.extend(f"  {name} = {value!r}" for name, value in values.items())
        sums = params.get("sum_fields")
        if isinstance(sums, list) and sums:
            lines.append(tr("Added up: {0}").format(", ".join(str(name) for name in sums)))
        return "\n".join(lines)

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = _require_editable(params)
        features = chosen_features(layer, params, "merge", "merged", MAX_MERGE)
        values, sums = _checked_fields(layer, params)
        kept = _kept(layer, params, features)
        geometry = _merged(layer, features)
        written = {name: stored(layer, name, value) for name, value in values.items()}
        written.update({name: stored(layer, name, _total(features, name)) for name in sums})
        others = [feature.id() for feature in features if feature.id() != kept.id()]
        fields = layer.fields()
        with edit_session(layer, "the merge"):
            done = layer.changeGeometry(kept.id(), geometry) and layer.deleteFeatures(others)
            if not done or not all(
                layer.changeAttributeValue(kept.id(), fields.indexFromName(name), value)
                for name, value in written.items()
            ):
                raise ValueError("QGIS refused to merge the features.")
        payload = {"layer": layer.name(), "merged": len(features), "kept_id": kept.id(), "parts": _parts(geometry)}
        if written:
            payload["set"] = {name: plain_value(value) for name, value in written.items()}
        return payload

    def confirm_applied(self, params: dict[str, Any], payload: dict[str, Any]) -> bool | None:
        layer, ids = pinned_layer(params), params.get("_feature_ids")
        if not isinstance(layer, QgsVectorLayer) or not isinstance(ids, list):
            return None
        left = list(layer.getFeatures(QgsFeatureRequest().setFilterFids(ids)))
        if [feature.id() for feature in left] != [payload.get("kept_id")]:
            return False
        return all(plain_value(left[0].attribute(name)) == value for name, value in payload.get("set", {}).items())


def _require_editable(params: dict[str, Any]) -> QgsVectorLayer:
    layer_id = params.get("layer_id")
    layer = find_layer_by_id(layer_id) if layer_id else find_layer_by_name(params.get("layer_name") or "")
    if not isinstance(layer, QgsVectorLayer) or not layer.isSpatial():
        raise ValueError(f"Layer '{layer.name()}' has no geometry to merge.")
    for capability in CAPABILITIES:
        refuse_uneditable(layer, capability)
    return layer


def _checked_fields(layer: QgsVectorLayer, params: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    names = layer.fields().names()
    values = named(names, params.get("values") or {})
    sums = list(named(names, dict.fromkeys(params.get("sum_fields") or [])))
    both = sorted(set(values) & set(sums))
    if both:
        raise ValueError(f"Field(s) {', '.join(both)} are in both values and sum_fields; keep each in one.")
    check_stored_fields(layer, [*values, *sums])
    text = [name for name in sums if not layer.fields().field(name).isNumeric()]
    if text:
        raise ValueError(f"Field(s) {', '.join(text)} in sum_fields hold no numbers.")
    return {name: fitted_value(layer, name, value, "", "clear it") for name, value in values.items()}, sums


def _kept(layer: QgsVectorLayer, params: dict[str, Any], features: list[Any]) -> Any:
    if len(features) < 2:
        raise ValueError("The filter matches one feature; merging needs at least two.")
    text = str(params.get("keep") or "").strip()
    if not text:
        return max(features, key=lambda feature: _size(feature.geometry()))
    picked = {feature.id() for feature in layer.getFeatures(build_request(text, layer))}
    matching = [feature for feature in features if feature.id() in picked]
    if len(matching) != 1:
        raise ValueError(f"keep must match exactly one of the merged features, and it matches {len(matching)}.")
    return matching[0]


def _size(geometry: QgsGeometry) -> float:
    return float(geometry.area() or geometry.length())


def _merged(layer: QgsVectorLayer, features: list[Any]) -> QgsGeometry:
    shapes = [feature.geometry() for feature in features if feature.hasGeometry()]
    whole = QgsGeometry.unaryUnion(shapes)
    if whole.isMultipart():
        # Borders drawn as one line often differ in the last digits: a gap under a millimetre is no gap.
        rounding = QgsGeometryParameters()
        rounding.setGridSize(DEGREE_GRID if layer.crs().isGeographic() else METRE_GRID)
        closed = QgsGeometry.unaryUnion(shapes, rounding)
        if 0 < _parts(closed) < _parts(whole):
            whole = closed
    if whole.isNull() or whole.isEmpty():
        raise ValueError(
            f"QGIS could not merge the shapes: {whole.lastError() or 'no geometry'}. If one is invalid, repair it "
            "first with update_geometry and make_valid($geometry)."
        )
    if whole.type() == Qgis.GeometryType.Line and whole.isMultipart():
        whole = whole.mergeLines()
    parts = whole.coerceToType(layer.wkbType()) if whole.type() == layer.geometryType() else []
    if len(parts) != 1:
        raise ValueError(
            f"The features do not touch, and layer '{layer.name()}' keeps single-part shapes only, so they cannot "
            "become one feature in it. Nothing was changed. Tell the user; a copy made by native:promotetomulti "
            "can hold them as one feature. Do not force it with a snippet."
        )
    return parts[0]


def _parts(geometry: QgsGeometry) -> int:
    return sum(1 for _ in geometry.constParts())


def _total(features: list[Any], name: str) -> Any:
    numbers = [plain_value(feature.attribute(name)) for feature in features]
    present = [number for number in numbers if number is not None]
    return sum(present) if present else None
