import os
import tempfile
import unittest
from unittest import mock

import tests  # noqa: F401
from ai_agent.qgis_tools.base import SAFETY_DESTRUCTIVE, SAFETY_WRITE
from ai_agent.qgis_tools.project import duplicate_layer, layer_source, save_map_image
from ai_agent.qgis_tools.project.zoom_to_area import ZoomToAreaTool
from ai_agent.qgis_tools.style import set_blend_mode


class FakeVector:
    def __init__(self, provider="ogr", understands=True, count=3, editing=False):
        self._provider, self._understands, self._count, self._editing = provider, understands, count, editing
        self.subset = '"places" > 1'

    def name(self):
        return "schools"

    def dataProvider(self):
        field = mock.Mock()
        field.name.return_value = "places"
        return mock.Mock(fields=lambda: [field], supportsSubsetString=lambda: True)

    def providerType(self):
        return self._provider

    def source(self):
        return "/data/schools.gpkg"

    def isEditable(self):
        return self._editing

    def subsetString(self):
        return self.subset

    def setSubsetString(self, text):
        self.subset = text
        return True

    def featureCount(self):
        return self._count if self._understands or self.subset == '"places" > 1' else -1


class FilterTest(unittest.TestCase):
    def check(self, layer, text='"places" > 5', columns=("places",), probe=None):
        expression = mock.Mock(return_value=mock.Mock(referencedColumns=lambda: list(columns)))
        with (
            mock.patch.object(layer_source, "QgsVectorLayer", FakeVector),
            mock.patch.object(layer_source, "QgsExpression", expression),
            mock.patch.object(layer_source, "compile_expression"),
            mock.patch.object(layer_source, "opened", return_value=probe or FakeVector()),
        ):
            return layer_source.checked_filter(layer, text)

    def test_a_filter_the_source_understands_passes_and_an_empty_one_clears(self):
        self.assertEqual(self.check(FakeVector()), '"places" > 5')
        self.assertEqual(self.check(FakeVector(), text=""), "")

    def test_a_filter_that_would_mislead_is_refused(self):
        for reason, options in (
            ("Similar fields: places", {"columns": ("place",)}),
            ("did not understand", {"probe": FakeVector(understands=False)}),
            ("No feature", {"probe": FakeVector(count=0)}),
        ):
            with self.subTest(reason), self.assertRaisesRegex(ValueError, reason):
                self.check(FakeVector(), **options)
        with self.assertRaisesRegex(ValueError, "editing mode"):
            self.check(FakeVector(editing=True))

    def test_a_refused_filter_leaves_the_old_one(self):
        layer = FakeVector(understands=False)
        with self.assertRaises(ValueError):
            layer_source.apply_filter(layer, "nonsense")
        self.assertEqual(layer.subset, '"places" > 1')


class CopyTest(unittest.TestCase):
    def setUp(self):
        self.layer = mock.Mock()
        self.layer.name.return_value = "schools"
        self.enterContext(mock.patch.object(duplicate_layer, "layer_names", lambda: ["schools", "schools 2"]))

    def test_a_copy_gets_a_free_name(self):
        self.assertEqual(duplicate_layer._copy_name({}, self.layer), "schools 3")
        self.assertEqual(duplicate_layer._copy_name({"new_name": " Large "}, self.layer), "Large")
        with self.assertRaisesRegex(ValueError, "already in the project"):
            duplicate_layer._copy_name({"new_name": "schools 2"}, self.layer)

    def test_the_step_names_both_layers(self):
        tool = duplicate_layer.DuplicateLayerTool()
        self.assertEqual(tool.summarize_call({"layer_name": "schools"}), "Copying layer 'schools'.")
        named = tool.summarize_call({"layer_name": "schools", "new_name": "Large"})
        self.assertEqual(named, "Copying layer 'schools' as 'Large'.")
        self.assertIn("shows only a > 1", tool.summarize_call({"layer_name": "schools", "filter": "a > 1"}))


class MapImageTest(unittest.TestCase):
    def setUp(self):
        self.tool = save_map_image.SaveMapImageTool()
        self.enterContext(mock.patch.object(save_map_image, "require_canvas"))
        self.folder = self.enterContext(tempfile.TemporaryDirectory())

    def test_the_path_is_checked_before_queueing(self):
        for path, reason in (
            (os.path.join(self.folder, "map.pdf"), "must end in"),
            (os.path.join(self.folder, "none", "map.png"), "does not exist"),
        ):
            with self.subTest(path), self.assertRaisesRegex(ValueError, reason):
                self.tool.prepare({"path": path})
        prepared = self.tool.prepare({"path": os.path.join(self.folder, "map.png"), "width": 90000})
        self.assertEqual(prepared["width"], save_map_image.MAX_WIDTH)

    def test_replacing_a_file_asks_first(self):
        path = os.path.join(self.folder, "map.png")
        self.assertEqual(self.tool.safety_for({"path": path}), SAFETY_WRITE)
        with open(path, "wb") as handle:
            handle.write(b"x")
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.tool.prepare({"path": path})
        self.assertEqual(self.tool.safety_for({"path": path, "overwrite": True}), SAFETY_DESTRUCTIVE)
        self.assertIn("Overwriting", self.tool.summarize_call({"path": path, "overwrite": True}))


class SmallToolsTest(unittest.TestCase):
    def test_a_scale_alone_is_enough_to_change_the_view(self):
        tool = ZoomToAreaTool()
        prepared = tool.prepare({"scale": "25000"})
        self.assertEqual(prepared["scale"], 25000.0)
        self.assertEqual(tool.summarize_call(prepared), "Setting the map scale to 1:25000.")

    def test_a_blend_mode_is_read_as_people_write_it(self):
        self.assertEqual(set_blend_mode._checked_mode("Soft light"), "soft_light")
        with self.assertRaisesRegex(ValueError, "Available: normal"):
            set_blend_mode._checked_mode("glow")
        layer = mock.Mock()
        layer.blendMode.return_value.name = "CompositionMode_ColorBurn"
        self.assertEqual(set_blend_mode.blend_mode(layer), "burn")


if __name__ == "__main__":
    unittest.main()
