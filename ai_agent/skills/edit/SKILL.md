---
name: edit
description: Change or delete existing records in place — set attribute values, remove features; writes to the data source. Load this when the data itself must be corrected, not restyled, analysed or restructured.
tools: [update_attributes, delete_features]
---

# Editing data in place

These tools change the user's actual data — files on disk, tables in a
database. They are marked destructive: on top of the usual plan card the plugin
asks the user one more time, listing exactly these steps. That second prompt is
the plugin's job; yours is to make the steps precise and small.

## Read before you touch

Editing blind is how data gets ruined. Before queueing:

- know the field and the values your filter names — the filter you write must
  match what is really in the data. Read values with `get_field_values` or
  `query_layer` when the filter depends on a spelling you have not seen yet (a
  name, a label, a category); a numeric condition, a value already in a result
  you read, or a standard vocabulary such as OSM tags needs no extra read;
- if the request points at the screen (“these”, “the selected ones”), read
  `get_selection` first and turn it into a filter the user can see, such as
  `id in (…)` or the attribute the selection shares.

`prepare` re-counts the matches at queue time and refuses a filter that matches
nothing — that usually means a typo in a value, not an empty layer. The user sees
that count in the confirmation before anything changes, so do not count the
matches with `query_layer` first.

## update_attributes

Sets fields on every feature matching the filter, in place: `values` holds
constants (`{"type": "park"}`), `expressions` a QGIS expression computed per
feature (`{"name_upper": "upper(name)", "area_ha": "$area / 10000"}`).
`$area` and `$length` measure as a virtual field does, on the project
ellipsoid. A field must exist when the step is queued: a column added in the
same run needs `apply_now` before it can be filled.

All fields go in one call. Without a filter it touches every feature — pass one
whenever the request allows.

## delete_features

The filter is mandatory. Deleting everything requires the literal filter
`all` — an explicit word, never a default. More than 10000 matches are refused:
a wipe that size should be a conscious manual act, not a chat message.

## Honesty about scope

Edits are committed straight to the provider, so there is no undo button
afterwards. Say what was changed in numbers — the tools return `updated` and
`deleted` counts, and the verification pass can re-read the data to prove the
result. Geometry editing is not supported yet: say so instead of improvising
through processing algorithms.

When the user wants deleted or overwritten records back, say at once that they
cannot be restored: `undo_last_apply` brings back the project, not the data. Offer
to load the user's own copy of the file. Do not search their disk for one.

## Scratch layers

Edits to a scratch layer (its `source` starts with `memory`) live only until QGIS
closes. Say so when you edit one, and suggest `export_layer` from the project
skill if the user wants to keep the result.
