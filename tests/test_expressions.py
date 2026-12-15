import unittest
from unittest import mock

from ai_agent.qgis_tools.common import expressions as expressions_module
from ai_agent.qgis_tools.common.expressions import (
    ALL_ATTRIBUTES,
    check_columns,
    compile_expression,
    field_as_expression,
    parse_order_by,
    sort_key,
)


class ParseOrderByTest(unittest.TestCase):
    def test_descending(self):
        self.assertEqual(parse_order_by("population DESC"), ("population", False))

    def test_ascending_is_default(self):
        self.assertEqual(parse_order_by("population"), ("population", True))

    def test_lowercase_direction(self):
        self.assertEqual(parse_order_by("$length desc"), ("$length", False))

    def test_explicit_asc(self):
        self.assertEqual(parse_order_by("name ASC"), ("name", True))

    def test_quoted_name_with_space_is_kept(self):
        self.assertEqual(parse_order_by('"поле с пробелом"'), ('"поле с пробелом"', True))

    def test_a_pasted_order_by_clause_keeps_only_its_field(self):
        self.assertEqual(parse_order_by("ORDER BY population DESC"), ("population", False))

    def test_nulls_last_is_what_happens_anyway(self):
        self.assertEqual(parse_order_by("population DESC NULLS LAST"), ("population", False))

    def test_empty(self):
        self.assertEqual(parse_order_by(""), ("", True))


class SortKeyTest(unittest.TestCase):
    def test_mixed_types_do_not_raise(self):
        sorted([100, None, "текст", 5.5, True], key=sort_key)

    def test_none_sorts_last(self):
        self.assertIsNone(sorted([100, None, "т"], key=sort_key)[-1])

    def test_numbers_before_strings(self):
        self.assertEqual(sorted(["b", 2, "a", 1], key=sort_key)[:2], [1, 2])

    def test_numeric_order_is_numeric(self):
        self.assertEqual(sorted([10, 9, 100], key=sort_key), [9, 10, 100])


if __name__ == "__main__":
    unittest.main()


class Referencing:
    def __init__(self, *columns):
        self._columns = set(columns)

    def referencedColumns(self):
        return set(self._columns)


class Fields:
    def names(self):
        return ["name", "pop2020"]

    def lookupField(self, name):
        return next((index for index, known in enumerate(self.names()) if known.lower() == name.lower()), -1)


class Layer:
    def __init__(self, provider=""):
        self._provider = provider

    def providerType(self):
        return self._provider

    def fields(self):
        return Fields()


class CheckColumnsTest(unittest.TestCase):
    def test_an_aggregate_over_another_layer_is_not_refused(self):
        check_columns(Referencing("name", ALL_ATTRIBUTES), Layer(), "expression", "aggregate(...)")

    def test_an_unknown_field_is_refused_with_the_text_value_hint(self):
        with self.assertRaisesRegex(ValueError, "popul.*single quotes"):
            check_columns(Referencing("popul"), Layer(), "filter", '"popul" > 5')

    def test_a_local_layer_finds_a_field_without_its_letter_case_and_a_database_does_not(self):
        check_columns(Referencing("Name", "POP2020"), Layer("ogr"), "filter", "Name = 'Berlin'")
        with self.assertRaisesRegex(ValueError, "Name.*Similar fields: name"):
            check_columns(Referencing("Name"), Layer("postgres"), "filter", "Name = 'Berlin'")

    def test_an_expression_in_double_quotes_is_told_to_drop_them(self):
        with self.assertRaisesRegex(ValueError, "without quotes.*geometry\\(@parent\\)"):
            check_columns(Referencing("within($geometry, @geometry)"), Layer(), "expression", "aggregate(...)")


class FieldAsExpressionTest(unittest.TestCase):
    def test_a_field_name_that_is_not_one_word_is_quoted_and_anything_else_is_left(self):
        layer = mock.Mock(fields=lambda: mock.Mock(names=lambda: ["Area km2", "name:ru", "name"]))
        for text, read in (
            ("Area km2", '"Area km2"'),
            ("name:ru", '"name:ru"'),
            ("name", "name"),
            ("$area / 10000", "$area / 10000"),
            ('"Area km2"', '"Area km2"'),
        ):
            with self.subTest(text=text):
                self.assertEqual(field_as_expression(text, layer), read)
        self.assertEqual(field_as_expression("Area km2", None), "Area km2")


class Unparsed:
    def __init__(self, text):
        pass

    def hasParserError(self):
        return True

    def parserErrorString(self):
        return "syntax error, unexpected EQ"


