import unittest
from unittest import mock

from ai_agent.qgis_tools.processing import enums, loose, preflight, utils


class _Parameter:
    def __init__(self, name, kind, several=False, options=()):
        self._name, self._kind, self._several, self._options = name, kind, several, list(options)

    def name(self):
        return self._name

    def type(self):
        return self._kind

    def allowMultiple(self):
        return self._several

    def options(self):
        return self._options

    def parentLayerParameterName(self):
        return "INPUT"


class _Algorithm:
    def __init__(self, *parameters):
        self._parameters = parameters

    def id(self):
        return "native:test"

    def parameterDefinitions(self):
        return self._parameters


class _Crs:
    def __init__(self):
        self._valid = False

    def createFromUserInput(self, text):
        self._valid = text.upper().startswith("EPSG:3")

    def isValid(self):
        return self._valid


class _Fields:
    def names(self):
        return ["highway", "surface", "a,b"]


class _Layer:
    def name(self):
        return "Roads"

    def fields(self):
        return _Fields()


def _only(known):
    return mock.patch.object(loose, "resolve_layer", side_effect=lambda value: value in known or None)


class ParameterNamesTest(unittest.TestCase):
    ALGORITHM = _Algorithm(_Parameter("INPUT", "source"), _Parameter("DISTANCE", "distance"))

    def test_a_name_in_another_case_is_the_parameter(self):
        renamed = loose.rename_parameters(self.ALGORITHM, {"input": "roads", "Distance": 5})
        self.assertEqual(renamed, {"INPUT": "roads", "DISTANCE": 5})

    def test_a_name_never_replaces_the_parameter_given_beside_it(self):
        given = {"INPUT": "roads", "input": "rivers", "RADIUS": 5}
        self.assertEqual(loose.rename_parameters(self.ALGORITHM, given), given)


class LooseValuesTest(unittest.TestCase):
    def test_a_distance_with_its_unit_is_the_number_in_metres(self):
        algorithm = _Algorithm(_Parameter("DISTANCE", "distance"))
        for written, number in (("500 m", 500.0), ("500m", 500.0), ("1.5 km", 1500.0), ("20 Metres", 20.0)):
            with self.subTest(written=written):
                self.assertEqual(loose.read_loosely(algorithm, {"DISTANCE": written}), {"DISTANCE": number})
        for kept in ('"width" * 2', "5 miles", "500"):
            with self.subTest(kept=kept):
                self.assertEqual(loose.read_loosely(algorithm, {"DISTANCE": kept}), {"DISTANCE": kept})

    def test_a_layer_given_as_an_object_is_its_name(self):
        algorithm = _Algorithm(_Parameter("INPUT", "source"))
        with _only(()):
            self.assertEqual(loose.read_loosely(algorithm, {"INPUT": {"layer_name": "Roads"}}), {"INPUT": "Roads"})
            with self.assertRaisesRegex(ValueError, "not its selection.*saveselectedfeatures on 'Roads'"):
                loose.read_loosely(algorithm, {"INPUT": {"source": "Roads", "selectedFeaturesOnly": True}})

    def test_layers_in_one_string_are_a_list_and_one_layer_with_a_comma_stays(self):
        algorithm = _Algorithm(_Parameter("LAYERS", "multilayer"))
        with _only(("Roads, old",)):
            self.assertEqual(
                loose.read_loosely(algorithm, {"LAYERS": "roads, rivers"}), {"LAYERS": ["roads", "rivers"]}
            )
            self.assertEqual(loose.read_loosely(algorithm, {"LAYERS": "Roads, old"}), {"LAYERS": "Roads, old"})

    def test_an_extent_a_point_and_a_table_are_read_from_json_shapes(self):
        algorithm = _Algorithm(
            _Parameter("EXTENT", "extent"), _Parameter("START", "point"), _Parameter("TABLE", "matrix")
        )
        given = {
            "EXTENT": {"xmin": 37.0, "ymin": 55.0, "xmax": 37.5, "ymax": 56.0},
            "START": [37.1, 55.7],
            "TABLE": [[0, 50, 1], [50, 200, 2]],
        }
        self.assertEqual(
            loose.read_loosely(algorithm, given),
            {"EXTENT": "37.0,37.5,55.0,56.0", "START": "37.1,55.7", "TABLE": [0, 50, 1, 50, 200, 2]},
        )
        ordered = [37.0, 55.0, 37.5, 56.0]
        self.assertEqual(
            loose.read_loosely(algorithm, {"EXTENT": ordered}), {"EXTENT": ordered}, "its order is unknown"
        )

    def test_the_current_view_is_the_canvas_extent_with_its_crs(self):
        algorithm = _Algorithm(_Parameter("EXTENT", "extent"))
        canvas = mock.Mock()
        canvas.extent.return_value = mock.Mock(
            xMinimum=lambda: 1.0, xMaximum=lambda: 2.0, yMinimum=lambda: 3.0, yMaximum=lambda: 4.0
        )
        canvas.mapSettings.return_value.destinationCrs.return_value.authid.return_value = "EPSG:3857"
        with mock.patch("qgis.utils.iface", mock.Mock(mapCanvas=lambda: canvas), create=True):
            read = loose.read_loosely(algorithm, {"EXTENT": "Canvas"})
        self.assertEqual(read, {"EXTENT": "1.0,2.0,3.0,4.0 [EPSG:3857]"})

    def test_the_current_view_without_a_map_is_said_before_the_queue(self):
        algorithm = _Algorithm(_Parameter("EXTENT", "extent"))
        with (
            mock.patch("qgis.utils.iface", None, create=True),
            self.assertRaisesRegex(ValueError, "EXTENT cannot take the current view"),
        ):
            loose.read_loosely(algorithm, {"EXTENT": "current map view"})


