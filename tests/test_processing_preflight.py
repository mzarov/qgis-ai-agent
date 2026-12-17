import os
import tempfile
import unittest
from unittest import mock

from ai_agent.qgis_tools.common import expressions
from ai_agent.qgis_tools.processing import destinations, enums, preflight, utils
from ai_agent.qgis_tools.processing.destinations import TEMPORARY_OUTPUT


class _Parameter:
    def __init__(self, name, kind, parent="", options=(), by_default=None, optional=False, raster_syntax=False):
        self._name, self._kind, self._parent, self._options = name, kind, parent, list(options)
        self._by_default, self.optional, self._raster_syntax = by_default, optional, raster_syntax

    def name(self):
        return self._name

    def type(self):
        return self._kind

    def options(self):
        return self._options

    def usesStaticStrings(self):
        return False

    def parentLayerParameterName(self):
        return self._parent

    def createByDefault(self):
        return self._by_default

    def checkValueIsAcceptable(self, value):
        return isinstance(value, int)

    def expressionType(self):
        return "raster calculator" if self._raster_syntax else preflight.Qgis.ExpressionType.Qgis


class _Algorithm:
    def __init__(self, *parameters):
        self._parameters = parameters

    def id(self):
        return "native:test"

    def parameterDefinitions(self):
        return self._parameters


class _Fields:
    def __init__(self, names):
        self._names = names

    def names(self):
        return list(self._names)


class _Vector:
    def __init__(self, name="Cities", fields=("name", "pop")):
        self._name, self._fields = name, _Fields(fields)

    def name(self):
        return self._name

    def fields(self):
        return self._fields


class _Raster:
    def name(self):
        return "DEM"


class _Expression:
    def __init__(self, text):
        self._text = text

    def hasParserError(self):
        return "==" in self._text

    def parserErrorString(self):
        return "syntax error, unexpected EQ"

    def referencedFunctions(self):
        return set()

    def referencedColumns(self):
        return {word.strip('"') for word in self._text.split() if word.startswith('"')}


class CoercionTest(unittest.TestCase):
    GRID = ["Point", "Line", "Rectangle (Polygon)", "Diamond (Polygon)", "Hexagon (Polygon)"]

    def test_a_word_or_a_start_of_one_option_is_that_option(self):
        self.assertEqual(enums._coerce_enum_value(self.GRID, "hexagon"), 4)
        self.assertEqual(enums._coerce_enum_value(["intersect", "contain", "are within"], "intersects"), 0)
        self.assertEqual(enums._coerce_enum_value(["intersect", "contain", "are within"], "within"), 2)
        self.assertEqual(enums._coerce_enum_value(["Mean", "Median", "Maximum", "Minimum"], "Max"), 2)

    def test_a_text_that_fits_several_options_or_none_stays_as_sent(self):
        self.assertEqual(enums._coerce_enum_value(self.GRID, "polygon"), "polygon")
        self.assertEqual(enums._coerce_enum_value(["m", "km", "Maximum"], "me"), "me")
        self.assertEqual(enums._coerce_enum_value(self.GRID, "Float"), "Float")

    def test_a_refused_enum_value_is_answered_with_the_options(self):
        algorithm = _Algorithm(_Parameter("TYPE", "enum", options=["Decimal", "Integer"]))
        with self.assertRaisesRegex(ValueError, r"TYPE='Float': it takes the number of .*0 = Decimal, 1 = Integer\."):
            utils.check_parameter_values(algorithm, {"TYPE": "Float"})

    def test_one_layer_in_a_list_and_a_bare_epsg_code_are_read_as_meant(self):
        algorithm = _Algorithm(
            _Parameter("INPUT", "source"), _Parameter("LAYERS", "multilayer"), _Parameter("TARGET_CRS", "crs")
        )
        with mock.patch.object(utils, "_coerce_layer_reference", side_effect=lambda value: value):
            prepared = utils.coerce_parameters(
                algorithm, {"INPUT": ["roads"], "LAYERS": ["roads"], "TARGET_CRS": 32637}
            )
        self.assertEqual(prepared, {"INPUT": "roads", "LAYERS": ["roads"], "TARGET_CRS": "EPSG:32637"})
        self.assertEqual(utils._coerce_crs("EPSG:4326"), "EPSG:4326")
        self.assertIs(utils._coerce_crs(True), True)

    def test_an_optional_output_qgis_makes_by_default_is_made(self):
        algorithm = _Algorithm(
            _Parameter("OUTPUT", "sink", by_default=True, optional=True),
            _Parameter("NON_MATCHING", "sink", by_default=False, optional=True),
            _Parameter("OUTPUT_HTML_FILE", "fileDestination", by_default=True, optional=True),
            _Parameter("REQUIRED", "rasterDestination"),
        )
        with mock.patch.object(utils, "is_optional", side_effect=lambda parameter: parameter.optional):
            prepared = utils.coerce_parameters(algorithm, {})
        self.assertEqual(prepared, {"OUTPUT": TEMPORARY_OUTPUT, "REQUIRED": TEMPORARY_OUTPUT})


