---
name: layout
description: Print output — a page with map, title, legend, scale bar, north arrow, picture, table, overview map or coordinate grid, exported to PDF or PNG; an atlas, a page per feature. Load this for "print", "PDF", "map sheet", "atlas"; a data file is export_layer in project.
tools: [list_layouts, describe_layout, render_layout, create_layout, add_layout_item, configure_layout_item, remove_layout_item, configure_atlas, export_layout]
---

# Print layouts

A layout is a page composed of items: a map, labels, a legend, a scale bar.
Everything is measured in **millimetres from the top-left corner of the page**.
There is no grid and no fixed zones — you place items yourself and then look at
the result.

## The workflow

1. `create_layout` — page size and orientation. Landscape A4 (297×210) is the
   default and fits most single-map sheets. Landscape sizes in mm: A5 210×148,
   A4 297×210, A3 420×297, A2 594×420, Letter 279.4×215.9; portrait swaps them.
   Scale every position below to the page you chose.
2. `apply_now`: an item is refused until its layout exists. Then
   `add_layout_item` for each piece, all queued in the same turn. Give every
   item a readable `id` (`map-1`, `title`) — you will address them later.
3. After the user applies, the verification pass runs. If `render_layout` is
   in your tool list, call it and **look at the image**; otherwise judge the
   page from the `describe_layout` geometry. Fix what you find with
   `configure_layout_item` (move, resize, retext, legend layers, map extent) or `remove_layout_item` —
   those fixes queue into a new plan.
4. `export_layout` to PDF or PNG when the user wants a file.

When you can see images, the looking step is not optional politeness — it is
how composition quality happens. Numeric positions from `describe_layout` tell
you *whether* boxes overlap; only the rendered image tells you whether the page
*reads well*. Without `render_layout`, check the numbers against the guidance
below: margins, overlaps, the map's share of the page.

## Composition guidance

These are starting points, not rules the plugin enforces — adjust by eye:

- keep ~10 mm of margin on every side; nothing touches the page edge
- the map is the hero: give it most of the page
- the title is a `label` in the top band, font_size 18–24
- the legend goes beside or below the map, not across its middle; on a busy
  map a corner placement over water or empty area works
- the scale bar sits in the bottom-left of the map area
- a small attribution label (font_size 6–8) in the bottom-right corner when
  the data needs crediting (OSM does)

On an A4 landscape page (297×210) a sane single-map start is: title at
(10, 8) width 277, map at (10, 24) size 200×170, legend at (218, 24) width
69, scale bar at (14, 180).

## Item properties

- `map`: `extent` — `canvas` (default, what the user sees) or a layer name
  to frame that layer; add `filter`, an expression, to frame only its matching
  features ("zoom the map to Sokol" is `extent: districts`,
  `filter: "name" = 'Sokol'`). The frame keeps its shape and a small margin, so
  neighbours or blank paper beside the object are normal: do not chase them.
  `grid: true` draws a coordinate grid with labels in degrees and picks the
  spacing; `{interval: 1000, crs: "EPSG:32637"}` sets metres. The labels stand
  outside the frame: leave 5 mm around the map. A small locator map is a
  second map with `extent`, a layer that covers the wider area, and
  `overview_of: map-1`: without it the place of `map-1` is not marked
- `label`: `text` (required), `font_size`
- `legend`: `title`, `map_id` (defaults to the first map), `layers` — the names
  of the layers to show. Name them when the project holds tables or layers the
  sheet is not about. Never trim a legend with `run_python`: its tree is the
  project's own, and removing a node there removes the layer
- `scale_bar`: `style` — `single_box` (default), `double_box`, `ticks`,
  `numeric`; `map_id`
- `north_arrow`: `style` — `simple` (default), `compass`, `triangle`; about
  15×15 mm in a corner of the map
- `picture`: `path` — an image file on disk (a logo)
- `table`: `layer`, and as needed `fields`, `headings` (one per field, in the
  user's language), `sort_by`, `descending`, `limit`, `filter`, `font_size`. It
  takes the size its rows need, so leave out width and height; one that does not
  fit is refused with the size it needs. To change it, remove it and add it again

A legend, a scale bar and a north arrow need a map in the layout — queue the
map first, in the same batch is fine: items are applied in queue order.

## Atlas

"A separate page for each district" is one layout with one map, then
`configure_atlas` on the districts, then one `export_layout` to PDF — never a
layout per feature. The map follows the feature by itself. A label with
`[% @atlas_pagename %]` shows the page's name, `[% "pop" %]` a field of its
feature. `render_layout` takes `page`: look at one or two pages, not all.

## Honesty

Queued items are not visible yet — never describe the layout as built before
the user applies. After export, give the user the exact path.
