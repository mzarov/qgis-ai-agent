from typing import Any

from qgis.core import Qgis, QgsGeometry, QgsVectorLayer, QgsWkbTypes

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_DESTRUCTIVE, BaseTool
from ai_agent.qgis_tools.common import params
from ai_agent.qgis_tools.common.editing import edit_session, refuse_uneditable
from ai_agent.qgis_tools.common.expressions import build_context, evaluate_raw, prepared
from ai_agent.qgis_tools.common.layers import bind_layer_reference, find_layer_by_id, find_layer_by_name, pinned_layer
from ai_agent.qgis_tools.edit.pinned import ALL_MARKER, chosen_features, chosen_ids
from ai_agent.qgis_tools.edit.shift import by_metres, center, lonlat, to_point

MAX_CHANGE = 10000
SAMPLE_FEATURES = 20
WORLD = 360.0
ONE_CHANGE = (
    "Give one change: east_m and/or north_m (a shift in metres), move_to ([lon, lat] for one feature), "
    "or expression (a QGIS expression returning the new geometry)."
)


class UpdateGeometryTool(BaseTool):
    name = "update_geometry"
    description = (
        "Move or reshape existing features in place: shift them by metres, put one feature at a point, or "
        "replace each geometry with a QGIS expression such as rotate($geometry, 45) or make_valid($geometry). "
        "This edits the underlying data."
    )
    skill = "edit"
    safety = SAFETY_DESTRUCTIVE
    egress = EGRESS_METADATA
    network_access = False
    external_effect = True
    argument_aliases = {"east": "east_m", "north": "north_m", "to": "move_to"}
    constraints = [
        "The filter is mandatory — 'all' is the explicit way to change every feature",
        "One change per call: a shift in metres, move_to, or expression",
        f"At most {MAX_CHANGE} features per call",
    ]
    examples = ["Move school 12 a hundred metres north", "Rotate this building by 30 degrees"]
    params_schema = [
        params.layer_name(),
        params.layer_id(),
        {
            "name": "filter",
            "type": "string",
            "description": "QGIS expression choosing the features, or the literal 'all'",
        },
        {
            "name": "north_m",
            "type": "number",
            "description": "Shift north in metres, negative is south",
            "required": False,
        },
        {
            "name": "east_m",
            "type": "number",
            "description": "Shift east in metres, negative is west",
            "required": False,
        },
        {
            "name": "move_to",
            "type": "array",
            "items": {"type": "number"},
            "description": "[lon, lat] where the centre of the one chosen feature goes",
            "required": False,
        },
        {
            "name": "crs",
            "type": "string",
            "description": "CRS of move_to when it is not lon/lat",
            "required": False,
        },
        {
            "name": "expression",
            "type": "string",
            "description": "QGIS expression giving the new geometry, in the layer's own units",
            "required": False,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = _require_editable(params)
        _check_change(params)
        ids = chosen_ids(layer, params.get("filter"), "change", MAX_CHANGE)
        if params.get("move_to") is not None and len(ids) > 1:
            raise ValueError(f"move_to places one feature, and the filter matches {len(ids)}. Narrow the filter.")
        sample = chosen_features(
            layer, {**params, "_feature_ids": ids[:SAMPLE_FEATURES]}, "change", "changed", MAX_CHANGE
        )
        _new_geometries(layer, params, sample)
        prepared = bind_layer_reference(params, layer)
        prepared["matched_estimate"] = len(ids)
        prepared["_feature_ids"] = ids
        return prepared

    def summarize_call(self, params: dict[str, Any]) -> str:
        layer_name = str(params.get("layer_name") or "").strip()
        count, reshaped = params.get("matched_estimate"), bool(params.get("expression"))
        if not isinstance(count, int):
            text = tr("Reshaping features of '{0}'.") if reshaped else tr("Moving features of '{0}'.")
            return text.format(layer_name)
        text = tr("Reshaping {0} feature(s) of '{1}'.") if reshaped else tr("Moving {0} feature(s) of '{1}'.")
        return text.format(count, layer_name)

    def detail_call(self, params: dict[str, Any]) -> str:
        text = str(params.get("filter") or "").strip()
        every = text.lower() == ALL_MARKER
        lines = [
            tr("Layer: {0}").format(str(params.get("layer_name") or "").strip()),
            tr("Filter: none, every feature is changed") if every else tr("Filter: {0}").format(text),
            tr("Features to change: {0}").format(params.get("matched_estimate") or "?"),
        ]
        if params.get("expression"):
            lines.append(tr("New geometry: {0}").format(params["expression"]))
        elif params.get("move_to") is not None:
            lines.append(tr("New position: {0}").format(", ".join(str(value) for value in params["move_to"])))
        else:
            north, east = params.get("north_m") or 0, params.get("east_m") or 0
            lines.append(tr("Shift: {0} m north, {1} m east").format(north, east))
        return "\n".join(lines)

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = _require_editable(params)
        _check_change(params)
        features = chosen_features(layer, params, "change", "changed", MAX_CHANGE)
        geometries = _new_geometries(layer, params, features)
        with edit_session(layer, "the geometry edits"):
            for feature, geometry in zip(features, geometries, strict=True):
                if not layer.changeGeometry(feature.id(), geometry):
                    raise ValueError(f"QGIS refused the new geometry of feature {feature.id()}.")
        payload: dict[str, Any] = {"layer": layer.name(), "changed": len(features)}
        if layer.crs().isValid():
            payload["first_id"] = features[0].id()
            payload["first_center_was"] = lonlat(layer, center(features[0].geometry()))
            payload["first_center_now"] = lonlat(layer, center(geometries[0]))
        return payload

    def confirm_applied(self, params: dict[str, Any], payload: dict[str, Any]) -> bool | None:
        layer, wanted = pinned_layer(params), payload.get("first_center_now")
        # A new shape is for the eye to judge; a move is a fact.
        if not isinstance(layer, QgsVectorLayer) or wanted is None or params.get("expression"):
            return None
        return bool(lonlat(layer, center(layer.getFeature(payload["first_id"]).geometry())) == wanted)


def _require_editable(params: dict[str, Any]) -> QgsVectorLayer:
    layer_id = params.get("layer_id")
    layer = find_layer_by_id(layer_id) if layer_id else find_layer_by_name(params.get("layer_name") or "")
    if not isinstance(layer, QgsVectorLayer) or not layer.isSpatial():
        raise ValueError(f"Layer '{layer.name()}' has no geometry to change.")
    refuse_uneditable(layer, Qgis.VectorProviderCapability.ChangeGeometries)
    return layer


def _check_change(params: dict[str, Any]) -> None:
    shift = bool(params.get("north_m") or params.get("east_m"))
    given = [shift, params.get("move_to") is not None, bool(str(params.get("expression") or "").strip())]
    if sum(given) != 1:
        raise ValueError(ONE_CHANGE)
    target = params.get("move_to")
    if target is not None and len(target) != 2:
        raise ValueError("move_to is one [x, y] pair, [longitude, latitude] unless crs says otherwise.")


def _new_geometries(layer: QgsVectorLayer, params: dict[str, Any], features: list[Any]) -> list[QgsGeometry]:
    text = str(params.get("expression") or "").strip()
    if text:
        return _computed(layer, text, features)
    current = [feature.geometry() for feature in features]
    if params.get("move_to") is not None:
        start = center(current[0])
        return [_shifted(current[0], *to_point(layer, start, params["move_to"], str(params.get("crs") or "")))]
    east, north = float(params.get("east_m") or 0), float(params.get("north_m") or 0)
    if layer.geometryType() == Qgis.GeometryType.Point:
        return [_shifted(geometry, *by_metres(layer, center(geometry), east, north)) for geometry in current]
    # One shift for all: neighbours moved each by its own would part along their shared border.
    extent = QgsGeometry.collectGeometry(current).boundingBox()
    shift = by_metres(layer, extent.center(), east, north)
    return [_shifted(geometry, *shift) for geometry in current]


def _shifted(geometry: QgsGeometry, dx: float, dy: float) -> QgsGeometry:
    moved = QgsGeometry(geometry)
    if moved.translate(dx, dy) != Qgis.GeometryOperationResult.Success:
        raise ValueError("A chosen feature has no usable geometry, so it cannot be moved.")
    return moved


def _computed(layer: QgsVectorLayer, text: str, features: list[Any]) -> list[QgsGeometry]:
    context = build_context(layer)
    expression = prepared(text, "expression", context, layer)
    return [fitted_geometry(layer, evaluate_raw(expression, context, item), item.id()) for item in features]


def fitted_geometry(layer: QgsVectorLayer, value: Any, feature_id: int) -> QgsGeometry:
    if not isinstance(value, QgsGeometry) or value.isNull() or value.isEmpty():
        raise ValueError(f"The new shape of feature {feature_id} is not a geometry or is empty. Nothing was changed.")
    kind = QgsWkbTypes.displayString(layer.wkbType())
    parts = value.coerceToType(layer.wkbType()) if value.type() == layer.geometryType() else []
    if len(parts) != 1:
        raise ValueError(
            f"The new shape of feature {feature_id} is {QgsWkbTypes.displayString(value.wkbType())}, "
            f"which does not fit a layer of {kind}. Nothing was changed."
        )
    if layer.crs().isGeographic() and max(value.boundingBox().width(), value.boundingBox().height()) > WORLD:
        raise ValueError(
            "The new shape is larger than the world: the layer is in degrees, and so are the distances in the "
            "expression. Nothing was changed."
        )
    return parts[0]