class OutputNamingTest(unittest.TestCase):
    def test_a_name_written_into_the_output_names_the_layer(self):
        named, name = destinations.name_layer_outputs({"OUTPUT": "memory:Roads UTM"}, ["OUTPUT"], "")
        self.assertEqual((named, name), ({"OUTPUT": "memory:Roads UTM"}, "Roads UTM"))
        named, name = destinations.name_layer_outputs({"OUTPUT": "Roads buffer"}, ["OUTPUT"], "")
        self.assertEqual((named, name), ({"OUTPUT": TEMPORARY_OUTPUT}, "Roads buffer"))

    def test_the_output_name_the_model_gave_wins_and_real_destinations_stay(self):
        path = os.path.join(tempfile.gettempdir(), "roads.gpkg")
        for value in ("memory:", TEMPORARY_OUTPUT, path, "ogr:dbname='x.gpkg' table=\"roads\"", "roads.gpkg"):
            with self.subTest(value=value):
                named, name = destinations.name_layer_outputs({"OUTPUT": value}, ["OUTPUT"], "Kept")
                self.assertEqual((named, name), ({"OUTPUT": value}, "Kept"))
        self.assertEqual(destinations.name_layer_outputs({"FOLDER": "tiles"}, [], ""), ({"FOLDER": "tiles"}, ""))

    def test_a_relative_file_lands_beside_the_project_not_where_qgis_runs(self):
        with mock.patch.object(destinations, "output_path", lambda raw: os.path.join("/home", raw)):
            full = destinations.with_full_paths({"OUTPUT": "roads.gpkg", "FOLDER": "tiles"}, ["OUTPUT", "FOLDER"])
            expected = {"OUTPUT": os.path.join("/home", "roads.gpkg"), "FOLDER": os.path.join("/home", "tiles")}
            self.assertEqual(full, expected)
            for value in (TEMPORARY_OUTPUT, "memory:Roads", "postgres://dbname='gis' table=\"roads\""):
                self.assertEqual(destinations.with_full_paths({"OUTPUT": value}, ["OUTPUT"]), {"OUTPUT": value})

    def test_the_folder_of_a_new_file_is_made_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as root:
            target = os.path.join(root, "new", "deep", "slope.tif")
            folder = os.path.join(root, "tiles")
            destinations.make_output_folders(
                {"OUTPUT": target + "|layername=slope", "FOLDER": folder, "OTHER": TEMPORARY_OUTPUT},
                ["OUTPUT", "FOLDER", "OTHER"],
            )
            self.assertTrue(os.path.isdir(os.path.dirname(target)))
            self.assertFalse(os.path.exists(target))
            self.assertFalse(os.path.exists(folder))


