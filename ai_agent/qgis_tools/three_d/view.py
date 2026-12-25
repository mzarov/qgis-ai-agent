from typing import Any

from qgis.core import QgsCoordinateTransform, QgsPointXY, QgsProject, QgsRasterLayer, QgsRectangle, QgsVector3D

from ai_agent.qgis_tools.common.layers import find_layer_by_id, find_layer_by_name
from ai_agent.qgis_tools.common.three_d import load_3d

FLAT = "flat"
RASTER_PROVIDER = "gdal"
IMAGE_BANDS = 3
FRAMING = 1.2
NOT_SUPPORTED = (
    "This QGIS build cannot open a 3D view from code — the API is missing. "
    "Ask the user to open one through View → 3D Map Views."
)
NO_EXTENT = "The project has no layer with an extent, so there is nothing to show in 3D. Add a layer first."


def main_window() -> Any:
    try:
        from qgis.utils import iface
    except Exception:
        return None
    return iface if callable(getattr(iface, "createNewMapCanvas3D", None)) else None


def open_views() -> list[Any]:
    window = main_window()
    if window is None or load_3d() is None:
        raise ValueError(NOT_SUPPORTED)
    return [view for view in window.mapCanvases3D() if view is not None]


def view_named(name: str) -> Any:
    # A view the user opened carries no name here: without a name the latest one is meant.
    views = open_views()
    return next((view for view in reversed(views) if not name or view.objectName() == name), None)


def new_view(name: str) -> Any:
    open_views()
    # QGIS answers an empty project with a modal box, which would hold the whole run.
    if QgsProject.instance().viewSettings().fullExtent().isEmpty():
        raise ValueError(NO_EXTENT)
    view = main_window().createNewMapCanvas3D(name)
    if view is None:
        raise ValueError("QGIS did not open the 3D view.")
    view.setObjectName(name)
    return view


def elevation_layer(name: str, layer_id: str = "") -> QgsRasterLayer:
    layer = find_layer_by_id(layer_id) if layer_id else find_layer_by_name(name)
    if not isinstance(layer, QgsRasterLayer) or layer.providerType() != RASTER_PROVIDER:
        raise ValueError(f"Layer '{layer.name()}' is not an elevation raster; terrain needs a DEM file in the project.")
    if layer.bandCount() >= IMAGE_BANDS:
        raise ValueError(f"Layer '{layer.name()}' has {layer.bandCount()} bands: it is an image, not elevation.")
    return layer


def set_terrain(view: Any, layer: QgsRasterLayer | None, flat: bool, exaggeration: float | None) -> None:
    module, settings = load_3d(), view.mapSettings()
    current = settings.terrainSettings()
    if layer is not None:
        terrain = module.QgsDemTerrainSettings.create()
        terrain.setLayer(layer)
        terrain.setVerticalScale(current.verticalScale())
    elif flat:
        terrain = module.QgsFlatTerrainSettings.create()
    else:
        terrain = current.clone()
    if exaggeration is not None:
        terrain.setVerticalScale(exaggeration)
    settings.setTerrainSettings(terrain)


def terrain_layer(view: Any) -> Any:
    layer = getattr(view.mapSettings().terrainSettings(), "layer", None)
    return layer() if callable(layer) else None


def frame(view: Any, layer: Any, tilt: float, heading: float) -> None:
    settings = view.mapSettings()
    if layer is None:
        canvas = main_window().mapCanvas()
        extent, crs = canvas.extent(), canvas.mapSettings().destinationCrs()
    else:
        extent, crs = layer.extent(), layer.crs()
    box = _transformed(extent, crs, settings.crs())
    middle = box.center()
    # QGIS moves the scene's origin along with the camera, height included.
    target = settings.mapToWorldCoordinates(QgsVector3D(middle.x(), middle.y(), _ground(view, middle)))
    # QGIS counts the yaw against the compass.
    view.cameraController().setLookingAtPoint(target, max(box.width(), box.height()) * FRAMING, tilt, -heading % 360)


def heading_of(view: Any) -> float:
    return float(-view.cameraController().yaw() % 360)


def _transformed(extent: QgsRectangle, source: Any, target: Any) -> QgsRectangle:
    if not source.isValid() or source == target:
        return extent
    return QgsCoordinateTransform(source, target, QgsProject.instance()).transformBoundingBox(extent)


def _ground(view: Any, point: QgsPointXY) -> float:
    layer = terrain_layer(view)
    if layer is None:
        return 0.0
    settings = view.mapSettings()
    place = QgsCoordinateTransform(settings.crs(), layer.crs(), QgsProject.instance()).transform(point)
    height, found = layer.dataProvider().sample(place, 1)
    return float(height) * float(settings.terrainSettings().verticalScale()) if found else 0.0
