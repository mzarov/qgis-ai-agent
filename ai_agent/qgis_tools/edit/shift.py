import math
from typing import Any

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsDistanceArea,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
)

from ai_agent.qgis_tools.common.layers import WGS84

ELLIPSOID = "EPSG:7030"
MAX_LONGITUDE = 180.0
MAX_LATITUDE = 90.0
LONLAT_DECIMALS = 6


def center(geometry: QgsGeometry) -> QgsPointXY:
    middle = geometry.centroid()
    if middle.isNull():
        raise ValueError("A chosen feature has no usable geometry, so it cannot be moved.")
    return middle.asPoint()


def lonlat(layer: Any, point: QgsPointXY) -> list[float]:
    moved = _transform(layer.crs(), _crs(WGS84)).transform(point)
    return [round(moved.x(), LONLAT_DECIMALS), round(moved.y(), LONLAT_DECIMALS)]


def by_metres(layer: Any, start: QgsPointXY, east: float, north: float) -> tuple[float, float]:
    # Map units are not metres: a degree layer has none, and Web Mercator stretches them away from the equator.
    if not layer.crs().isValid():
        raise ValueError(
            f"Layer '{layer.name()}' has no CRS, so metres mean nothing in it. Set it with set_layer_crs, "
            "or shift in its own units with expression: translate($geometry, dx, dy)."
        )
    wgs84 = _crs(WGS84)
    measure = QgsDistanceArea()
    measure.setSourceCrs(wgs84, QgsProject.instance().transformContext())
    measure.setEllipsoid(ELLIPSOID)
    origin = _transform(layer.crs(), wgs84).transform(start)
    target = measure.computeSpheroidProject(origin, math.hypot(east, north), math.atan2(east, north))
    end = _transform(wgs84, layer.crs()).transform(target)
    return end.x() - start.x(), end.y() - start.y()


def to_point(layer: Any, start: QgsPointXY, target: list[float], crs_text: str) -> tuple[float, float]:
    source = _crs(crs_text or WGS84)
    x, y = target
    if source.isGeographic() and (abs(x) > MAX_LONGITUDE or abs(y) > MAX_LATITUDE):
        raise ValueError(f"[{x}, {y}] is not [longitude, latitude] in degrees; give crs for projected coordinates.")
    end = QgsPointXY(x, y)
    if layer.crs().isValid():
        end = _transform(source, layer.crs()).transform(end)
    return end.x() - start.x(), end.y() - start.y()


def _crs(text: str) -> QgsCoordinateReferenceSystem:
    crs = QgsCoordinateReferenceSystem(text)
    if not crs.isValid():
        raise ValueError(f"Unknown CRS '{text}'. Give an authority id such as {WGS84} or EPSG:32637.")
    return crs


def _transform(source: Any, target: Any) -> QgsCoordinateTransform:
    return QgsCoordinateTransform(source, target, QgsProject.instance())
