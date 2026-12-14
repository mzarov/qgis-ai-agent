import os
import tempfile
import unittest
from unittest import mock

from qgis.core import QgsVectorLayer

from ai_agent.qgis_tools.base import SAFETY_READ
from ai_agent.qgis_tools.inspect import select_features as select_module
from ai_agent.qgis_tools.inspect.select_features import SelectFeaturesTool
from ai_agent.qgis_tools.project import export_layer as export_module
from ai_agent.qgis_tools.project.export_layer import FORMATS, ExportLayerTool, _checked_path, _suffix
from ai_agent.ui import welcome


class SelectableLayer(QgsVectorLayer):
    def __init__(self, matched=3, selected=()):
        self.expressions = []
        self._matched = matched
        self._selected = list(selected)

    def name(self):
        return "Дороги"

    def id(self):
        return "roads_id"

    def selectByExpression(self, expression):
        self.expressions.append(expression)
        self._selected = list(range(self._matched))

    def selectByIds(self, ids):
        self._selected = list(ids)

    def selectedFeatureCount(self):
        return len(self._selected)

    def selectedFeatureIds(self):
        return list(self._selected)


class SelectFeaturesTest(unittest.TestCase):
    def setUp(self):
        self.tool = SelectFeaturesTool()
        self.layer = SelectableLayer()
        self.saved_find = select_module.find_layer_by_name
        self.saved_compile = select_module.compile_expression
        select_module.find_layer_by_name = lambda name: self.layer
        select_module.compile_expression = lambda text, label, layer=None: None

    def tearDown(self):
        select_module.find_layer_by_name = self.saved_find
        select_module.compile_expression = self.saved_compile

    def test_selection_is_a_read_tool(self):
        self.assertEqual(self.tool.safety, SAFETY_READ)

    def test_a_missing_filter_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            self.tool.execute({"layer_name": "Дороги", "filter": "  "})
        self.assertIn("filter is required", str(caught.exception))

    def test_matching_features_are_selected_and_counted(self):
        result = self.tool.execute({"layer_name": "Дороги", "filter": "highway = 'motorway'"})
        self.assertEqual(result["selected"], 3)
        self.assertEqual(self.layer.expressions, ["highway = 'motorway'"])

    def test_an_empty_match_says_so_instead_of_pretending(self):
        self.layer._matched = 0
        result = self.tool.execute({"layer_name": "Дороги", "filter": "highway = 'nope'"})
        self.assertEqual(result["selected"], 0)
        self.assertIn("Nothing matches", result["note"])

    def test_a_replaced_selection_is_reported(self):
        self.layer._selected = [10, 11]
        result = self.tool.execute({"layer_name": "Дороги", "filter": "highway = 'motorway'"})
        self.assertEqual(result["previous_selection_count"], 2)
        self.assertIn("previous selection of 2 features", result["note"])
        self.assertEqual(result["layer_id"], "roads_id")

    def test_an_empty_match_keeps_the_users_selection(self):
        self.layer._matched = 0
        self.layer._selected = [10, 11]
        result = self.tool.execute({"layer_name": "Дороги", "filter": "highway = 'nope'"})
        self.assertEqual(self.layer.selectedFeatureIds(), [10, 11])
        self.assertEqual(result["previous_selection_count"], 2)

    def test_summary_never_raises(self):
        self.assertTrue(self.tool.summarize_call({}).strip())


