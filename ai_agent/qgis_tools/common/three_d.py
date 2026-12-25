import importlib
from typing import Any


def load_3d() -> Any:
    # Not only a lookup: iface.createNewMapCanvas3D() and mapCanvases3D() crash QGIS until this module is imported.
    try:
        return importlib.import_module("qgis._3d")
    except Exception:
        return None
