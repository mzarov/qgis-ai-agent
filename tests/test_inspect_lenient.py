import unittest
from unittest.mock import patch

from qgis.core import QgsVectorLayer

from ai_agent.qgis_tools.inspect import aggregates, queries
from ai_agent.qgis_tools.inspect import describe_layer as describe_module
from ai_agent.qgis_tools.inspect import field_values as values_module
from ai_agent.qgis_tools.inspect import query_layer as query_module
from ai_agent.qgis_tools.inspect import sample_features as sample_module
from ai_agent.qgis_tools.inspect import select_features as select_module
from ai_agent.qgis_tools.inspect.describe_layer import DescribeLayerTool
from ai_agent.qgis_tools.inspect.field_values import GetFieldValuesTool
from ai_agent.qgis_tools.inspect.query_layer import QueryLayerTool
from ai_agent.qgis_tools.inspect.sample_features import SampleFeaturesTool
from ai_agent.qgis_tools.inspect.select_features import SelectFeaturesTool
from ai_agent.qgis_tools.registry import validate_tool_arguments

READ_MODULES = (describe_module, values_module, query_module, sample_module, select_module)


class Field:
    def __init__(self, name):
        self._name = name

    def name(self):
        return self._name


class Fields:
    def __init__(self, names):
        self._names = list(names)

    def names(self):
        return list(self._names)

    def lookupField(self, wanted):
        lowered = [name.lower() for name in self._names]
        return lowered.index(wanted.lower()) if wanted.lower() in lowered else -1

    def at(self, index):
        return Field(self._names[index])


class Layer(QgsVectorLayer):
    def __init__(self, matched=0):
        self._fields = Fields(["name", "type"])
        self._matched = matched
        self._selected = []
        self.expressions = []

    def name(self):
        return "Cities"

    def id(self):
        return "cities_id"

    def fields(self):
        return self._fields

    def getFeatures(self, request=None):
        return iter([object()])

    def uniqueValues(self, index, limit):
        return ["town", "city"]

    def selectByExpression(self, expression):
        self.expressions.append(expression)
        self._selected = list(range(self._matched))

    def selectByIds(self, ids):
        self._selected = list(ids)

    def selectedFeatureCount(self):
        return len(self._selected)

    def selectedFeatureIds(self):
        return list(self._selected)


class Context:
    def setFeature(self, feature):
        pass


class FailingExpression:
    def __init__(self, text):
        self.text = text

    def prepare(self, context):
        return True

    def evaluate(self, context):
        return None

    def hasEvalError(self):
        return "broken" in self.text

    def evalErrorString(self):
        return "Cannot convert 'Berlin' to int."


