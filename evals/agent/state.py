import os
from typing import Any

import qgis.utils
from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsDistanceArea,
    QgsFeatureRequest,
    QgsLayoutFrame,
    QgsLayoutItemAttributeTable,
    QgsLayoutItemLegend,
    QgsLayoutItemMap,
    QgsProject,
    QgsRasterLayer,
    QgsRuleBasedRenderer,
    QgsSingleBandPseudoColorRenderer,
    QgsVectorLayer,
)

from ai_agent.qgis_tools.common.layers import crs_authid, geometry_type_name, layer_kind

MAX_SUMMED_FEATURES = 1000
MAX_LISTED_POINTS = 30
POINT_DECIMALS = 4
AREA_DECIMALS = 3
SQUARE_METRES_PER_KM2 = 1_000_000
MEASURING_ELLIPSOID = "EPSG:7030"
LAYOUT_ITEM_PREFIX = "QgsLayoutItem"
FRAMED_LAYER = "districts"
MIN_FILL = 0.6
MAX_FILL = 1.02


def snapshot(folder: str, before: set[str], layers_before: dict[str, str]) -> dict[str, Any]:
    project = QgsProject.instance()
    layers = {
        layer_id: {"name": layer.name(), **layer_state(layer, project)}
        for layer_id, layer in project.mapLayers().items()
    }
    return {
        "project": {
            "crs": project.crs().authid(),
            "layouts": [layout.name() for layout in project.layoutManager().layouts()],
            "layout_items": _layout_items(project),
            "legend_layers": _legend_layers(project),
            "layout_map_on": _layout_map_on(project),
            **_layout_details(project),
            **_map_view(),
            "annotations": _annotations(project),
            "annotation_texts": _annotation_texts(project),
            "bookmarks": [bookmark.name() for bookmark in project.bookmarkManager().bookmarks()],
        },
        "layers": {layers_before[layer_id]: layer for layer_id, layer in layers.items() if layer_id in layers_before},
        "new_layers": [layer for layer_id, layer in layers.items() if layer_id not in layers_before],
        "files": sorted(_files(folder) - before),
    }


def files(folder: str) -> set[str]:
    return _files(folder)


def layer_names() -> dict[str, str]:
    return {layer_id: layer.name() for layer_id, layer in QgsProject.instance().mapLayers().items()}


def layer_state(layer: Any, project: QgsProject) -> dict[str, Any]:
    state: dict[str, Any] = {"kind": layer_kind(layer), "crs": crs_authid(layer)}
    node = project.layerTreeRoot().findLayer(layer.id())
    state["visible"] = bool(node.isVisible()) if node is not None else False
    state["provider"] = str(layer.providerType() or "")
    if layer.hasScaleBasedVisibility():
        state["min_scale"] = round(layer.minimumScale())
    state["blend_mode"] = layer.blendMode().name.removeprefix("CompositionMode_")
    if isinstance(layer, QgsVectorLayer):
        state.update(_vector(layer))
    elif isinstance(layer, QgsRasterLayer):
        renderer = layer.renderer()
        state["renderer"] = renderer.type() if renderer is not None else ""
        state["opacity"] = round(float(renderer.opacity()), 3) if renderer is not None else 1.0
        if isinstance(renderer, QgsSingleBandPseudoColorRenderer):
            state["color_at_max"] = renderer.shader().rasterShaderFunction().colorRampItemList()[-1].color.name()
    return state


