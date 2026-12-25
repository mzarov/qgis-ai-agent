from typing import Any

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.common.layers import find_layer_by_id, find_layer_by_name
from ai_agent.qgis_tools.three_d.view import (
    FLAT,
    elevation_layer,
    frame,
    heading_of,
    new_view,
    set_terrain,
    terrain_layer,
    view_named,
)

DEFAULT_NAME = "3D Map"
DEFAULT_TILT = 50.0
MAX_TILT = 90.0
MAX_EXAGGERATION = 100.0
CAMERA = ("tilt", "heading", "zoom_layer")


class Open3dViewTool(BaseTool):
    name = "open_3d_view"
    description = (
        "Open a 3D map view of the visible layers, or change the one that is open: terrain from a DEM, vertical "
        "exaggeration, camera. Another name opens another view."
    )
    skill = "three_d"
    safety = SAFETY_WRITE
    egress = EGRESS_METADATA
    external_effect = False
    network_access = False
    argument_aliases = {"terrain": "terrain_layer", "vertical_scale": "exaggeration", "pitch": "tilt"}
    constraints = ["Needs a QGIS build with 3D support", "Exaggeration needs terrain"]
    examples = ["Show the relief in 3D", "Make the hills three times higher", "Look at the city from the south"]
    params_schema = [
        {
            "name": "name",
            "type": "string",
            "description": f"View name; without it the open view is changed, or '{DEFAULT_NAME}' opened",
            "required": False,
        },
        {
            "name": "terrain_layer",
            "type": "string",
            "description": f"DEM raster in the project that gives the relief, or '{FLAT}'",
            "required": False,
        },
        {
            "name": "exaggeration",
            "type": "number",
            "description": "How many times higher the relief is drawn, 1 is true to scale",
            "required": False,
        },
        {
            "name": "tilt",
            "type": "number",
            "description": f"Camera angle: 0 straight down, 90 from the side; a new view has {DEFAULT_TILT:g}",
            "required": False,
        },
        {
            "name": "heading",
            "type": "number",
            "description": "Compass direction the camera looks in: 0 north, 90 east",
            "required": False,
        },
        {
            "name": "zoom_layer",
            "type": "string",
            "description": "Layer to frame; default what the 2D map shows",
            "required": False,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        view = view_named(_name(params))
        _checked(params)
        prepared = dict(params)
        terrain = _text(params, "terrain_layer")
        if terrain and terrain.lower() != FLAT:
            prepared["_terrain_id"] = elevation_layer(terrain).id()
        if _text(params, "zoom_layer"):
            prepared["_zoom_id"] = find_layer_by_name(_text(params, "zoom_layer")).id()
        if view is None:
            _refuse_flat(params, None)
        return prepared

    def summarize_call(self, params: dict[str, Any]) -> str:
        terrain, times = _text(params, "terrain_layer"), params.get("exaggeration")
        if terrain and terrain.lower() != FLAT:
            text = tr("3D view with relief from '{0}'").format(terrain)
        else:
            text = tr("3D view '{0}'").format(_name(params) or DEFAULT_NAME)
        return text + (tr(", heights ×{0}").format(times) if times else "") + "."

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        exaggeration, tilt, heading = _checked(params)
        terrain = _text(params, "terrain_layer")
        flat = terrain.lower() == FLAT
        raster = elevation_layer(terrain, params.get("_terrain_id") or "") if terrain and not flat else None
        zoom = _zoom_layer(params)
        view = view_named(_name(params))
        _refuse_flat(params, view)
        opened = view is None
        if view is None:
            view = new_view(_name(params) or DEFAULT_NAME)
        if terrain or exaggeration is not None:
            set_terrain(view, raster, flat, exaggeration)
        camera = view.cameraController()
        # From straight above, relief looks like the plain map.
        from_above = opened or (raster is not None and camera.pitch() < 1)
        if from_above or any(params.get(key) is not None for key in CAMERA):
            old_tilt, old_heading = (DEFAULT_TILT, 0.0) if from_above else (camera.pitch(), heading_of(view))
            frame(view, zoom, old_tilt if tilt is None else tilt, old_heading if heading is None else heading)
        relief = terrain_layer(view)
        return {
            "view": view.objectName() or DEFAULT_NAME,
            "opened": opened,
            "terrain": relief.name() if relief is not None else FLAT,
            "exaggeration": view.mapSettings().terrainSettings().verticalScale(),
            "tilt": round(camera.pitch(), 1),
            "heading": round(heading_of(view), 1),
        }

    def confirm_applied(self, params: dict[str, Any], payload: dict[str, Any]) -> bool | None:
        view = view_named(_name(params))
        if view is None:
            return False
        relief = terrain_layer(view)
        wanted = params.get("_terrain_id")
        return wanted is None or (relief is not None and relief.id() == wanted)


def _text(params: dict[str, Any], key: str) -> str:
    return str(params.get(key) or "").strip()


def _name(params: dict[str, Any]) -> str:
    return _text(params, "name")


def _checked(params: dict[str, Any]) -> tuple[float | None, float | None, float | None]:
    exaggeration, tilt, heading = (
        None if params.get(key) is None else float(params[key]) for key in ("exaggeration", "tilt", "heading")
    )
    if exaggeration is not None and not 0 < exaggeration <= MAX_EXAGGERATION:
        raise ValueError(f"exaggeration is above 0 and at most {MAX_EXAGGERATION:g}; 1 is true to scale.")
    if tilt is not None and not 0 <= tilt <= MAX_TILT:
        raise ValueError("tilt runs from 0 (straight down) to 90 (from the side).")
    return exaggeration, tilt, None if heading is None else heading % 360


def _refuse_flat(params: dict[str, Any], view: Any) -> None:
    terrain = _text(params, "terrain_layer")
    relief = bool(terrain) and terrain.lower() != FLAT
    kept = not terrain and view is not None and terrain_layer(view) is not None
    if params.get("exaggeration") is not None and not relief and not kept:
        raise ValueError("The scene is flat, so there is nothing to exaggerate. Give terrain_layer, a DEM raster.")


def _zoom_layer(params: dict[str, Any]) -> Any:
    if params.get("_zoom_id"):
        return find_layer_by_id(params["_zoom_id"])
    name = _text(params, "zoom_layer")
    return find_layer_by_name(name) if name else None
