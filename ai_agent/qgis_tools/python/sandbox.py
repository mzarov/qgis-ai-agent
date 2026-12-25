import builtins
import enum
import importlib
import io
import sys
import traceback
from collections.abc import Iterable
from contextlib import redirect_stdout, suppress
from typing import Any

from ai_agent.qgis_tools.common.three_d import load_3d
from ai_agent.qgis_tools.python.hints import SNIPPET_FILE, hint

MAX_LINES = 200000
QT_PACKAGE = "qgis.PyQt"
QT_MODULES = ("QtCore", "QtGui", "QtWidgets")
OLD_QT_PACKAGE = "PyQt5"
# qgis.core names a QGIS 3 snippet uses without importing them, beside the Qgs* classes.
CORE_NAMES = ("NULL", "edit")
MAX_OUTPUT_CHARS = 4000
TRUNCATION_NOTE = "… (output truncated)"
BUDGET_MESSAGE = (
    "The snippet exceeded the best-effort budget of {limit} traced Python lines in the current "
    "thread and was interrupted. This limits runaway Python work; it is not a security sandbox."
)


class BudgetExceeded(BaseException):  # Not an Exception: a snippet's own `except Exception` must not swallow it.
    pass


class LineBudget:
    def __init__(self, limit: int = MAX_LINES):
        self.limit = limit
        self.used = 0
        self._previous: Any = None

    def __enter__(self) -> "LineBudget":
        self._previous = sys.gettrace()
        sys.settrace(self._trace)
        return self

    def __exit__(self, *exc_info: Any) -> None:
        sys.settrace(self._previous)

    def _trace(self, frame: Any, event: str, arg: Any) -> Any:
        if event == "line":
            self.used += 1
            if self.used > self.limit:
                raise BudgetExceeded(BUDGET_MESSAGE.format(limit=self.limit))
        return self._trace


class OldQtNames:
    # Qt 6 scoped its enums (Qt.red is Qt.GlobalColor.red): the short names exist only while a snippet runs.
    _found: dict[tuple[type, str], Any] | None = None

    def __init__(self, modules: Iterable[Any] | None = None):
        self._modules = modules
        self._added: list[tuple[type, str]] = []

    def __enter__(self) -> "OldQtNames":
        for (owner, name), member in self._names().items():
            with suppress(Exception):
                setattr(owner, name, member)
                self._added.append((owner, name))
        return self

    def __exit__(self, *exc_info: Any) -> None:
        for owner, name in self._added:
            with suppress(Exception):
                delattr(owner, name)
        self._added = []

    def _names(self) -> dict[tuple[type, str], Any]:
        if self._modules is not None:
            return unscoped_names(self._modules)
        if OldQtNames._found is None:
            OldQtNames._found = unscoped_names(_qt_modules())
        return OldQtNames._found


def unscoped_names(modules: Iterable[Any]) -> dict[tuple[type, str], Any]:
    found: dict[tuple[type, str], Any] = {}
    for module in modules:
        for owner in list(vars(module).values()):
            if not isinstance(owner, type):
                continue
            for scoped in _attributes(owner):
                if isinstance(scoped, type) and issubclass(scoped, enum.Enum):
                    for name, member in scoped.__members__.items():
                        if not hasattr(owner, name):
                            found.setdefault((owner, name), member)
    return found


def _attributes(owner: type) -> list[Any]:
    # dir(), not vars(): PyQt fills a class's attributes in on first access.
    values = []
    for name in dir(owner):
        with suppress(Exception):
            values.append(getattr(owner, name))
    return values


def _qt_modules() -> list[Any]:
    modules = []
    for name in QT_MODULES:
        with suppress(Exception):
            modules.append(importlib.import_module(f"{QT_PACKAGE}.{name}"))
    return modules


def import_for_snippet(name: str, globals: Any = None, locals: Any = None, fromlist: Any = (), level: int = 0) -> Any:
    # QGIS on Qt 6 refuses PyQt5 and names qgis.PyQt as the import to use: a snippet's PyQt5 import gets that.
    if level or (name != OLD_QT_PACKAGE and not name.startswith(OLD_QT_PACKAGE + ".")):
        return builtins.__import__(name, globals, locals, fromlist, level)
    module = importlib.import_module(QT_PACKAGE + name[len(OLD_QT_PACKAGE) :])
    for item in fromlist or ():
        with suppress(ImportError):
            importlib.import_module(f"{module.__name__}.{item}")
    return module if fromlist else importlib.import_module(QT_PACKAGE)


def build_globals() -> dict[str, Any]:
    import qgis.core as core
    import qgis.PyQt.QtCore as qtcore
    import qgis.PyQt.QtGui as qtgui

    prepared: dict[str, Any] = {"__builtins__": {**vars(builtins), "__import__": import_for_snippet}}
    for module in (core, qtcore, qtgui):
        for name in dir(module):
            if name.startswith("Qgs") or name.startswith("Q"):
                prepared[name] = getattr(module, name)
    for name in CORE_NAMES:
        with suppress(AttributeError):
            prepared[name] = getattr(core, name)
    prepared["qgis"] = sys.modules.get("qgis")
    prepared["QgsProject"] = core.QgsProject
    prepared["project"] = core.QgsProject.instance()
    prepared["iface"] = _iface()
    with suppress(Exception):
        import processing

        prepared["processing"] = processing
    return prepared


def run_snippet(code: str, limit: int = MAX_LINES) -> dict[str, Any]:
    prepared = build_globals()
    if "3D" in code:
        load_3d()
    stream = io.StringIO()
    budget = LineBudget(limit)
    try:
        with OldQtNames(), redirect_stdout(stream), budget:
            exec(compile(code, SNIPPET_FILE, "exec"), prepared)  # nosec B102
    except BudgetExceeded as stopped:
        return _result(stream, budget, error=str(stopped), traceback_text="")
    except BaseException as failure:
        if isinstance(failure, SystemExit) and not failure.code:
            return _result(stream, budget)
        error = str(failure).strip() or type(failure).__name__
        helped = hint(failure, code, prepared)
        error = f"{error}. {helped}" if helped else error
        return _result(stream, budget, error=error, traceback_text=_short_traceback())
    return _result(stream, budget)


def _result(stream: io.StringIO, budget: LineBudget, error: str = "", traceback_text: str = "") -> dict[str, Any]:
    output = stream.getvalue()
    result: dict[str, Any] = {"output": _clipped(output), "lines_executed": budget.used}
    if not output.strip():
        result["output_note"] = "The snippet printed nothing — use print() to report what you found."
    if error:
        result["error"] = error
        if traceback_text:
            result["traceback"] = traceback_text
    return result


def _clipped(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + TRUNCATION_NOTE


def _short_traceback() -> str:
    return _clipped("".join(traceback.format_exception(*sys.exc_info())[1:]))


def _iface() -> Any:
    try:
        from qgis.utils import iface

        return iface
    except Exception:
        return None