class CrsValueTest(unittest.TestCase):
    ALGORITHM = _Algorithm(_Parameter("TARGET_CRS", "crs"))

    def setUp(self):
        for patcher in (mock.patch.object(loose, "QgsCoordinateReferenceSystem", _Crs), _only(("Roads",))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_crs_qgis_cannot_read_is_refused_before_the_queue(self):
        for value in ("UTM zone 37N", "EPSG:99999"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "TARGET_CRS=.* is not a coordinate"):
                loose.check_crs_values(self.ALGORITHM, {"TARGET_CRS": value})

    def test_a_code_the_project_crs_and_a_layer_pass(self):
        for value in ("EPSG:32637", "ProjectCrs", "Roads", "", None):
            with self.subTest(value=value):
                loose.check_crs_values(self.ALGORITHM, {"TARGET_CRS": value})


class FieldListTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(preflight, "resolve_layer", return_value=_Layer())
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(preflight, "QgsVectorLayer", _Layer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_fields_in_one_string_are_matched_one_by_one(self):
        algorithm = _Algorithm(_Parameter("INPUT", "source"), _Parameter("FIELD", "field", several=True))
        matched = preflight.match_fields(algorithm, {"INPUT": "roads", "FIELD": "Highway, surface"})
        self.assertEqual(matched["FIELD"], ["highway", "surface"])
        self.assertEqual(preflight.match_fields(algorithm, {"INPUT": "roads", "FIELD": "a,b"})["FIELD"], "a,b")

    def test_a_single_field_parameter_keeps_its_text(self):
        algorithm = _Algorithm(_Parameter("INPUT", "source"), _Parameter("FIELD", "field"))
        with self.assertRaisesRegex(ValueError, "Field not found: 'highway,surface'"):
            preflight.match_fields(algorithm, {"INPUT": "roads", "FIELD": "highway,surface"})


class EnumWordsTest(unittest.TestCase):
    TYPES = ["Decimal (double)", "Integer (32 bit)", "Text (string)", "Date", "String List", "Integer List"]
    OPERATORS = ["=", "≠", ">", "≥", "begins with"]
    METHODS = ["Create separate feature (one-to-many)", "Take the first matching feature only (one-to-one)"]

    def test_the_word_a_model_writes_finds_the_option(self):
        written = (
            (self.TYPES, "float", 0),
            (self.TYPES, "Double", 0),
            (self.TYPES, "integer", 1),
            (self.TYPES, "int", 1),
            (self.TYPES, "string", 2),
            (self.TYPES, "str", 2),
            (self.TYPES, "string list", 4),
            (self.OPERATORS, "==", 0),
            (self.OPERATORS, "equals", 0),
            (self.OPERATORS, "!=", 1),
            (self.OPERATORS, ">=", 3),
            (self.METHODS, "one-to-one", 1),
            (["intersect", "contain", "are within"], "inside", 2),
            (["Distance (Douglas-Peucker)", "Snap to grid"], "Douglas-Peucker", 0),
        )
        for options, text, index in written:
            with self.subTest(text=text):
                self.assertEqual(enums._coerce_enum_value(options, text), index)

    def test_a_word_two_options_share_stays_as_written(self):
        options = ["Point", "Rectangle (Polygon)", "Hexagon (Polygon)"]
        self.assertEqual(enums._coerce_enum_value(options, "polygon"), "polygon")


class RefusalWordingTest(unittest.TestCase):
    def test_a_refused_value_is_told_the_shape_its_type_takes(self):
        parameter = _Parameter("EXTENT", "extent")
        parameter.checkValueIsAcceptable = lambda value: False
        with self.assertRaisesRegex(ValueError, r"EXTENT=\[1, 2, 3, 4\]: it takes \"xmin,xmax,ymin,ymax"):
            utils.check_parameter_values(_Algorithm(parameter), {"EXTENT": [1, 2, 3, 4]})


class _Named:
    def __init__(self, identifier):
        self._id = identifier

    def id(self):
        return self._id


class SimilarIdsTest(unittest.TestCase):
    def test_an_invented_identifier_is_answered_with_the_ones_that_hold_it(self):
        registry = mock.Mock()
        registry.algorithmById.return_value = None
        registry.algorithms.return_value = [_Named("native:fieldcalculator"), _Named("native:buffer")]
        with mock.patch.object(utils, "get_registry", return_value=registry):
            with self.assertRaisesRegex(ValueError, "Similar identifiers: native:fieldcalculator\\."):
                utils.find_algorithm("native:fieldcalc")
            with self.assertRaisesRegex(ValueError, r"native:zzz\. Look the exact"):
                utils.find_algorithm("native:zzz")


if __name__ == "__main__":
    unittest.main()