def _vector(layer: QgsVectorLayer) -> dict[str, Any]:
    fields = layer.fields()
    count = int(layer.featureCount())
    state: dict[str, Any] = {
        "geometry": geometry_type_name(layer),
        "feature_count": count,
        "fields": [field.name() for field in fields],
        "opacity": round(float(layer.opacity()), 3),
        "labels": bool(layer.labelsEnabled()),
    }
    raised = getattr(layer.renderer3D(), "symbol", None)
    if raised is not None:
        driven = raised().dataDefinedProperties()
        state["height_3d"] = driven.property(type(raised()).PropertyExtrusionHeight).asExpression()
    renderer = layer.renderer()
    if renderer is not None:
        state["renderer"] = renderer.type()
        symbol = renderer.symbol() if hasattr(renderer, "symbol") else None
        if symbol is not None:
            state["symbol_opacity"] = round(float(symbol.opacity()), 3)
            state["color"] = symbol.color().name()
            state["size_from"] = _size_from(symbol)
        if isinstance(renderer, QgsRuleBasedRenderer):
            state["rules"] = _rules(layer, renderer)
        if hasattr(renderer, "classAttribute"):
            state["class_attribute"] = renderer.classAttribute()
        if hasattr(renderer, "ranges"):
            state["classes"] = len(renderer.ranges())
        elif hasattr(renderer, "categories"):
            state["classes"] = len(renderer.categories())
    labeling = layer.labeling()
    settings = getattr(labeling, "settings", None)
    if layer.labelsEnabled() and callable(settings):
        state["label_field"] = settings().fieldName
        if settings().scaleVisibility:
            state["label_min_scale"] = round(settings().minimumScale)
    if count <= MAX_SUMMED_FEATURES:
        state["sums"] = _sums(layer)
        if state["geometry"] == "point" and count <= MAX_LISTED_POINTS:
            state["points_wgs84"] = _points(layer)
        if state["geometry"] == "polygon":
            state["measured_km2"] = _area_km2(layer)
            state["invalid_geometries"] = _invalid(layer)
    return state


def _size_from(symbol: Any) -> list[str]:
    for getter in ("dataDefinedSize", "dataDefinedWidth"):
        grown = getattr(symbol, getter, None)
        if grown is not None and grown().isActive():
            return sorted(grown().referencedFields())
    return []


def _rules(layer: QgsVectorLayer, renderer: QgsRuleBasedRenderer) -> str:
    # How many features every rule draws, the largest symbols first; ELSE takes what is left.
    counts, rest = [], None
    for rule in renderer.rootRule().children():
        if rule.isElse():
            rest = rule
            continue
        request = QgsFeatureRequest().setFilterExpression(rule.filterExpression())
        counts.append([sum(1 for _ in layer.getFeatures(request)), _size(rule)])
    if rest is not None:
        counts.append([int(layer.featureCount()) - sum(count for count, _ in counts), _size(rest)])
    return ", ".join(str(count) for count, _ in sorted(counts, key=lambda item: -item[1]))


def _size(rule: Any) -> float:
    return float(rule.symbol().size()) if hasattr(rule.symbol(), "size") else 0.0


def _sums(layer: QgsVectorLayer) -> dict[str, float]:
    numeric = [field.name() for field in layer.fields() if field.isNumeric()]
    sums = dict.fromkeys(numeric, 0.0)
    for feature in layer.getFeatures():
        for name in numeric:
            value = feature[name]
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                sums[name] += float(value)
    return {name: round(total, 3) for name, total in sums.items()}


def _points(layer: QgsVectorLayer) -> list[list[float]]:
    transform = QgsCoordinateTransform(
        layer.crs(), QgsCoordinateReferenceSystem("EPSG:4326"), QgsProject.instance().transformContext()
    )
    points = []
    for feature in layer.getFeatures():
        geometry = feature.geometry()
        if geometry is None or geometry.isEmpty():
            continue
        for part in geometry.asMultiPoint() if geometry.isMultipart() else [geometry.asPoint()]:
            point = transform.transform(part)
            points.append([round(point.x(), POINT_DECIMALS), round(point.y(), POINT_DECIMALS)])
    return points


def _area_km2(layer: QgsVectorLayer) -> float:
    measure = QgsDistanceArea()
    measure.setSourceCrs(layer.crs(), QgsProject.instance().transformContext())
    measure.setEllipsoid(MEASURING_ELLIPSOID)
    total = 0.0
    for feature in layer.getFeatures():
        geometry = feature.geometry()
        if geometry is not None and not geometry.isEmpty():
            total += measure.measureArea(geometry)
    return round(total / SQUARE_METRES_PER_KM2, AREA_DECIMALS)


