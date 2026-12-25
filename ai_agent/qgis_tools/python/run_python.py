import re
import unicodedata
from typing import Any

from qgis.core import QgsProject

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_FEATURE_VALUES, SAFETY_DESTRUCTIVE, BaseTool
from ai_agent.qgis_tools.python.sandbox import MAX_LINES, run_snippet

MAX_CODE_CHARS = 6000
MAX_INTENT_CHARS = 240
SUMMARY_CHARS = 90
# The user approves the code as shown: these categories reorder, hide or break the lines they read.
HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
LAYOUT_CONTROLS = frozenset("\t\n\r")
DISK_WALK = re.compile(r"os\.walk|\brglob\b|recursive\s*=\s*True|\*\*/")
HOME_OR_DISK = re.compile(
    r"\.home\(\)(?!\s*/)|QDir\.homePath|USERPROFILE|[\"']HOME[\"']"
    r"|[\"'](?:~|/(?:Users|home)(?:/[^/\"'*]+)?|[A-Za-z]:)[\\/]*(?:[\"']|\*\*)"
    r"|(?:walk|glob|Path)\(\s*[\"']/(?:[\"']|\*\*)"
)
DISK_WALK_REFUSED = (
    "This snippet searches the user's home folder or whole disk: it exposes their files and freezes QGIS. "
    "Look only in the project's folder or one the user named, or ask the user where the file is."
)
SCALE_LIMITS = re.compile(r"\.set(?:MinimumScale|MaximumScale|ScaleBasedVisibility)\b")
# QGIS calls the zoomed-out limit the minimum: snippets swap the two and show the layer at the opposite scales.
SCALE_LIMITS_REFUSED = (
    "Scale limits have a tool, and code easily swaps them. Load the project skill and call configure_layer with "
    "properties min_scale, the zoomed-out limit: 50000 shows the layer only closer than 1:50000. "
    "The rules and labels of a layer take min_scale in set_rules and set_labels (style skill)."
)
LAYERS_REMOVED = (
    "The snippet removed these layers from the project. If the user did not ask for that, undo it with "
    "undo_last_apply before anything else and tell the user."
)


class RunPythonTool(BaseTool):
    name = "run_python"
    description = (
        "Run a PyQGIS snippet inside the running QGIS. The last resort for what "
        "no other tool covers — the whole QGIS API is reachable from here. "
        "Imports, files and the network are reachable too: this is not a security "
        "sandbox. The user sees the exact code in the confirmation and approves "
        "it before it runs, so keep it short and readable. Use print() to report "
        "results back."
    )
    skill = "python"
    safety = SAFETY_DESTRUCTIVE
    detail_is_code = True
    external_effect = False
    network_access = False
    egress = EGRESS_FEATURE_VALUES
    constraints = [
        "Try the dedicated tools first — this one asks the user to read code",
        "print() what you want to see; the return value is not captured",
        (
            f"A best-effort current-thread trace interrupts after {MAX_LINES} "
            "Python lines; it is a runaway-work guard, not isolation"
        ),
    ]
    examples = [
        "Set a custom blend mode on the roads layer",
        "Read a property that no describe tool returns",
    ]
    params_schema = [
        {
            "name": "code",
            "type": "string",
            "description": (
                "Python source. Ready names: project (QgsProject.instance()), "
                "iface, processing, and the Qgs* / Qt classes."
            ),
            "required": True,
        },
        {
            "name": "intent",
            "type": "string",
            "description": (
                f"One plain-text line for the user: what this snippet does and why, up to {MAX_INTENT_CHARS} characters"
            ),
            "required": True,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        code = _checked_code(params.get("code"))
        intent = _checked_intent(params.get("intent"))
        prepared = dict(params)
        prepared["code"] = code
        prepared["intent"] = intent
        return prepared

    def summarize_call(self, params: dict[str, Any]) -> str:
        intent = _safe_intent_summary(params.get("intent"))
        if not intent:
            intent = _safe_intent_summary(params.get("code"))[:SUMMARY_CHARS]
        return tr("Running Python: {0}").format(intent)

    def detail_call(self, params: dict[str, Any]) -> str:
        return str(params.get("code") or "").strip()

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        code = _checked_code(params.get("code"))
        intent = _checked_intent(params.get("intent"))
        before = _layer_names()
        result = run_snippet(code)
        left = _layer_names()
        removed = [name for layer_id, name in before.items() if layer_id not in left]
        if removed:
            result["removed_layers"] = removed
            result["removed_layers_note"] = LAYERS_REMOVED
        result["intent"] = intent
        return result


def _layer_names() -> dict[str, str]:
    # QGIS drops a layer whose tree node is gone only at the next event: both have to hold it.
    project = QgsProject.instance()
    kept = set(project.layerTreeRoot().findLayerIds())
    return {str(key): str(layer.name()) for key, layer in project.mapLayers().items() if key in kept}


def _checked_intent(raw: Any) -> str:
    intent = str(raw or "").strip()
    if not intent:
        raise ValueError("intent is required: the user has to read what this snippet is for.")
    if len(intent) > MAX_INTENT_CHARS:
        raise ValueError(f"intent must not exceed {MAX_INTENT_CHARS} characters.")
    if any(unicodedata.category(character).startswith("C") for character in intent):
        raise ValueError("intent must be one plain-text line without control or formatting characters.")
    return intent


def _safe_intent_summary(raw: Any) -> str:
    intent = str(raw or "").strip()
    visible = "".join(" " if unicodedata.category(character).startswith("C") else character for character in intent)
    compact = " ".join(visible.split())
    if len(compact) > MAX_INTENT_CHARS:
        return compact[: MAX_INTENT_CHARS - 1].rstrip() + "…"
    return compact


def _checked_code(raw: Any) -> str:
    code = str(raw or "").strip()
    if not code:
        raise ValueError("code is empty — there is nothing to run.")
    if len(code) > MAX_CODE_CHARS:
        raise ValueError(
            f"The snippet is {len(code)} characters, over the limit of {MAX_CODE_CHARS}. "
            "Split it into steps the user can actually read."
        )
    if DISK_WALK.search(code) and HOME_OR_DISK.search(code):
        raise ValueError(DISK_WALK_REFUSED)
    if SCALE_LIMITS.search(code):
        raise ValueError(SCALE_LIMITS_REFUSED)
    hidden = next((char for char in code if _is_hidden(char)), None)
    if hidden is not None:
        raise ValueError(
            f"The snippet holds the invisible character U+{ord(hidden):04X}, so the code the user confirms "
            "could read differently from the code that runs. Write it as an escape inside a string, e.g. '\\u202e'."
        )
    try:
        compile(code, "<agent snippet>", "exec")
    except SyntaxError as broken:
        raise ValueError(f"The snippet does not parse: {broken.msg} (line {broken.lineno}).") from None
    return code


def _is_hidden(char: str) -> bool:
    return unicodedata.category(char) in HIDDEN_CATEGORIES and char not in LAYOUT_CONTROLS
