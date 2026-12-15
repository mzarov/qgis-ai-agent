# qgis_tools/ — the agent's hands

All PyQGIS execution logic. One tool — one class — one file, around 200 lines.

## The tool contract

```python
class DescribeLayerTool(BaseTool):
    name = "describe_layer"            # snake_case, unique in the registry
    description = "..."                # English, goes into the schema for the model
    skill = "inspect"                  # domain: which skill loads this tool
    safety = SAFETY_READ               # read | write | destructive
    egress = EGRESS_FEATURE_VALUES      # informational: what kind of data the result carries
    external_effect = False            # true for changes a snapshot cannot restore
    network_access = False             # true when execute contacts a service
    constraints = ["The layer must exist"]
    examples = ["Which fields does the roads layer have?"]
    params_schema = [
        {"name": "layer_name", "type": "string", "description": "...", "required": True},
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        ...

    def summarize_call(self, params: dict[str, Any]) -> str:
        ...

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        ...
```

Every tool class explicitly declares `safety`, `egress`, `external_effect` and
`network_access`; inherited defaults are not a substitute for reviewing effects.
Override `safety_for`, `has_external_effect` or `has_network_access` when effects
depend on arguments. A tool whose result is only a picture sets
`returns_image = True` (with `egress = EGRESS_IMAGE`): a model known to reject
image input is not offered it. `egress` describes what kind of data a
result carries (metadata, feature values, images, web content). It is
documentation for reviewers, not a gate: every tool of a loaded skill is offered
to the model, because an agent that cannot read data cannot do GIS work — the
user agrees to that by configuring a remote model (docs/privacy.md).

A name models reach for instead of the real argument goes into the tool's
`argument_aliases` (`{"expression": "filter"}`); `layer` and `field` are read as
`layer_name` and `field_name` for every tool that has no argument of that name.
A value in a shape models write — a list for a text argument, `"500 m"` for a
distance, `float` for a field type — is read as meant (`common/validation.py`,
`processing/loose.py`); a value that would run and give a wrong result is refused
in `prepare`.

