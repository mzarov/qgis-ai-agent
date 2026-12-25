from math import isfinite
from typing import Any

from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject, QgsRectangle, QgsVectorLayer

from ai_agent.qgis_tools.common.layers import canvas_extent, find_layer_by_name, safe_extent

CANVAS = "canvas"
DEGENERATE_PADDING_RATIO = 0.05
POINT_PADDING_DEGREES = 0.01
POINT_PADDING_MAP_UNITS = 1.0


def zoom_map(item: Any, extent: QgsRectangle) -> None:
    try:
        item.zoomToExtent(extent)
    except Exception:
        item.setExtent(extent)


def map_view(properties: dict[str, Any]) -> tuple[QgsRectangle, QgsCoordinateReferenceSystem | None]:
    wanted = str(properties.get("extent") or CANVAS).strip()
    if wanted.lower() == CANVAS:
        return canvas_extent(), None
    layer = find_layer_by_name(wanted)
    extent = safe_extent(layer)
    if isinstance(layer, QgsVectorLayer) and (not layer.isSpatial() or layer.featureCount() == 0):
        raise ValueError(f"Layer '{wanted}' has no spatial features to show in a map.")
    if extent is None or not _finite_extent(extent):
        raise ValueError(f"Layer '{wanted}' has no extent — it may be empty.")
    source_crs = layer.crs()
    if not source_crs.isValid():
        raise ValueError(f"Layer '{wanted}' has no valid CRS. Assign its coordinate system before creating a map.")
    if extent.isEmpty():
        if not isinstance(layer, QgsVectorLayer) or not _has_spatial_features(layer):
            raise ValueError(f"Layer '{wanted}' has no spatial features to show in a map.")
        extent = _padded_extent(extent, source_crs.isGeographic())
    project = QgsProject.instance()
    target_crs = project.crs() if project.crs().isValid() else source_crs
    if source_crs != target_crs:
        extent = QgsCoordinateTransform(source_crs, target_crs, project).transformBoundingBox(extent)
    if not _finite_extent(extent) or extent.isEmpty():
        raise ValueError(f"Layer '{wanted}' cannot be displayed in the map coordinate system.")
    return extent, target_crs


def _has_spatial_features(layer: QgsVectorLayer) -> bool:
    return any(feature.hasGeometry() and not feature.geometry().isEmpty() for feature in layer.getFeatures())


def _finite_extent(extent: QgsRectangle) -> bool:
    return all(
        isfinite(value) for value in (extent.xMinimum(), extent.yMinimum(), extent.xMaximum(), extent.yMaximum())
    )


def _padded_extent(extent: QgsRectangle, geographic: bool) -> QgsRectangle:
    minimum = POINT_PADDING_DEGREES if geographic else POINT_PADDING_MAP_UNITS
    padding = max(extent.width(), extent.height()) * DEGENERATE_PADDING_RATIO
    padding = max(padding, minimum)
    x_padding = padding if extent.width() <= 0 else 0.0
    y_padding = padding if extent.height() <= 0 else 0.0
    return QgsRectangle(
        extent.xMinimum() - x_padding,
        extent.yMinimum() - y_padding,
        extent.xMaximum() + x_padding,
        extent.yMaximum() + y_padding,
    )
