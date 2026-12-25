import enum
import json
import pathlib
import sys
import types
import unittest
from unittest import mock

from ai_agent.core.agent.executor import ToolExecutor
from ai_agent.core.llm.turns import ToolCall
from ai_agent.core.orchestrator.planning import CodeDetails
from ai_agent.qgis_tools.base import SAFETY_DESTRUCTIVE
from ai_agent.qgis_tools.python import hints, run_python, sandbox
from ai_agent.qgis_tools.python.run_python import (
    MAX_CODE_CHARS,
    MAX_INTENT_CHARS,
    RunPythonTool,
    _checked_code,
    _checked_intent,
)
from ai_agent.qgis_tools.python.sandbox import BudgetExceeded, LineBudget, OldQtNames, import_for_snippet, run_snippet
from ai_agent.ui.confirmations import destructive_confirmation_text

DOCK_SOURCE = (pathlib.Path(__file__).resolve().parent.parent / "ai_agent" / "ui" / "confirmations.py").read_text(
    encoding="utf-8"
)


class CheckedCodeTest(unittest.TestCase):
    def test_empty_code_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            _checked_code("   ")
        self.assertIn("nothing to run", str(caught.exception))

    def test_syntax_error_is_caught_before_running(self):
        with self.assertRaises(ValueError) as caught:
            _checked_code("def broken(:")
        self.assertIn("does not parse", str(caught.exception))

    def test_oversized_snippet_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            _checked_code("x = 1\n" * MAX_CODE_CHARS)
        self.assertIn("read", str(caught.exception))

    def test_valid_code_passes_through(self):
        self.assertEqual(_checked_code(" print(1) "), "print(1)")

    def test_characters_that_reorder_or_hide_code_are_refused(self):
        for code in (
            'access = "user\u202e \u2066# admin\u2069 \u2066"\nprint(access)',
            "print('a')\u2067",
            "x = 'zero\u200bwidth'",
            "\ufeffprint(1)",
            "s = 'one\u2028two'",
            "s = 'bell\x07'",
        ):
            with self.subTest(code=repr(code)), self.assertRaisesRegex(ValueError, r"U\+[0-9A-F]{4}"):
                _checked_code(code)
        code = "# Привет, мир\nfor index in range(2):\n\tprint('tab\\u202e escape stays text')\r\n"
        self.assertEqual(_checked_code(code), code.strip())


class CheckedIntentTest(unittest.TestCase):
    def test_rich_text_markers_remain_literal_plain_text(self):
        intent = "<style>* { color: transparent; }</style> inspect the project"
        self.assertEqual(_checked_intent(intent), intent)

    def test_control_and_formatting_characters_are_refused(self):
        for intent in ("first\nsecond", "first\tsecond", "safe\u202eevil"):
            with self.subTest(intent=repr(intent)), self.assertRaisesRegex(ValueError, "plain-text line"):
                _checked_intent(intent)

    def test_oversized_intent_is_refused(self):
        with self.assertRaisesRegex(ValueError, str(MAX_INTENT_CHARS)):
            _checked_intent("x" * (MAX_INTENT_CHARS + 1))


class BudgetTest(unittest.TestCase):
    def test_a_loop_is_stopped_by_the_budget(self):
        result = run_snippet("while True:\n    pass\n", limit=500)
        self.assertIn("best-effort budget", result["error"])
        self.assertIn("not a security sandbox", result["error"])
        self.assertGreaterEqual(result["lines_executed"], 500)

    def test_a_snippet_that_catches_exceptions_is_still_stopped(self):
        code = "n = 0\nwhile True:\n    try:\n        n += 1\n    except Exception:\n        pass\n"
        result = run_snippet(code, limit=300)
        self.assertIn("best-effort budget", result["error"])
        self.assertLessEqual(result["lines_executed"], 301)

    def test_the_budget_restores_the_previous_tracer(self):
        import sys

        marker = sys.gettrace()
        with LineBudget(10):
            pass
        self.assertIs(sys.gettrace(), marker)

    def test_budget_raises_only_past_the_limit(self):
        budget = LineBudget(2)
        budget.used = 1
        with self.assertRaises(BudgetExceeded):
            for _ in range(5):
                budget._trace(None, "line", None)


