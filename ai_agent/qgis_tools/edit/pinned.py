from typing import Any

from qgis.core import QgsFeatureRequest

from ai_agent.qgis_tools.common.expressions import build_request

ALL_MARKER = "all"
MISSING = (
    "{count} feature(s) selected during planning no longer exist. Nothing was {done}; review the layer and plan again."
)
STALE = (
    "{count} feature(s) selected during planning no longer match the filter: an earlier step changed them, "
    "or renumbered the layer's features (a shapefile renumbers them after a deletion). Nothing was {done}; "
    "plan this step again once the earlier steps are applied."
)


def pinned_features(layer: Any, pinned: list[Any], request: Any, done: str) -> list[Any]:
    wanted = {int(identifier) for identifier in pinned}
    by_id = QgsFeatureRequest()
    by_id.setFilterFids(list(wanted))
    features = [feature for feature in layer.getFeatures(by_id) if feature.id() in wanted]
    missing = wanted - {feature.id() for feature in features}
    if missing:
        raise ValueError(MISSING.format(count=len(missing), done=done))
    if request is not None:
        # Ids are only stable until the source renumbers: the filter must still pick every pinned feature.
        stale = wanted - {feature.id() for feature in layer.getFeatures(request)}
        if stale:
            raise ValueError(STALE.format(count=len(stale), done=done))
    return features


def chosen_ids(layer: Any, raw_filter: Any, action: str, limit: int) -> list[int]:
    text = str(raw_filter or "").strip()
    if not text:
        raise ValueError(
            f"A filter is required: it takes an explicit choice of features to {action}. "
            f"To {action} every feature, pass the literal filter '{ALL_MARKER}'."
        )
    ids = []
    for feature in layer.getFeatures(build_request("" if text.lower() == ALL_MARKER else text, layer)):
        ids.append(feature.id())
        if len(ids) > limit:
            raise ValueError(f"More than {limit} features match — narrow the filter; bulk changes need a manual step.")
    if not ids:
        raise ValueError(f"No features match this filter, so there is nothing to {action}.")
    return ids


def chosen_features(layer: Any, params: dict[str, Any], action: str, done: str, limit: int) -> list[Any]:
    text = str(params.get("filter") or "").strip()
    pinned = params.get("_feature_ids")
    ids = pinned if isinstance(pinned, list) else chosen_ids(layer, text, action, limit)
    request = build_request(text, layer) if text and text.lower() != ALL_MARKER else None
    return pinned_features(layer, ids, request, done)
