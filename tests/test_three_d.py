import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ai_agent.qgis_tools.python import sandbox
from ai_agent.qgis_tools.three_d import view as module
from ai_agent.qgis_tools.three_d.open_3d_view import Open3dViewTool
from ai_agent.qgis_tools.three_d.set_3d_height import Set3dHeightTool


class ViewTest(unittest.TestCase):
    def test_a_missing_api_yields_a_clear_refusal(self):
        with patch.object(module, "load_3d", lambda: None), self.assertRaises(ValueError) as caught:
            Open3dViewTool().prepare({})
        self.assertIn("3D", str(caught.exception))

    def test_the_3d_module_is_loaded_before_qgis_is_asked_for_a_view(self):
        # Without it QGIS crashes on the way back from the call.
        order = []
        window = SimpleNamespace(
            createNewMapCanvas3D=lambda name: None, mapCanvases3D=lambda: order.append("views") or []
        )
        with (
            patch.object(module, "main_window", lambda: window),
            patch.object(module, "load_3d", lambda: order.append("module") or object()),
        ):
            module.open_views()
        self.assertEqual(order, ["module", "views"])

    def test_a_snippet_about_3d_gets_the_module_first(self):
        loaded = []
        with patch.object(sandbox, "load_3d", lambda: loaded.append(True)):
            sandbox.run_snippet("print(1)")
            sandbox.run_snippet("print('mapCanvases3D')")
        self.assertEqual(loaded, [True])

    def test_summary_never_raises(self):
        for tool in (Open3dViewTool(), Set3dHeightTool()):
            self.assertTrue(tool.summarize_call({}).strip())


if __name__ == "__main__":
    unittest.main()
