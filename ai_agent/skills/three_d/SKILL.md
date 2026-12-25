---
name: three_d
description: Show the map in 3D — relief from a DEM, vertical exaggeration, camera, buildings raised to their height. Load this for "show in 3D", "terrain view", "tilt the map", "raise the buildings".
tools: [open_3d_view, set_3d_height]
---

# 3D views

`open_3d_view` opens a 3D window with the layers the 2D map shows, or changes
the one that is open. Give everything the request names in one call.

- **Relief.** `terrain_layer` is an elevation raster in the project. Without
  one the scene is flat: say so, and offer to look for a DEM. Low hills look
  flat at true scale: with a city or a plain, `exaggeration` 2 to 5 helps, and
  the answer names the factor.
- **Camera.** `tilt` 0 looks straight down, 60 is a bird's eye view. `heading`
  is where the camera looks: a view "from the south" looks north, so 0.
  `zoom_layer` frames a layer; otherwise the view shows what the 2D map does.
- **Buildings.** `set_3d_height` raises polygons and lines above the terrain.
  `height` is metres: a number, a field with metres, or floors times 3. OSM
  keeps text: `to_real("building:levels") * 3`, with `coalesce(..., 6)` for the
  buildings that have no value, and say how many had none. Queue it together
  with `open_3d_view`.

A geographic project works: QGIS draws the scene in metres by itself. The view
is a window, not data: Undo takes back the heights but leaves the window open.
For what these tools do not cover (light, shadows, point symbols), use
`run_python`.
