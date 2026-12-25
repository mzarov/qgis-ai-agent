from typing import Any

from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject, QgsRectangle, QgsVectorLayer

from ai_agent.qgis_tools.common.extents import finite_extent, layer_extent, padded_extent
from ai_agent.qgis_tools.common.layers import canvas_extent, find_layer_by_name

CANVAS = "canvas"


def zoom_map(item: Any, extent: QgsRectangle) -> None:
    try:
        item.zoomToExtent(extent)
    except Exception:
        item.setExtent(extent)


def map_view(properties: dict[str, Any]) -> tuple[QgsRectangle, QgsCoordinateReferenceSystem | None]:
    wanted = str(properties.get("extent") or CANVAS).strip()
    filter_text = str(properties.get("filter") or "").strip()
    if wanted.lower() == CANVAS:
        if filter_text:
            raise ValueError("A map's filter needs extent to be the layer whose features it frames.")
        return canvas_extent(), None
    layer = find_layer_by_name(wanted)
    extent = layer_extent(layer, filter_text)
    if isinstance(layer, QgsVectorLayer) and (not layer.isSpatial() or layer.featureCount() == 0):
        raise ValueError(f"Layer '{wanted}' has no spatial features to show in a map.")
    if extent is None or not finite_extent(extent):
        raise ValueError(f"Layer '{wanted}' has no extent — it may be empty.")
    source_crs = layer.crs()
    if not source_crs.isValid():
        raise ValueError(f"Layer '{wanted}' has no valid CRS. Assign its coordinate system before creating a map.")
    if extent.isEmpty():
        if not isinstance(layer, QgsVectorLayer) or not _has_spatial_features(layer):
            raise ValueError(f"Layer '{wanted}' has no spatial features to show in a map.")
        extent = padded_extent(extent, source_crs.isGeographic())
    project = QgsProject.instance()
    target_crs = project.crs() if project.crs().isValid() else source_crs
    if source_crs != target_crs:
        extent = QgsCoordinateTransform(source_crs, target_crs, project).transformBoundingBox(extent)
    if not finite_extent(extent) or extent.isEmpty():
        raise ValueError(f"Layer '{wanted}' cannot be displayed in the map coordinate system.")
    return extent, target_crs


def _has_spatial_features(layer: QgsVectorLayer) -> bool:
    return any(feature.hasGeometry() and not feature.geometry().isEmpty() for feature in layer.getFeatures())