class ReadToolCase(unittest.TestCase):
    def setUp(self):
        self.layer = Layer()
        self.references = []
        patches = [patch.object(module, "find_layer_by_name", self._find) for module in READ_MODULES]
        patches += [
            patch.object(select_module, "compile_expression", lambda text, label, layer=None: None),
            patch.object(queries, "QgsExpression", FailingExpression),
            patch.object(queries, "build_context", lambda layer: Context()),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _find(self, reference):
        self.references.append(reference)
        return self.layer


class LayerIdTest(ReadToolCase):
    def test_the_id_the_ambiguity_error_asks_for_finds_the_layer(self):
        self.layer = None
        for tool in (DescribeLayerTool, GetFieldValuesTool, QueryLayerTool, SampleFeaturesTool, SelectFeaturesTool):
            self.references.clear()
            with self.subTest(tool=tool.name), self.assertRaises(AttributeError):
                tool().execute({"layer_id": "cities_id", "field_name": "name", "filter": "1"})
            self.assertEqual(self.references, ["cities_id"])


class SelectFeaturesTest(ReadToolCase):
    def test_the_filter_is_read_under_the_name_qgis_gives_it(self):
        self.layer._matched = 2
        params = {"layer_name": "Cities", "expression": "type = 'city'", "zoom": False}
        validate_tool_arguments("select_features", params)
        result = SelectFeaturesTool().execute(params)
        self.assertEqual(result["selected"], 2)
        self.assertEqual(self.layer.expressions, ["type = 'city'"])

    def test_a_filter_that_cannot_be_evaluated_is_not_an_empty_match(self):
        self.layer._selected = [7]
        with self.assertRaisesRegex(ValueError, "Could not evaluate.*Cannot convert 'Berlin' to int. The expression"):
            SelectFeaturesTool().execute({"layer_name": "Cities", "filter": "broken"})
        self.assertEqual(self.layer.selectedFeatureIds(), [7])

    def test_a_filter_that_matches_nothing_keeps_its_note(self):
        result = SelectFeaturesTool().execute({"layer_name": "Cities", "filter": "name = 'Nowhere'"})
        self.assertIn("Nothing matches", result["note"])


class QueryLayerTest(ReadToolCase):
    def setUp(self):
        super().setUp()
        self.aggregates = []
        patches = (
            patch.object(query_module, "build_context", lambda layer: Context()),
            patch.object(query_module, "build_request", lambda text, layer=None: object()),
            patch.object(query_module, "run_aggregate", self._aggregate),
            patch.object(query_module, "run_rows", lambda *args: {"matched": 0, "features": []}),
        )
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _aggregate(self, layer, request, context, params, aggregate, selected=None):
        self.aggregates.append(aggregate)
        return {"aggregate": aggregate, "matched": 3, "value": 3}

    def test_the_names_other_tools_use_for_a_function_are_understood(self):
        tool = QueryLayerTool()
        tool.execute({"layer_name": "Cities", "aggregate": "AVG", "expression": "population"})
        tool.execute({"layer_name": "Cities", "aggregate": "maximum", "expression": "population"})
        self.assertEqual(self.aggregates, ["mean", "max"])

    def test_groups_without_a_function_are_counted(self):
        QueryLayerTool().execute({"layer_name": "Cities", "group_by": "type"})
        self.assertEqual(self.aggregates, ["count"])

    def test_an_unknown_function_names_the_available_ones(self):
        with self.assertRaisesRegex(ValueError, "Unknown aggregate function: 'mode'.*count_distinct"):
            QueryLayerTool().execute({"layer_name": "Cities", "aggregate": "mode"})

    def test_a_filter_that_cannot_be_evaluated_is_not_zero_rows(self):
        with self.assertRaisesRegex(ValueError, "Could not evaluate the expression in 'filter'"):
            QueryLayerTool().execute({"layer_name": "Cities", "filter": "broken"})
        self.assertEqual(QueryLayerTool().execute({"layer_name": "Cities", "filter": "name = 'x'"})["matched"], 0)


class AggregateTest(unittest.TestCase):
    def test_a_count_of_a_star_counts_the_features(self):
        with patch.object(queries, "_native_aggregate", lambda layer, context, params, aggregate, text, fids: text):
            self.assertEqual(queries.run_aggregate(None, None, None, {"expression": " * "}, "count"), "")

    def test_a_function_without_its_expression_is_refused_instead_of_answering_null(self):
        with self.assertRaisesRegex(ValueError, "aggregate=sum needs a value in the expression parameter"):
            queries.run_aggregate(None, None, None, {}, "sum")

    def test_an_alias_computes_as_its_function(self):
        self.assertEqual(aggregates.compute("average", [1, 3], 2), 2)
        self.assertEqual(aggregates.canonical("", required=False), "")
        self.assertEqual((aggregates.canonical("Total"), aggregates.canonical("COUNT(*)")), ("sum", "count"))
        with self.assertRaisesRegex(ValueError, "Unknown aggregate function"):
            aggregates.compute("", [1], 1)


class FieldValuesTest(ReadToolCase):
    def test_a_field_is_found_quoted_and_in_any_letter_case(self):
        for written in ("Type", '"type"', " TYPE "):
            with self.subTest(written=written):
                result = GetFieldValuesTool().execute({"layer_name": "Cities", "field_name": written})
                self.assertEqual(result["field_name"], "type")
                self.assertEqual(result["unique_values"], ["city", "town"])

    def test_a_missing_or_unknown_field_lists_the_real_ones(self):
        with self.assertRaisesRegex(ValueError, "field_name is required.*name"):
            GetFieldValuesTool().execute({"layer_name": "Cities"})
        with self.assertRaisesRegex(ValueError, "Field not found: 'kind'"):
            GetFieldValuesTool().execute({"layer_name": "Cities", "field_name": "kind"})


if __name__ == "__main__":
    unittest.main()
