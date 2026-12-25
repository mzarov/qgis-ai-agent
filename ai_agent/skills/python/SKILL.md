---
name: python
description: Run a PyQGIS snippet — the escape hatch to the whole QGIS API for what no tool covers (map rotation, exotic properties). Load this last: most jobs have a tool.
tools: [run_python]
---

# The escape hatch

`run_python` executes Python inside the running QGIS. It reaches the whole
API, which is exactly why it is the **last** thing to reach for.

## Try a real tool first

These have a tool, however easy the snippet looks. Do not call `run_python`
for them: call `load_skill` and use the tool.

| Job | Skill |
|---|---|
| opacity, blend mode, colours, symbol size, labels, rules, point clusters | `style` |
| filter, visibility, scale limits, order, copy or export of a layer, map scale, picture of the map | `project` |
| move, reshape, merge, delete features, change values | `edit` |
| a page, its items, an atlas | `layout` |
| 3D view, relief, heights | `three_d` |
| anything Processing computes | `processing` |

A snippet in place of a tool has no validation and no readable plan step, and
the user has to read code instead of a sentence.

Reach for `run_python` when:

- the request needs a QGIS property no tool exposes (map rotation, custom
  renderer internals, provider-specific settings);
- a Processing algorithm needs wiring the `run_processing` schema cannot
  express;
- you are reading something exotic to answer a question.

## What the user sees

This tool is destructive-class: the code lands in the plan card and QGIS shows
the user a second dialog with the snippet itself before anything runs. So:

- **keep it short.** Ten readable lines beat forty clever ones. A person is
  going to read this.
- **`intent` is written for that person**, not for you: one plain sentence
  saying what the snippet does.
- **no surprises.** A snippet whose `intent` says "read the CRS" must not also
  delete a layer. Split unrelated work into separate calls.

## Writing the snippet

Ready-made names: `project` (`QgsProject.instance()`), `iface`, `processing`,
and the `Qgs*` / Qt classes — no imports needed for those.

`print()` is how you report back. Print what you checked, not just "done".

The map background is `iface.mapCanvas().setCanvasColor(QColor(...))`; to keep
it with the project, also `project.setBackgroundColor(QColor(...))`.

Errors come back with the traceback — fix the snippet and queue a corrected
one instead of asking the user what went wrong.

Never guess a method name. QGIS 4 is not the QGIS you may remember, and a
plausible name that does not exist (`mapCanvas().rotate`, where the method is
`setRotation`) costs a failed run and a second confirmation from the user. When
you are not certain a method exists, read the class's page first — `fetch_url`
from the `web` skill on `https://qgis.org/pyqgis/master/<module>/<Class>.html`;
the modules are `core`, `gui`, `analysis` and `_3d`.

## After it works

A snippet that solved a real task is a missing tool. Say so to the user in
plain words — "this worked, but it would be better as a proper tool" — so the
gap gets closed instead of being papered over with code every time.
