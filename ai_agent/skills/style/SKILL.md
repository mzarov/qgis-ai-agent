---
name: style
description: Change or inspect how a layer looks — single symbol, colours by category or graduated classes, feature labels, opacity, blending modes, rules with their own symbols, symbols sized by a field, point clusters, raster colour ramps and hillshade, style files. Load this to recolour, classify, label or explain a layer's appearance.
tools: [describe_style, describe_style_options, set_symbol, set_categories, set_graduated, set_rules, set_clusters, set_labels, set_opacity, set_blend_mode, set_raster_style, save_style, apply_style]
---

# Layer appearance

`list_layers` and `describe_layer` in the `inspect` skill return a one-line
`style_summary` per layer, such as "categories on field 'type', classes: 5". That
summary names the renderer and nothing else — **it never contains a colour**.

So split the question by what it asks for:

- *"how are the layers coloured?"*, *"which ones use categories, which a single
  symbol?"* — one `list_layers` call answers it; this skill is not needed.
- **Anything naming colours, class boundaries, labels or opacity — `describe_style`,
  once per layer in question.** There is no shortcut. A layer called "Rivers" does
  not tell you it is blue: answering "usually blue" is inventing the user's data,
  and "single symbol" is not an answer to "what colour".

## What you get

`describe_style` returns the renderer and, depending on its type:

| Renderer | Key fields |
|---|---|
| `singleSymbol` | one `symbol` with colour, size or width |
| `categorizedSymbol` | `class_attribute` plus `classes` with `value`, `label`, `symbol` |
| `graduatedSymbol` | `class_attribute` plus `classes` with `min`, `max`, `label`, `symbol` |
| `RuleRenderer` | `rules` with `filter` expression, `label`, `symbol` and scale limits |
| `pointCluster` | `radius`, and `lone_points`: the styling of a point outside a cluster |

Each `symbol` carries `kind` (point / line / polygon), `color` and, for a
single-layer symbol with an outline, `stroke_color` and `stroke_width`. Colours
are hex strings (`#e31a1c`). `size_from` is the expression a proportional symbol grows with. Class lists are capped at 30 entries.

## Symbols built from several layers

When `layers` is present, the symbol is stacked: layer 0 draws first, later
layers draw on top. **Read the whole stack before describing the appearance** —
the top-level `color` is only the symbol's nominal colour and often is not what
dominates the picture.

The common road casing looks like this:

```
layers: [{index: 0, color: "#000000", width: 1.4},
         {index: 1, color: "#ff6011", width: 0.8}]
```

That is an orange line over a wider black one, so the road reads as orange with
a black border. Describing only layer 0 would call the road black; describing
only the top-level colour would miss the border entirely.

`labeling` reports whether labels are on, which field or expression drives them,
font family, size and colour.

## Answering appearance questions

Name the mechanism, not just the colour. "The cities are red" is less useful than
"the layer is categorised on field `type`, and the `city` category is painted #e31a1c".

When the classification field matters, cross-check it with `get_field_values`
from the `inspect` skill: a renderer can reference a field whose values have
since changed, leaving classes that match nothing.

## Changing how a layer looks

Pick the one tool that matches the question rather than stacking calls on the same layer:

| Ask | Tool |
|---|---|
| how the layer itself is drawn | `set_symbol` |
| a colour per value of a text field | `set_categories` |
| classes over a numeric field | `set_graduated` |
| own conditions or number ranges, each with its own colour, size, shape | `set_rules` |
| symbols that grow with a number, "proportional to" | `set_symbol` with `size_field` |
| nearby points joined into circles with a count | `set_clusters` |
| turn labels on or off | `set_labels` |
| make a layer see-through | `set_opacity` |
| multiply, screen, overlay with the layers below | `set_blend_mode` |
| the same style as another layer or a `.qml` file | `apply_style` |
| keep a style in a file | `save_style` |
| labels only closer than 1:25000 | `set_labels` with `min_scale: 25000` |
| the layer only closer than that | `configure_layer` (`project` skill) with `min_scale` |

Check a scale limit by reading it back, not by zooming the map.

`set_labels`, `set_opacity` and `set_blend_mode` are additive — they leave the
renderer alone, and `set_clusters` keeps it for the points outside clusters.
The others overwrite it: `set_categories` after `set_symbol` on the same layer
makes the first call pointless. Queue only the call you actually mean.

### Choosing between categories and graduations

Text field — `set_categories`. Numeric field with a continuous spread —
`set_graduated`. The field's type is in `describe_layer`; do not read its values
just to choose a tool. `set_categories` refuses a field
with more than 60 distinct values and says so — only then is another approach
needed. Read the values when the request depends on them: a colour named for a
particular value, or only some values to show.

### Rules