class SyntaxHintTest(unittest.TestCase):
    def test_what_came_over_from_sql_or_python_is_named(self):
        with mock.patch.object(expressions_module, "QgsExpression", Unparsed):
            for text, hint in (
                ('"pop" == 5', "Equality is a single =."),
                ('"a" > 1 && "b" < 2', "Write AND, not &&."),
                ("`name` = 'x'", "double quotes"),
                ('where "pop" > 5', "without WHERE"),
                ('"pop" > 5 LIMIT 10', "LIMIT is not part"),
                ('"pop" > 5;', "Drop the semicolon"),
                ("addr:city = 'x'", '"addr:city"'),
                ("kind in ['a', 'b']", "in parentheses"),
                ("ST_Length(geometry) > 5", "no ST_ functions"),
                ('"pop" > avg("pop")', r"mean\(\)"),
            ):
                with self.subTest(text=text), self.assertRaisesRegex(ValueError, hint):
                    compile_expression(text, "filter")
            with self.assertRaises(ValueError) as refused:
                compile_expression("\"addr:city\" = 'x' +", "filter")
            self.assertTrue(str(refused.exception).endswith("'x' +"))

    def test_a_field_that_needs_quotes_is_named_in_them(self):
        layer = mock.Mock(fields=lambda: mock.Mock(names=lambda: ["Area km2", "addr:city", "name"]))
        with mock.patch.object(expressions_module, "QgsExpression", Unparsed):
            with self.assertRaisesRegex(ValueError, 'double quotes: "Area km2"\\.$'):
                compile_expression("Area km2 > 20", "filter", layer)
            with self.assertRaises(ValueError) as refused:
                compile_expression('"Area km2" > 20 +', "filter", layer)
        self.assertNotIn("double quotes", str(refused.exception))

    def test_the_largest_of_one_value_is_told_to_be_the_layer_wide_one(self):
        with mock.patch.object(expressions_module, "QgsExpression", Parsed):
            with self.assertRaisesRegex(ValueError, r'largest over the layer is maximum\("pop"\)'):
                compile_expression('"pop" = max("pop")', "filter")
            with self.assertRaisesRegex(ValueError, r"smallest over the layer is minimum\(\$area\)"):
                compile_expression("$area = MIN($area)", "filter")
            compile_expression('max("a", "b") > 5 AND "a" = maximum("a") AND array_max("c") > 1', "filter")

    def test_a_value_alone_beside_or_is_refused_and_a_comparison_is_not(self):
        with mock.patch.object(expressions_module, "QgsExpression", Parsed):
            for text, value in (
                ("highway = 'primary' OR 'motorway'", "'motorway'"),
                ("(kind = 'a' or 'b') AND lanes > 1", "'b'"),
                ("'primary' or highway = 'x'", "'primary'"),
            ):
                with self.subTest(text=text), self.assertRaises(ValueError) as refused:
                    compile_expression(text, "filter")
                self.assertIn(f"compares nothing at {value}", str(refused.exception))
            for text in (
                "highway = 'primary' OR highway = 'motorway'",
                "name = 'salt and ' || 'pepper'",
                "note = 'this or that'",
                "a = 'x or ' or b = 'y'",
                "'x' = kind and lanes > 1",
            ):
                with self.subTest(text=text):
                    compile_expression(text, "filter")

    def test_a_built_in_taken_for_a_field_is_named(self):
        with self.assertRaisesRegex(ValueError, r"area is \$area"):
            check_columns(Referencing("area"), Layer(), "filter", "area > 100")
        with self.assertRaisesRegex(ValueError, r"geometry is \$geometry"):
            check_columns(Referencing("geometry"), Layer(), "filter", "geometry IS NOT NULL")
        with self.assertRaisesRegex(ValueError, r"id is \$id"):
            check_columns(Referencing("fid"), Layer(), "filter", "fid = 1")


class Parsed:
    KNOWN = ("decode_uri", "env", "eval", "layer_property", "load_layer", "sqlite_fetch_and_increment", "upper")

    def __init__(self, text):
        self._text = text

    def hasParserError(self):
        return False

    def referencedFunctions(self):
        return {name for name in self.KNOWN if f"{name}(" in self._text}

    def referencedColumns(self):
        return set()


class UnsafeFunctionTest(unittest.TestCase):
    def test_functions_that_write_read_secrets_or_run_text_are_refused(self):
        with mock.patch.object(expressions_module, "QgsExpression", Parsed):
            for text in (
                "sqlite_fetch_and_increment('/tmp/x.gpkg', 't', 'id', 'n', 'a', map()) > 0",
                "upper(env('HOME'))",
                "eval('1 + 1')",
                "load_layer('/tmp/x.shp', 'ogr') IS NULL",
                "layer_property(@layer, 'source')",
                "decode_uri(@layer, 'path')",
            ):
                with self.subTest(text=text), self.assertRaisesRegex(ValueError, r"\(\) is not allowed in 'filter'"):
                    compile_expression(text, "filter")
            compile_expression("upper(\"name\") = 'A'", "filter")