class PreflightTest(unittest.TestCase):
    def setUp(self):
        self.layers = {"cities-id": _Vector(), "dem-id": _Raster()}
        for patcher in (
            mock.patch.object(preflight, "resolve_layer", side_effect=lambda value: self.layers.get(value)),
            mock.patch.object(preflight, "QgsVectorLayer", _Vector),
            mock.patch.object(preflight, "LAYER_KINDS", {"raster": (_Raster, "raster"), "source": (_Vector, "vector")}),
            mock.patch.object(expressions, "QgsExpression", _Expression),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_field_is_matched_to_its_real_spelling(self):
        algorithm = _Algorithm(
            _Parameter("INPUT", "source"), _Parameter("FIELD", "field", "INPUT"), _Parameter("KEEP", "field", "INPUT")
        )
        matched = preflight.match_fields(algorithm, {"INPUT": "cities-id", "FIELD": ["Name", "pop"], "KEEP": "POP"})
        self.assertEqual(matched, {"INPUT": "cities-id", "FIELD": ["name", "pop"], "KEEP": "pop"})

    def test_a_field_the_layer_lacks_is_refused_with_its_fields(self):
        algorithm = _Algorithm(_Parameter("INPUT", "source"), _Parameter("FIELD", "field", "INPUT"))
        with self.assertRaisesRegex(
            ValueError, r"Field not found: 'population' in layer 'Cities' \(FIELD\).*name, pop"
        ):
            preflight.match_fields(algorithm, {"INPUT": "cities-id", "FIELD": "population"})

    def test_a_layer_an_earlier_step_makes_is_not_checked(self):
        algorithm = _Algorithm(
            _Parameter("INPUT", "source"),
            _Parameter("FIELD", "field", "INPUT"),
            _Parameter("EXPRESSION", "expression", "INPUT"),
        )
        arguments = {"INPUT": "Cities UTM", "FIELD": "population", "EXPRESSION": '"density" > 5'}
        self.assertEqual(preflight.match_fields(algorithm, arguments), arguments)
        preflight.check_layer_kinds(algorithm, arguments)
        preflight.check_expressions(algorithm, arguments)

    def test_a_layer_of_the_wrong_kind_is_refused_by_its_name(self):
        algorithm = _Algorithm(_Parameter("INPUT", "raster"), _Parameter("ZONES", "source"))
        with self.assertRaisesRegex(ValueError, "Layer 'Cities' is not a raster layer: INPUT of native:test"):
            preflight.check_layer_kinds(algorithm, {"INPUT": "cities-id", "ZONES": "cities-id"})
        with self.assertRaisesRegex(ValueError, "Layer 'DEM' is not a vector layer: ZONES"):
            preflight.check_layer_kinds(algorithm, {"INPUT": "dem-id", "ZONES": "dem-id"})
        preflight.check_layer_kinds(algorithm, {"INPUT": "dem-id", "ZONES": "cities-id"})

    def test_an_expression_that_cannot_run_is_refused_before_the_queue(self):
        algorithm = _Algorithm(
            _Parameter("INPUT", "source"),
            _Parameter("EXPRESSION", "expression", "INPUT"),
            _Parameter("FIELDS_MAPPING", "fields_mapping", "INPUT"),
        )
        with self.assertRaisesRegex(ValueError, "Could not parse the expression in 'EXPRESSION'.*unexpected EQ"):
            preflight.check_expressions(algorithm, {"INPUT": "cities-id", "EXPRESSION": "name == 'Moscow'"})
        with self.assertRaisesRegex(ValueError, "'EXPRESSION' refers to fields that do not exist: population"):
            preflight.check_expressions(algorithm, {"INPUT": "cities-id", "EXPRESSION": '"population" > 5'})
        with self.assertRaisesRegex(ValueError, "'FIELDS_MAPPING' refers to fields that do not exist: nam"):
            mapping = [{"name": "n", "expression": '"nam"'}]
            preflight.check_expressions(algorithm, {"INPUT": "cities-id", "FIELDS_MAPPING": mapping})
        preflight.check_expressions(algorithm, {"INPUT": "cities-id", "EXPRESSION": '"pop" > 5'})

    def test_the_raster_calculator_keeps_its_own_syntax(self):
        algorithm = _Algorithm(_Parameter("EXPRESSION", "expression", raster_syntax=True))
        preflight.check_expressions(algorithm, {"EXPRESSION": '"dem@1" == 2 AND "elev.tif@2" > 0'})

    def test_a_raster_band_written_without_quotes_is_named(self):
        algorithm = _Algorithm(_Parameter("EXPRESSION", "expression", raster_syntax=True))
        with self.assertRaisesRegex(ValueError, 'A raster band in EXPRESSION goes in double quotes: "dem@1"'):
            preflight.check_expressions(algorithm, {"EXPRESSION": "dem@1 * 2"})


class _NamedLayer:
    def __init__(self, name):
        self._name = name

    def name(self):
        return self._name


class LayersExistTest(unittest.TestCase):
    def setUp(self):
        project = mock.Mock()
        project.mapLayers.return_value = {"roads-id": _NamedLayer("Roads"), "dem-id": _NamedLayer("DEM")}
        for patcher in (
            mock.patch.object(utils.QgsProject, "instance", return_value=project),
            mock.patch.object(utils, "resolve_layer", side_effect=lambda value: value == "roads-id" or None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.algorithm = _Algorithm(_Parameter("INPUT", "source"), _Parameter("LAYERS", "multilayer"))

    def test_a_name_no_layer_has_at_apply_is_answered_with_the_layers(self):
        with self.assertRaisesRegex(
            ValueError, r"Layer not found: 'Buffered roads' for INPUT.*'Roads', 'DEM'.*output_name"
        ):
            utils.check_layers_exist(self.algorithm, {"INPUT": "Buffered roads"})

    def test_a_layer_of_the_project_a_path_and_a_uri_pass(self):
        for value in ("roads-id", "/data/roads.gpkg", "C:\\data\\roads.shp", "Point?crs=EPSG:4326", __file__):
            with self.subTest(value=value):
                utils.check_layers_exist(self.algorithm, {"INPUT": value, "LAYERS": ["roads-id", "/data/a.shp"]})

    def test_a_missing_layer_in_a_list_and_a_missing_extent_layer_are_named(self):
        algorithm = _Algorithm(_Parameter("LAYERS", "multilayer"), _Parameter("EXTENT", "extent"))
        with self.assertRaisesRegex(ValueError, "Layer not found: 'nothing' for LAYERS"):
            utils.check_layers_exist(algorithm, {"LAYERS": ["roads-id", "nothing"]})
        with self.assertRaisesRegex(ValueError, "Layer not found: 'the map' for EXTENT"):
            utils.check_layers_exist(algorithm, {"EXTENT": "the map"})
        utils.check_layers_exist(algorithm, {"EXTENT": "37.0,37.5,55.0,56.0"})
        utils.check_layers_exist(algorithm, {"EXTENT": "37.0,37.5,55.0,56.0 [EPSG:4326]"})

    def test_an_output_name_a_layer_already_has_is_refused_before_the_queue(self):
        with self.assertRaisesRegex(ValueError, "A layer named 'roads' is already in the project"):
            utils.check_output_name_free(" roads ")
        utils.check_output_name_free("Roads buffer")
        utils.check_output_name_free("")


class _Known:
    def __init__(self, identifier):
        self._identifier = identifier

    def id(self):
        return self._identifier


class FindAlgorithmTest(unittest.TestCase):
    def setUp(self):
        names = ("native:buffer", "gdal:buffer", "native:clip", "gdal:cliprasterbyextent")
        self.known = [_Known(name) for name in names]
        registry = mock.Mock()
        registry.algorithms.return_value = self.known
        registry.algorithmById.side_effect = lambda wanted: next((a for a in self.known if a.id() == wanted), None)
        patcher = mock.patch.object(utils, "get_registry", return_value=registry)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_letter_case_a_bare_name_and_a_missing_provider_find_the_algorithm(self):
        for wanted, found in (
            ("native:Buffer", "native:buffer"),
            ("buffer", "native:buffer"),
            ("saga:clip", "native:clip"),
            ("cliprasterbyextent", "gdal:cliprasterbyextent"),
        ):
            with self.subTest(wanted=wanted):
                self.assertEqual(utils.find_algorithm(wanted).id(), found)

    def test_a_name_two_providers_share_lists_both(self):
        self.known[0] = _Known("grass:buffer")
        with self.assertRaisesRegex(ValueError, "Algorithm not found: buffer. Algorithms with that name: grass:buffer"):
            utils.find_algorithm("buffer")
        with self.assertRaisesRegex(ValueError, r"Algorithm not found: native:nothing\. Look the exact"):
            utils.find_algorithm("native:nothing")


if __name__ == "__main__":
    unittest.main()