def _invalid(layer: QgsVectorLayer) -> int:
    shapes = (feature.geometry() for feature in layer.getFeatures())
    return sum(1 for shape in shapes if not shape.isEmpty() and not shape.isGeosValid())


def _layout_items(project: QgsProject) -> list[str]:
    kinds = set()
    for layout in project.layoutManager().layouts():
        for item in layout.items():
            name = type(item).__name__
            if name.startswith(LAYOUT_ITEM_PREFIX) and len(name) > len(LAYOUT_ITEM_PREFIX):
                kinds.add(name[len(LAYOUT_ITEM_PREFIX) :].lower())
    return sorted(kinds)


def _legend_layers(project: QgsProject) -> list[str]:
    legends = [
        item
        for layout in project.layoutManager().layouts()
        for item in layout.items()
        if isinstance(item, QgsLayoutItemLegend)
    ]
    return sorted({node.name() for legend in legends for node in legend.model().rootGroup().findLayers()})


def _layout_map_on(project: QgsProject) -> list[str]:
    # The districts a layout map is framed on: whole and filling most of it.
    framed = set()
    maps = [item for layout in project.layoutManager().layouts() for item in layout.items()]
    for layer in project.mapLayersByName(FRAMED_LAYER):
        for item in maps:
            if not isinstance(item, QgsLayoutItemMap):
                continue
            shown = item.extent()
            transform = QgsCoordinateTransform(layer.crs(), item.crs(), project)
            for feature in layer.getFeatures():
                box = transform.transformBoundingBox(feature.geometry().boundingBox())
                fill = max(box.width() / shown.width(), box.height() / shown.height())
                if MIN_FILL <= fill <= MAX_FILL and shown.contains(box.center()):
                    framed.add(str(feature["name"]))
    return sorted(framed)


def _layout_details(project: QgsProject) -> dict[str, Any]:
    items = [item for layout in project.layoutManager().layouts() for item in layout.items()]
    maps = [item for item in items if isinstance(item, QgsLayoutItemMap)]
    tables = [item.multiFrame() for item in items if isinstance(item, QgsLayoutFrame)]
    atlases = [layout.atlas() for layout in project.layoutManager().printLayouts()]
    return {
        "layout_grids": sum(1 for item in maps if item.grids().size() and item.grid().enabled()),
        "layout_overviews": sum(1 for item in maps if item.overviews().size() and item.overview().linkedMap()),
        "layout_tables": [
            {"layer": table.vectorLayer().name(), "rows": len(table.contents())}
            for table in tables
            if isinstance(table, QgsLayoutItemAttributeTable) and table.vectorLayer() is not None
        ],
        "atlas_pages": sum(atlas.updateFeatures() for atlas in atlases if atlas.enabled()),
    }


def _map_view() -> dict[str, Any]:
    if qgis.utils.iface is None:
        return {}
    canvas = qgis.utils.iface.mapCanvas()
    return {
        "map_scale": round(canvas.scale()),
        "map_rotation": round(canvas.rotation()),
        "views_3d": [_view_3d(view) for view in qgis.utils.iface.mapCanvases3D()],
    }


def _view_3d(view: Any) -> dict[str, Any]:
    terrain = view.mapSettings().terrainSettings()
    return {
        "terrain": terrain.layer().name() if hasattr(terrain, "layer") and terrain.layer() else "flat",
        "exaggeration": terrain.verticalScale(),
        "tilted": view.cameraController().pitch() > 0,
    }


def _annotations(project: QgsProject) -> int:
    try:
        return len(project.mainAnnotationLayer().items())
    except Exception:
        return 0


def _annotation_texts(project: QgsProject) -> list[str]:
    try:
        items = project.mainAnnotationLayer().items().values()
    except Exception:
        return []
    return [str(item.text()) for item in items if hasattr(item, "text")]


def _files(folder: str) -> set[str]:
    found = set()
    for root, _dirs, names in os.walk(folder):
        for name in names:
            found.add(os.path.relpath(os.path.join(root, name), folder))
    return found
