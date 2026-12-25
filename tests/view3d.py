from types import SimpleNamespace

import qgis._3d as threed
from qgis.core import QgsCoordinateReferenceSystem, QgsProject


class View3D:
    # The 3D window without OpenGL: real scene settings, a camera that only remembers its place.
    def __init__(self, name=""):
        self._name = name
        self._settings = threed.Qgs3DMapSettings()
        crs = QgsProject.instance().crs()
        self._settings.setCrs(QgsCoordinateReferenceSystem("EPSG:3857") if crs.isGeographic() else crs)
        self._settings.setTerrainSettings(threed.QgsFlatTerrainSettings.create())
        self.look = (None, 0.0, 0.0, 0.0)
        self._camera = SimpleNamespace(
            setLookingAtPoint=lambda *look: setattr(self, "look", look),
            pitch=lambda: self.look[2],
            yaw=lambda: self.look[3],
        )

    def objectName(self):
        return self._name

    def setObjectName(self, name):
        self._name = name

    def mapSettings(self):
        return self._settings

    def cameraController(self):
        return self._camera


def give_3d_views(interface):
    views = []
    interface.createNewMapCanvas3D = lambda name: views.append(View3D(name)) or views[-1]
    interface.mapCanvases3D = lambda: views
    return views