"Over 1000 large and red, 500 to 1000 medium and yellow, the rest small and grey" is
three rules: `"places" > 1000`, `"places" BETWEEN 500 AND 1000`, `ELSE`. `ELSE` also
takes the features without a value. The result counts the features of each rule and
those `not_drawn`: name the numbers from there.

### Colours and ramps

Colours are `#rrggbb` or English colour names. A ramp name must exist in the user's
QGIS style library, and that library varies per install — do not trust a name you
merely remember. Omitting `ramp` is safe: the tool picks a sensible default. Common built-ins are `Spectral`, `Viridis`, `Blues`, `Set2`.

Pick a ramp that suits the data: sequential (`Blues`, `Viridis`) for magnitudes,
diverging (`Spectral`, `RdYlGn`) when there is a meaningful middle, qualitative
(`Set2`, `Paired`) for categories that have no order.

### Two tools take a property bag

`set_symbol` and `set_labels` both take `layer_name` plus a single `properties`
object. Everything about the thing lives there — for a symbol: colour, opacity,
size, stroke colour and width, dash pattern, marker shape, fill hatching; for a
label: field, font, weight, size, colour, the halo around the glyphs, offsets,
rotation, placement, shadow, background.

**`describe_style_options` is the source of truth** for what those keys are called,
what values they take and in what units. Pass `kind: "symbol"` or `kind: "labels"`.
Call it when you are not certain of a key — fonts, halos, placement. Labels by a
field need no lookup: `set_labels` with `{"field": "name"}` is the whole call.

Three keys are worth naming here because users describe them in words that do not
match the key:

- the halo that makes labels readable over a busy map — "label outline", "halo",
  "so they stay readable" — is `buffer_color` and `buffer_size`, **not** `color`,
  which paints the glyphs themselves
- "move the labels" is `offset_x` / `offset_y` in millimetres, while "further from
  the marker" is `distance`; on `offset_y` a **negative** number moves labels up
- "dashed roads" is `stroke_style: "dash"` on `set_symbol`, and "no fill, outline
  only" is `fill_style: "none"`

Set everything in one call. "Label them with the name, bold, 12, white halo" is
one call with four keys, not four calls. `set_symbol` rebuilds the whole symbol
each time, so a second call for one layer wins outright. `set_labels` patches
labels that are already on: only the given keys change, and `field` is needed
only to switch labels on. Labels that are off (or rule-based) are built afresh.

Not every symbol property fits every geometry: `shape` is meaningless for lines,
`fill_style` for points. Such keys come back in `skipped` with a note. That is a
report, not a failure — the rest was applied, so do not retry the call.

### Rasters

The tools above are for vector layers. A raster gets `set_raster_style`:

| Ask | mode |
|---|---|
| colour the values with a ramp, "paint the DEM" | `pseudocolor` |
| plain grayscale stretch | `gray` |
| shaded relief, "make it look 3D", "hillshade" | `hillshade` |

`pseudocolor` reads the real min and max off the band, so the ramp always
covers the actual data — do not invent boundaries. `classes` and
`interpolation` (`linear`, `discrete`, `exact`) shape the transition; discrete
suits classified data, linear suits continuous elevation. `Spectral` and `RdYlGn`
start from red at the low values: pass `invert` when high should be red. The result
and `describe_style` name `color_at_min` and `color_at_max`: describe the map by them.

`hillshade` expects an elevation band; `azimuth` and `altitude` are the light
direction in degrees, and the defaults (315/45) are the cartographic
convention — change them only when asked.

`no_data_values` hides values as transparent on any mode. The classic case is
a `-9999` filler making the whole ramp useless: hiding it fixes the colours
without touching the data.

### Three different opacities

QGIS has three, and they are not interchangeable:

| What the user means | Where it lives |
|---|---|
| the whole layer see-through, rasters included | `set_opacity` |
| a see-through fill but a solid outline | a `color` with alpha in `set_symbol`, `#rrggbbaa`; its `opacity` fades the outline too |
| see-through label text | `opacity` in `set_labels` |

"Make the layer see-through" is `set_opacity`. Reach for the other two only when
the user singles out the fill or the text.

### Reading before writing

For "why does it look like this" or "change this but leave the rest", call
`describe_style` first. Without it you do not know what you are replacing, and
these tools replace rather than patch.

## Things that look like failures

- Labels missing on a dense layer are usually collision culling: QGIS drops
  labels that would overlap. A smaller size, a buffer or zooming in fixes it;
  queueing `set_labels` again does not.
- `describe_style` names a heatmap or displacement renderer, but no tool here writes
  one. A heat map is made as a raster by the `processing` skill.
- A raster with several bands (satellite imagery) is best left as it is:
  `set_raster_style` paints one band.