class ExportPathTest(unittest.TestCase):
    def test_every_known_extension_maps_to_a_driver(self):
        for suffix, driver in FORMATS.items():
            self.assertTrue(driver)
            self.assertTrue(suffix.startswith("."))

    def test_an_unknown_extension_lists_the_supported_ones(self):
        with self.assertRaises(ValueError) as caught:
            _checked_path("/tmp/data.kml")
        self.assertIn(".geojson", str(caught.exception))

    def test_a_missing_folder_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            _checked_path("/no/such/folder/data.gpkg")
        self.assertIn("does not exist", str(caught.exception))

    def test_a_bare_file_name_is_written_to_the_home_folder_of_an_unsaved_project(self):
        self.assertEqual(_checked_path("roads.gpkg"), os.path.join(os.path.expanduser("~"), "roads.gpkg"))

    def test_the_suffix_is_read_case_insensitively(self):
        self.assertEqual(_suffix("/tmp/DATA.GeoJSON"), ".geojson")

    def test_a_valid_path_passes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "out.gpkg")
            self.assertEqual(_checked_path(path), path)


class ExportLayerTest(unittest.TestCase):
    def setUp(self):
        self.tool = ExportLayerTool()
        self.layer = SelectableLayer(matched=0)
        self.saved = export_module._require_vector
        export_module._require_vector = lambda name, layer_id="": self.layer

    def tearDown(self):
        export_module._require_vector = self.saved

    def test_selected_only_without_a_selection_is_refused(self):
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(ValueError) as caught:
            self.tool.prepare(
                {
                    "layer_name": "Дороги",
                    "path": os.path.join(folder, "out.gpkg"),
                    "selected_only": True,
                }
            )
        self.assertIn("Nothing is selected", str(caught.exception))

    def test_a_bad_crs_is_refused_before_writing(self):
        class Invalid:
            def __init__(self, text):
                self.text = text

            def isValid(self):
                return False

        saved = export_module.QgsCoordinateReferenceSystem
        export_module.QgsCoordinateReferenceSystem = Invalid
        try:
            with tempfile.TemporaryDirectory() as folder, self.assertRaises(ValueError) as caught:
                self.tool.prepare(
                    {"layer_name": "Дороги", "path": os.path.join(folder, "out.gpkg"), "crs": "нет такой"}
                )
        finally:
            export_module.QgsCoordinateReferenceSystem = saved
        self.assertIn("coordinate system", str(caught.exception))

    def test_summary_never_raises(self):
        self.assertTrue(self.tool.summarize_call({}).strip())

    def test_a_csv_export_keeps_the_geometry_as_wkt(self):
        written = []

        def write(layer, path, context, options):
            written.append(options)
            return (export_module.QgsVectorFileWriter.WriterError.NoError, "")

        with (
            tempfile.TemporaryDirectory() as folder,
            mock.patch.object(export_module.QgsVectorFileWriter, "writeAsVectorFormatV3", side_effect=write),
        ):
            result = self.tool.execute({"layer_name": "Дороги", "path": os.path.join(folder, "roads.csv")})
            gpkg = self.tool.execute({"layer_name": "Дороги", "path": os.path.join(folder, "roads.gpkg")})
        self.assertEqual(written[0].layerOptions, ["GEOMETRY=AS_WKT"])
        self.assertIn("WKT", result["note"])
        self.assertNotIn("note", gpkg)
        self.assertEqual(result["layer_id"], "roads_id")


class WelcomeTest(unittest.TestCase):
    def test_a_configured_plugin_offers_examples(self):
        title, _, suggestions = welcome.welcome_content(True)
        self.assertEqual(title, welcome.READY_TITLE)
        self.assertEqual(suggestions, welcome.SUGGESTIONS)

    def test_an_unconfigured_plugin_points_at_the_settings_instead(self):
        title, _, suggestions = welcome.welcome_content(False)
        self.assertEqual(title, welcome.NEEDS_KEY_TITLE)
        self.assertEqual(suggestions, ())

    def test_the_examples_are_real_requests_not_placeholders(self):
        for role, text in welcome.SUGGESTIONS:
            self.assertIn(role, ("layer", "style", "image", "measure"))
            self.assertGreater(len(text), 20)
            self.assertNotIn("TODO", text)

    def test_the_unconfigured_copy_explains_the_local_option(self):
        self.assertIn("localhost", welcome.NEEDS_KEY_BODY)


if __name__ == "__main__":
    unittest.main()
