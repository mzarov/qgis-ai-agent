import ast
import difflib
import importlib
import re
from collections.abc import Iterable
from contextlib import suppress
from typing import Any

# Where a snippet's names live; the 3D module is missing from some builds.
MODULES = (
    "qgis.core",
    "qgis.gui",
    "qgis.analysis",
    "qgis._3d",
    "qgis.PyQt.QtCore",
    "qgis.PyQt.QtGui",
    "qgis.PyQt.QtWidgets",
)
SNIPPET_FILE = "<agent snippet>"
MAX_NAMES = 4
MAX_SIGNATURES = 4
MAX_HINT_CHARS = 500
SIMILARITY = 0.6
# PyQt opens a refused call's message with "QgsMapLayer.setBlendMode():" or, for a constructor, "QgsPointXY():".
REFUSED_CALL = re.compile(r"^(\w+)(?:\.(\w+))?\(\)?")
SIGNATURE = "Signature: {0}."
SIMILAR = "Similar names: {0}."
ELSEWHERE = "It is in {0}."
WAS_NONE = "The object is None: the call it came from returned nothing."
LAYER_BY_ID = " project.mapLayer() takes a layer id; by name use project.mapLayersByName(name)[0]."


def hint(failure: BaseException, code: str, names: dict[str, Any]) -> str:
    # Help beside the error, never instead of it: whatever goes wrong here, the snippet's own error is reported.
    with suppress(Exception):
        return _hint(failure, code, names)[:MAX_HINT_CHARS]
    return ""


def _hint(failure: BaseException, code: str, names: dict[str, Any]) -> str:
    if isinstance(failure, NameError):
        return _joined(_expected_argument(failure, code), _missing_name(str(failure.name or ""), names))
    if isinstance(failure, ImportError):
        wanted = str(getattr(failure, "name_from", "") or "")
        return _missing_name(wanted, dir(importlib.import_module(str(failure.name)))) if wanted else ""
    if isinstance(failure, AttributeError) and failure.name:
        if failure.obj is None:
            return WAS_NONE + (LAYER_BY_ID if "mapLayer(" in code else "")
        return _joined(_expected_argument(failure, code), _similar(failure.name, dir(failure.obj)))
    if isinstance(failure, TypeError):
        return _signature(str(failure), names)
    return ""


def _joined(*parts: str) -> str:
    return " ".join(part for part in parts if part)


def _expected_argument(failure: NameError | AttributeError, code: str) -> str:
    # An invented name inside a call's arguments: the called method's signature says what belongs there.
    line, scope = _failing_line(failure)
    around = [
        node
        for node in ast.walk(ast.parse(code))
        if isinstance(node, ast.Call)
        and node.lineno <= line <= (node.end_lineno or node.lineno)
        and _mentions([*node.args, *(keyword.value for keyword in node.keywords)], str(failure.name))
    ]
    called = around[-1].func if around else None
    if isinstance(called, ast.Name):
        return _signature_of(scope.get(called.id), called.id)
    if isinstance(called, ast.Attribute) and isinstance(called.value, ast.Name):
        return _signature_of(getattr(scope.get(called.value.id), called.attr, None), called.attr)
    return ""


def _failing_line(failure: BaseException) -> tuple[int, dict[str, Any]]:
    line, scope, step = 0, dict[str, Any](), failure.__traceback__
    while step is not None:
        if step.tb_frame.f_code.co_filename == SNIPPET_FILE:
            line, scope = step.tb_lineno, {**step.tb_frame.f_globals, **step.tb_frame.f_locals}
        step = step.tb_next
    return line, scope


def _mentions(arguments: Iterable[ast.expr], name: str) -> bool:
    nodes = (node for argument in arguments for node in ast.walk(argument))
    return any(name == getattr(node, "id", None) or name == getattr(node, "attr", None) for node in nodes)


def _missing_name(wanted: str, known: Iterable[str]) -> str:
    home = next((module.__name__ for module in _modules() if wanted in dir(module)), "")
    return ELSEWHERE.format(home) if home else _similar(wanted, known)


def _similar(wanted: str, known: Iterable[str]) -> str:
    public = {name.lower(): name for name in known if not name.startswith("_")}
    close = difflib.get_close_matches(wanted.lower(), public, MAX_NAMES, SIMILARITY)
    return SIMILAR.format(", ".join(public[name] for name in close)) if close else ""


def _signature(message: str, names: dict[str, Any]) -> str:
    refused = REFUSED_CALL.match(message)
    if refused is None:
        return ""
    owner_name, method = refused.groups()
    owner = names.get(owner_name) or next(
        (vars(module)[owner_name] for module in _modules() if owner_name in vars(module)), None
    )
    return _signature_of(getattr(owner, method, None) if method else owner, method or owner_name)


def _signature_of(called: Any, name: str) -> str:
    opening = f"{name}("
    lines = [line.strip() for line in str(getattr(called, "__doc__", "") or "").splitlines()]
    shown = [line for line in lines if line.startswith(opening)][:MAX_SIGNATURES]
    return SIGNATURE.format("; ".join(shown)) if shown else ""


def _modules() -> list[Any]:
    found = []
    for name in MODULES:
        with suppress(Exception):
            found.append(importlib.import_module(name))
    return found
