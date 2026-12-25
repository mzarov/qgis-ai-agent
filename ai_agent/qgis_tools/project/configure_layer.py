from typing import Any

from qgis.core import QgsVectorLayer

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.common import params
from ai_agent.qgis_tools.common.layer_meta import layer_scale_limits, scale_limits, subset_filter
from ai_agent.qgis_tools.common.layers import bind_layer_reference, pinned_layer, target_reference
from ai_agent.qgis_tools.common.properties import (
    CLOSER_THAN,
    FARTHER_THAN,
    SCALE_LIMITS,
    check_scales,
    properties_of,
    shown,
)
from ai_agent.qgis_tools.project.catalogues import LAYER_PROPERTIES
from ai_agent.qgis_tools.project.layer_source import (
    apply_filter,
    apply_source,
    checked_filter,
    checked_source,
    counts,
    opened,
    reads_from,
)
from ai_agent.qgis_tools.project.tree import (
    ROOT_GROUP,
    drawn_like_panel,
    ensure_group,
    find_layer,
    follow_in_drawing_order,
    group_title,
    layer_names,
    parent_of,
    tree_node,
)


class ConfigureLayerTool(BaseTool):
    name = "configure_layer"
    description = (
        "Change a layer in the project: name, visibility, group in the layer tree, position "
        "inside the group, a filter that shows only some of its features, the map scales it is drawn at, "
        "the path of its file. "
        "Leaves the data and the styling alone."
    )
    skill = "project"
    safety = SAFETY_WRITE
    egress = EGRESS_METADATA
    external_effect = False
    network_access = False
    constraints = [
        "A layer with this name must exist in the project",
        "All properties go in one call, not several",
    ]
    examples = [
        "Hide the roads layer",
        "Rename the layer to 'City roads'",
        "Move the rivers to the top",
        "Show only the schools with more than 1000 places",
    ]
    params_schema = [
        params.layer_name(),
        {
            "name": "properties",
            "type": "object",
            "description": (
                "What to change, as key-value pairs: "
                '{"name": "City roads", "visible": false, "group": "Transport", '
                '"position": 0, "filter": "\\"places\\" > 1000", "closer_than": 25000, '
                '"source": "/data/roads.gpkg"}. '
                "Pass only what actually changes; an empty filter shows everything again."
            ),
            "required": True,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = find_layer(target_reference(params))
        properties = LAYER_PROPERTIES.coerce_all(properties_of(params, LAYER_PROPERTIES.subject))
        if not properties:
            raise ValueError("No property was given. Available: " + ", ".join(LAYER_PROPERTIES.names()) + ".")
        _check_name(properties, layer.name())
        if "source" in properties:
            properties["source"] = checked_source(layer, properties["source"])
        if "filter" in properties:
            read = opened(layer, properties["source"]) if "source" in properties else layer
            properties["filter"] = checked_filter(read, properties["filter"])
        check_scales(*_wanted_scales(layer, properties))
        prepared = bind_layer_reference(params, layer)
        prepared["properties"] = properties
        return prepared

    def summarize_call(self, params: dict[str, Any]) -> str:
        layer_name = (params.get("layer_name") or "").strip()
        try:
            properties = properties_of(params, LAYER_PROPERTIES.subject)
        except ValueError:
            return tr("Changing layer '{0}'.").format(layer_name)
        return tr("Changing layer '{0}': {1}.").format(layer_name, shown(properties, LAYER_PROPERTIES))

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layer = find_layer(target_reference(params))
        properties = LAYER_PROPERTIES.coerce_all(properties_of(params, LAYER_PROPERTIES.subject))
        node = tree_node(layer)
        data = _apply_data(layer, properties)
        if properties.get("visible"):
            # Checking the layer alone leaves it undrawn inside a hidden group.
            node.setItemVisibilityCheckedParentRecursive(True)
        elif "visible" in properties:
            node.setItemVisibilityChecked(False)
        if SCALE_LIMITS & properties.keys():
            low, high = _wanted_scales(layer, properties)
            layer.setMinimumScale(low)
            layer.setMaximumScale(high)
            layer.setScaleBasedVisibility(bool(low or high))
            layer.triggerRepaint()
        if "name" in properties:
            layer.setName(properties["name"])
        if "group" in properties or "position" in properties:
            node = _move(node, properties)
            follow_in_drawing_order(node)
        return {
            "layer": layer.name(),
            "visible": _visible(node),
            "group": group_title(node),
            "applied": sorted(properties),
            **data,
        }

    def confirm_applied(self, params: dict[str, Any], payload: dict[str, Any]) -> bool | None:
        layer = pinned_layer(params)
        if layer is None:
            return False
        properties = params.get("properties") or {}
        try:
            node = tree_node(layer)
        except ValueError:
            return False
        if "name" in properties and layer.name() != properties["name"]:
            return False
        if "source" in properties and not reads_from(layer, properties["source"]):
            return False
        if "filter" in properties and layer.subsetString() != properties["filter"]:
            return False
        if SCALE_LIMITS & properties.keys() and layer_scale_limits(layer) != scale_limits(
            *_wanted_scales(layer, properties)
        ):
            return False
        if "visible" in properties and _visible(node) != bool(properties["visible"]):
            return False
        if "group" in properties and group_title(node) != (str(properties["group"]).strip() or ROOT_GROUP):
            return False
        if "position" in properties and not _at_position(node, properties["position"]):
            return False
        return drawn_like_panel(node) if "group" in properties or "position" in properties else True


def _apply_data(layer: Any, properties: dict[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if "source" in properties:
        kept = subset_filter(layer)
        lost = apply_source(layer, checked_source(layer, properties["source"]))
        if kept and "filter" not in properties:
            apply_filter(layer, kept)
        if lost:
            data["missing_fields"] = lost
    if "filter" in properties:
        apply_filter(layer, checked_filter(layer, properties["filter"]))
    if isinstance(layer, QgsVectorLayer) and ("source" in properties or "filter" in properties):
        data.update(counts(layer))
    return data


def _wanted_scales(layer: Any, properties: dict[str, Any]) -> tuple[float, float]:
    # A layer without limits still holds QGIS's own default numbers.
    now = layer_scale_limits(layer)
    low, high = (float(properties.get(key, now.get(key, 0))) for key in (CLOSER_THAN, FARTHER_THAN))
    return low, high


def _move(node: Any, properties: dict[str, Any]) -> Any:
    source = parent_of(node)
    target = ensure_group(properties["group"]) if "group" in properties else source
    clone = node.clone()
    target.insertChildNode(_insertion_index(node, source, target, properties), clone)
    source.removeChildNode(node)
    return clone


def _insertion_index(node: Any, source: Any, target: Any, properties: dict[str, Any]) -> int:
    wanted = max(0, int(properties.get("position", 0))) if "position" in properties else 0
    siblings = list(target.children())
    index = min(wanted, len(siblings))
    if target is source and node in siblings and siblings.index(node) < index:
        index += 1
    return min(index, len(siblings))


def _at_position(node: Any, position: Any) -> bool:
    siblings = list(parent_of(node).children())
    wanted = min(max(0, int(position)), len(siblings) - 1)
    return node in siblings and siblings.index(node) == wanted


def _visible(node: Any) -> bool:
    try:
        return bool(node.isVisible())
    except Exception:
        return True


def _check_name(properties: dict[str, Any], current: str) -> None:
    if "name" not in properties:
        return
    wanted = str(properties["name"] or "").strip()
    if not wanted:
        raise ValueError("The layer name cannot be empty. Leave name out to keep the current one.")
    if wanted != current and wanted in layer_names():
        raise ValueError(f"A layer named '{wanted}' is already in the project — pick another name.")
    properties["name"] = wanted