`prepare` validates and normalizes arguments without modifying project state or
contacting services; bind target layers by ID. `execute` runs on the main thread,
returns JSON-compatible values and reports partial effects accurately on failure.
A step that can take long also implements `start`: it validates as `execute`
does and returns a `common.background.Background` — `InTask(description, work,
complete)` for a download, `processing/background_run.py` for an algorithm.
`work` runs in a QGIS task and touches only its arguments and thread-safe
classes (`common.network.send` with the task's feedback); `complete` makes
the layers and the payload on the main thread. Whatever follows a task's end
goes through `Background._after_task`: QGIS can drop a task added from inside
the handler of the one that just ended. Keep `execute` working: the
executor falls back to it when a step cannot start.
Raise clear English errors with a recovery hint. `summarize_call` handles invalid
input and uses translated text because it can run on an error path.
`confirm_applied` is optional: one cheap read proving the applied step (True),
disproving it (False), or `None` when only the model can judge — how the map
looks (renderers, colours, fonts, placement), new data, values. A step that is
a plain fact reads back: opacity, labels on or off with their field, an
exported file with its feature count. A
batch whose steps all return True skips the model's check, so never return True
on a guess; read the layer through its pinned id (`common.layers.pinned_layer`),
not by name.

Built-in Processing algorithms that modify existing sources belong in
`processing/effects.py::SOURCE_WRITERS`. Add an effect-policy regression test
when adding an entry. Other unchecked effects go to `UNCHECKED_WRITERS`
(destructive, external), free SQL to `SQL_RUNNERS`, data sent out to
`NETWORK_SENDERS` (both confirmed per call). Unknown providers, scripts and models are conservative by
default; output-path checks still apply to ordinary built-in algorithms.

`get_openai_schema()` is built from `params_schema` automatically — never write
the schema by hand. Supported `type`s: `string`, `number`, `integer`, `boolean`,
`array`, `object`; the optional `enum` lists the allowed values.

## Rules

1. **`skill` and `safety` are mandatory.** Without `skill` the tool lands in no
   set. The `safety` default is `write` — a reading tool sets `SAFETY_READ`
   explicitly.
2. **`read` has no right to change anything.** A local read runs without the
   user's confirmation. A read that contacts a service must declare
   `network_access = True`; it queues for exact per-call confirmation but does
   not need a project snapshot. Any mutation of the project is `write`, however
   harmless. A write that downloads also declares `network_access`: it stays an
   ordinary queued write with a snapshot, and its plan line names the service.
3. **`summarize_call` has no right to crash.** The loop calls it on the error
   path too: if it throws on malformed arguments, error handling itself breaks,
   not just one line in the feed. Wrap anything that may fail to parse in `try`
   and fall back to a generic word. `tests/test_tools.py` catches this.
4. **`summarize_call` (and `summarize_result`) are all a person sees here.** So
   only they are wrapped in `tr()` and may carry a literal for translation:
   `tr("Reading layer '{0}'.").format(name)`. The knowledge of what a step
   looks like lives in the tool, not in the registry. Show coordinates the user
   did not give as “auto” — never substitute invented defaults. Put argument
   values in **verbatim**: the registry marks the spans that repeat them
   (`call_summary.py`) and the feed shows them bright, the wording muted.
   A queued call is pinned to layer ids; `summarize_call`, `summarize_result`
   and `detail_call` receive a copy whose ids read as the layers' current
   names (`common.layers.with_layer_names`), so never resolve ids yourself.
   Its counterpart after the call is the optional `summarize_result(params,
   payload)`: a few translated words under the row saying what the call found
   ("12 features matched", a geocoded place). Read the payload only; return ""
   when it has nothing short and true to say.
5. **Errors carry clear English text and a hint, without `tr()`.** The model
   reads them and corrects itself. When an object is missing, attach the list
   of available ones (see `common/layers.py::find_layer_by_name`).
6. **Shared code lives in `common/`, not in a neighbouring domain.** There:
   `layers.py` — layer lookup, CRS, extents; `values.py` — value coercion,
   limits, name hints; `layer_meta.py` — source, validity, opacity;
   `renderers.py` — renderer type and one-line summary; `params.py` — parameter
   specs many tools share (`params.layer_name()`, `params.layer_id()`), so every
   schema words them the same. Domains never import
   each other: the urge to import from a sibling domain means the shared place
   for that code is `common/`.
7. **Results must serialise to JSON.** Return PyQGIS objects as names or
   identifiers (see `processing/utils.py::normalize_output`).
8. **Registration:** class → the domain list in `<domain>/__init__.py` → the
   list import in `registry.py`. Plus `skills/<domain>/SKILL.md` with the same
   tool name in `tools`.
9. **A new tool means a new test.** The contract and the schema are checked
   automatically for every tool, but `execute` logic needs its own coverage: on
   fake PyQGIS objects, as in `tests/test_renderers.py`.

## PyQGIS — do not hallucinate

1. The target is QGIS 4.0. The QGIS 2.x API does not exist (no
   `QgsComposition`).
2. Project state — always through `QgsProject.instance()`.
3. Processing: `QgsApplication.processingRegistry()`, the `processing` module.
4. `try/except` around anything risky, log through
   `QgsMessageLog.logMessage(msg, "AI Agent", Qgis.MessageLevel.Info)`.
5. Imports at the top, absolute. Docstrings and comments follow the root CLAUDE.md.

## Domain boundaries

`inspect/`, `project/`, `style/`, `processing/` depend only on `base.py` and
`common/`. Inside a domain the shared code has its own file: for `style/` it is
`apply.py` (ramps, repaint), for `project/` it is `tree.py` (layer tree and
groups). There must be no dependencies between the domains themselves —
otherwise deleting one would require edits in another, and the promise “a new
domain is only new files” would stop being true.

## When a domain is boundless

When a domain holds hundreds of operations (like Processing algorithms), do not
write a class per operation. Give three tools — search, signature description,
run — and describe how to use them in `SKILL.md`. The model: `processing/`.

## When an object has dozens of properties

A parameter per property does not scale: `QgsPalLayerSettings` has 111 members,
`QgsTextFormat` has 27 setters. Instead — a property bag: one `properties`
parameter of type `object` plus a catalogue in code and a reading tool that
serves it.

The machinery is shared and lives in `common/properties.py` — `StyleProperty`
and `PropertySet` with value coercion, range checks, typo hints and the parsing
of the `properties` parameter. Catalogues belong to the domains: `style/` keeps
`label_catalogue.py` and `symbol_catalogue.py`, `project/` keeps
`catalogues.py`.

The catalogue must be the single source of truth. The describing tool is built
from it too, so it cannot drift from the implementation — unlike a property
list hand-copied into `SKILL.md`. Adding a property = one catalogue entry;
no new tool, no schema edit, no skill edit.

**Coercion must validate the value in `coerce`, not at execution.** A write tool
executes after the loop has ended, and there is nobody left to return an error
to: a colour checked only in `native()` at execution time rides, invalid, all
the way to being applied.

A property inapplicable to the layer's geometry (marker shape on lines) must not
vanish silently: it comes back in `skipped` with a note that this is a report,
not a refusal.