class RefusedSnippetTest(unittest.TestCase):
    def _prepare(self, code):
        return RunPythonTool().prepare({"code": code, "intent": "Do the task"})

    def test_a_search_through_the_home_folder_or_the_disk_is_refused(self):
        for code in (
            "import os, glob\nfor r in [os.path.expanduser('~')]:\n    glob.glob(r + '/**/*school*', recursive=True)",
            "import os\nos.walk('/')",
            "from pathlib import Path\nPath.home().rglob('*.gpkg')",
            "import glob\nglob.glob('/Users/me/**/x.shp', recursive=True)",
            "import os\nos.walk(os.environ['HOME'])",
        ):
            with self.subTest(code), self.assertRaisesRegex(ValueError, "project's folder"):
                self._prepare(code)

    def test_setting_scale_limits_is_sent_to_the_tool_and_reading_them_is_not(self):
        for code in (
            "layer.setScaleBasedVisibility(True)",
            "for layer in layers:\n    layer.setMaximumScale(50000)",
            "limit = layer.setMinimumScale\nlimit(0)",
        ):
            with self.subTest(code), self.assertRaisesRegex(ValueError, "configure_layer .* closer_than"):
                self._prepare(code)
        read = "print(layer.minimumScale(), layer.hasScaleBasedVisibility())"
        self.assertEqual(self._prepare(read)["code"], read)

    def test_a_named_folder_may_be_searched(self):
        for code in (
            "import os\nos.walk(project.homePath())",
            "import glob\n[p.split('/')[-1] for p in glob.glob('/Users/me/gis/**/x.shp', recursive=True)]",
            "from pathlib import Path\n(Path.home() / 'gis').rglob('*.shp')",
        ):
            with self.subTest(code):
                self.assertEqual(self._prepare(code)["code"], code)


class RunSnippetTest(unittest.TestCase):
    def test_printed_output_comes_back(self):
        result = run_snippet("print('hello from qgis')")
        self.assertIn("hello from qgis", result["output"])
        self.assertNotIn("error", result)

    def test_silence_is_flagged_as_a_note(self):
        result = run_snippet("x = 2 + 2")
        self.assertIn("print()", result["output_note"])

    def test_runtime_error_returns_message_and_traceback(self):
        result = run_snippet("raise ValueError('boom')")
        self.assertIn("boom", result["error"])
        self.assertIn("ValueError", result["traceback"])

    def test_exception_with_an_empty_message_is_still_a_failure(self):
        result = run_snippet("raise RuntimeError()")
        self.assertEqual(result["error"], "RuntimeError")

    def test_long_output_is_truncated(self):
        result = run_snippet("print('x' * 20000)")
        self.assertLess(len(result["output"]), 20000)
        self.assertIn("truncated", result["output"])

    def test_prepared_names_are_available(self):
        result = run_snippet("print(project is not None)")
        self.assertIn("True", result["output"])

    def test_a_clean_exit_is_not_a_failure(self):
        self.assertNotIn("error", run_snippet("import sys\nprint('done')\nsys.exit(0)"))
        self.assertIn("error", run_snippet("import sys\nsys.exit(2)"))

    def test_a_failure_still_reports_what_was_printed(self):
        result = run_snippet("print('before')\nraise RuntimeError('after')")
        self.assertIn("before", result["output"])
        self.assertIn("after", result["error"])


class _Painter:
    class CompositionMode(enum.Enum):
        Multiply = 13

    class RenderHint(enum.Flag):
        Antialiasing = 1

    Antialiasing = "already a name of the class"


