from math import isfinite
from typing import Any

from qgis.core import QgsRectangle, QgsVectorLayer

from ai_agent.qgis_tools.common.expressions import build_request
from ai_agent.qgis_tools.common.layers import safe_extent

DEGENERATE_PADDING_RATIO = 0.05
POINT_PADDING_DEGREES = 0.01
POINT_PADDING_MAP_UNITS = 500.0
FEATURE_MARGIN = 1.1


def layer_extent(layer: Any, filter_text: str = "") -> Any:
    return features_extent(layer, filter_text) if filter_text else safe_extent(layer)


def features_extent(layer: Any, filter_text: str) -> QgsRectangle:
    if not isinstance(layer, QgsVectorLayer):
        raise ValueError(f"Layer '{layer.name()}' is not a vector layer, so a filter cannot pick features from it.")
    extent = None
    for feature in layer.getFeatures(build_request(filter_text, layer)):
        if not feature.hasGeometry():
            continue
        box = feature.geometry().boundingBox()
        if extent is None:
            extent = QgsRectangle(box)
        else:
            extent.combineExtentWith(box)
    if extent is None:
        raise ValueError(
            f"No feature of layer '{layer.name()}' with a geometry matches the filter {filter_text}. "
            "Check the spelling of the value with get_field_values."
        )
    if extent.isEmpty():
        extent = padded_extent(extent, layer.crs().isGeographic())
    extent.scale(FEATURE_MARGIN)
    return extent


def finite_extent(extent: QgsRectangle) -> bool:
    return all(
        isfinite(value) for value in (extent.xMinimum(), extent.yMinimum(), extent.xMaximum(), extent.yMaximum())
    )


def padded_extent(extent: QgsRectangle, geographic: bool) -> QgsRectangle:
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