class QtSixTest(unittest.TestCase):
    def test_qt5_enum_names_exist_while_a_snippet_runs_and_not_after(self):
        module = types.SimpleNamespace(QPainter=_Painter, version="6")
        with OldQtNames([module]):
            self.assertIs(_Painter.Multiply, _Painter.CompositionMode.Multiply)
            self.assertEqual(_Painter.Antialiasing, "already a name of the class")
        self.assertFalse(hasattr(_Painter, "Multiply"))
        self.assertEqual(_Painter.Antialiasing, "already a name of the class")

    def test_a_snippet_uses_the_short_name_of_a_real_qt_class(self):
        module = types.ModuleType("fake_qt")
        module.QPainter = _Painter
        with (
            mock.patch.dict(sys.modules, {"fake_qt": module}),
            mock.patch.object(sandbox, "_qt_modules", return_value=[module]),
            mock.patch.object(OldQtNames, "_found", None),
        ):
            result = run_snippet("from fake_qt import QPainter\nprint(QPainter.Multiply.value)")
        self.assertEqual((result.get("error"), result["output"]), (None, "13\n"))
        self.assertFalse(hasattr(_Painter, "Multiply"))

    def test_a_pyqt5_import_gets_the_qgis_wrapper(self):
        core, package = sys.modules["qgis.PyQt.QtCore"], sys.modules["qgis.PyQt"]
        self.assertIs(import_for_snippet("PyQt5.QtCore", fromlist=("Qt",)), core)
        self.assertIs(import_for_snippet("PyQt5.QtGui"), package)
        self.assertIs(import_for_snippet("PyQt5", fromlist=("QtCore",)), package)
        self.assertIs(import_for_snippet("json"), json)
        result = run_snippet("from PyQt5.QtCore import Qt\nimport json\nprint(json.dumps([Qt is not None]))")
        self.assertEqual((result.get("error"), result["output"]), (None, "[true]\n"))

    def test_the_names_a_qgis3_snippet_expects_are_ready(self):
        with mock.patch.object(sys.modules["qgis.core"], "edit", "the edit context manager", create=True):
            result = run_snippet("print(edit)")
        self.assertEqual(result["output"], "the edit context manager\n")


class _MapLayer:
    def setBlendMode(self, mode):
        """setBlendMode(self, blendMode: QPainter.CompositionMode)
        Set the blending mode used for rendering a layer."""
        raise TypeError("MapLayer.setBlendMode(): argument 1 has unexpected type 'BlendMode'")


class HintTest(unittest.TestCase):
    def error(self, code):
        core = types.ModuleType("fake_core")
        core.MapLayer, core.MapCanvasItem = _MapLayer, object
        gui = types.ModuleType("fake_gui")
        gui.MapCanvas = object
        with (
            mock.patch.dict(sys.modules, {"fake_core": core, "fake_gui": gui}),
            mock.patch.object(hints, "MODULES", ("fake_core", "missing_module", "fake_gui")),
        ):
            return run_snippet(code)["error"]

    def test_a_refused_argument_shows_the_method_s_signature(self):
        error = self.error("from fake_core import MapLayer\nMapLayer().setBlendMode(1)")
        self.assertTrue(error.startswith("MapLayer.setBlendMode(): argument 1 has unexpected type"), error)
        self.assertTrue(error.endswith("Signature: setBlendMode(self, blendMode: QPainter.CompositionMode)."), error)

    def test_a_wrong_name_gets_the_names_that_are_close(self):
        self.assertIn(
            "Similar names: setBlendMode.", self.error("from fake_core import MapLayer\nMapLayer().setBlendMod(1)")
        )
        self.assertIn("Similar names: MapCanvasItem", self.error("from fake_core import MapCanvasItems"))

    def test_an_invented_name_inside_a_call_shows_what_the_call_takes(self):
        opening = "from fake_core import MapLayer\nlayer = MapLayer()\n"
        expected = "Signature: setBlendMode(self, blendMode: QPainter.CompositionMode)."
        for call in (
            "layer.setBlendMode(BlendMode.Multiply)",
            "layer.setBlendMode(\n    blendMode=BlendMode.Multiply\n)",
            "layer.setBlendMode(MapLayer.Multiply)",
            "def apply(target):\n    target.setBlendMode(BlendMode.Multiply)\napply(layer)",
        ):
            with self.subTest(call):
                self.assertIn(expected, self.error(opening + call))
        self.assertNotIn("Signature", self.error(opening + "layer.setBlendMode(1) if BlendMode else 0"))

    def test_a_name_from_another_module_is_located(self):
        for code in ("MapCanvas()", "from fake_core import MapCanvas"):
            with self.subTest(code):
                self.assertTrue(self.error(code).endswith("It is in fake_gui."), self.error(code))

    def test_a_layer_looked_up_by_name_as_an_id_is_explained(self):
        code = "class P:\n    def mapLayer(self, i): return None\nP().mapLayer('roads').name()"
        self.assertIn("mapLayersByName", self.error(code))
        self.assertNotIn("mapLayersByName", self.error("found = None\nfound.name()"))

    def test_an_error_without_a_hint_stays_as_it_was(self):
        for code, error in (("raise ValueError('boom')", "boom"), ("raise NameError('own')", "own")):
            with self.subTest(code):
                self.assertEqual(self.error(code), error)

    def test_a_hint_that_breaks_never_hides_the_error(self):
        with mock.patch.object(hints, "_hint", side_effect=RuntimeError("broken")):
            self.assertEqual(self.error("raise ValueError('boom')"), "boom")


class ToolTest(unittest.TestCase):
    def setUp(self):
        self.tool = RunPythonTool()
        project = mock.patch.object(run_python, "QgsProject").start()
        project.instance().mapLayers.return_value = {}
        project.instance().layerTreeRoot().findLayerIds.return_value = []
        self.addCleanup(mock.patch.stopall)

    def test_the_tool_is_destructive_so_the_user_reads_the_code(self):
        self.assertEqual(self.tool.safety, SAFETY_DESTRUCTIVE)

    def test_intent_is_mandatory(self):
        with self.assertRaises(ValueError) as caught:
            self.tool.prepare({"code": "print(1)"})
        self.assertIn("intent", str(caught.exception))

    def test_prepare_accepts_a_documented_snippet(self):
        prepared = self.tool.prepare({"code": "print(1)", "intent": "check something"})
        self.assertEqual(prepared["code"], "print(1)")
        self.assertEqual(prepared["intent"], "check something")

    def test_execute_revalidates_intent_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "plain-text line"):
            self.tool.execute({"code": "print('unsafe')", "intent": "hidden\u202etext"})

    def test_summary_shows_the_intent_and_never_raises(self):
        self.assertIn("check the CRS", self.tool.summarize_call({"intent": "check the CRS"}))
        self.assertTrue(self.tool.summarize_call({}).strip())

    def test_summary_falls_back_to_the_code_when_intent_is_missing(self):
        self.assertIn("print", self.tool.summarize_call({"code": "print(1)"}))
        self.assertNotIn("\u202e", self.tool.summarize_call({"code": "print('\u202e1')"}))

    def test_execute_returns_the_intent_with_the_output(self):
        result = self.tool.execute({"code": "print('ok')", "intent": "smoke"})
        self.assertEqual(result["intent"], "smoke")
        self.assertIn("ok", result["output"])

    def test_description_does_not_promise_a_security_sandbox(self):
        self.assertIn("not a security sandbox", self.tool.build_description())

    def test_runtime_error_is_a_failed_tool_result_with_context(self):
        result = ToolExecutor().run(
            ToolCall(
                id="python_1",
                name="run_python",
                arguments={"code": "print('before')\nraise RuntimeError('boom')", "intent": "test failure"},
            )
        )
        self.assertFalse(result.ok)
        self.assertIn("before", result.payload["output"])
        self.assertIn("boom", result.payload["error"])

    def test_exact_code_is_in_the_always_visible_confirmation_text(self):
        code = "print('<exact>')\nproject.clear()"
        text = destructive_confirmation_text(["Running Python: smoke"], CodeDetails(code))
        self.assertIn("Exact code to be executed", text)
        self.assertIn(code, text)

    def test_code_confirmation_uses_a_permanently_visible_fixed_font_editor(self):
        body = DOCK_SOURCE.split("def _confirm_code(")[1].split("\ndef ")[0]
        self.assertIn("QPlainTextEdit", body)
        self.assertIn("setReadOnly(True)", body)
        self.assertIn("SystemFont.FixedFont", body)
        self.assertIn("setMinimumHeight", body)
        self.assertIn("summary.setTextFormat(Qt.TextFormat.PlainText)", body)
        self.assertIn("code_title.setTextFormat(Qt.TextFormat.PlainText)", body)
        self.assertIn("question.setTextFormat(Qt.TextFormat.PlainText)", body)


if __name__ == "__main__":
    unittest.main()
