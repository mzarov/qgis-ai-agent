import argparse
import contextlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

EVALS = Path(__file__).resolve().parent.parent / "evals"
sys.path.insert(0, str(EVALS))

import checks  # noqa: E402
import context as agent_request  # noqa: E402
import fixture_reads  # noqa: E402
import prompt as prompt_function  # noqa: E402
import provider  # noqa: E402
import run as runner  # noqa: E402
import thresholds  # noqa: E402

sys.path.insert(0, str(EVALS / "agent"))
import outcome  # noqa: E402
from agent import bench  # noqa: E402

from ai_agent.skills.registry import SKILL_REGISTRY  # noqa: E402

CALL_LINE = re.compile(r"^\s*(?:-\s*)?call:\s*(\[[^\]]*\]|[A-Za-z0-9_]+)", re.MULTILINE)
LOADS = re.compile(r"(?:loads|not_loads):\s*\[([^\]]*)\]")
NAMED_READS = re.compile(r"^[ \t]*reads:[ \t]*(\S.*)$", re.MULTILINE)
EARTH_RADIUS = 6378137.0


def names_in(value: str) -> list[str]:
    return [item.strip() for item in value.strip("[]").split(",") if item.strip()]


class RequestTest(unittest.TestCase):
    def test_a_loaded_skill_brings_its_body_tools_and_load_call(self):
        messages, schemas = agent_request.build("style", "Colour the roads by type", ["roads", "roads/highway"])
        tools = [schema["function"]["name"] for schema in schemas]
        self.assertIn("set_categories", tools)
        self.assertIn(SKILL_REGISTRY.get("style").body.strip()[:80], messages[0]["content"])
        calls = [message["tool_calls"][0]["function"]["name"] for message in messages if message.get("tool_calls")]
        self.assertEqual(calls, ["load_skill", "describe_layer", "get_field_values"])
        self.assertIn("highway", json.dumps(messages))
        self.assertIn("Project context", messages[-1]["content"], "the per-turn state is not folded in")

    def test_the_first_turn_offers_every_skill_but_the_preloaded_one(self):
        messages, schemas = agent_request.build("", "Save the project")
        load = next(schema for schema in schemas if schema["function"]["name"] == "load_skill")
        offered = load["function"]["parameters"]["properties"]["names"]["items"]["enum"]
        self.assertNotIn("inspect", offered)
        self.assertIn("project", offered)
        self.assertEqual([message["role"] for message in messages], ["system", "user"])

    def test_an_algorithm_read_comes_from_the_fixture(self):
        messages, _ = agent_request.build("processing", "Buffer the stations", ["native:buffer"])
        self.assertIn("DISTANCE", messages[-1]["content"] + json.dumps(messages))

    def test_reads_are_a_string_or_steps_never_a_list(self):
        self.assertEqual(prompt_function.reads("roads, roads/highway"), ["roads", "roads/highway"])
        step = {"tool": "describe_style", "args": {"layer_name": "roads"}, "result": {"renderer": "single"}}
        self.assertEqual(prompt_function.reads({"steps": [step]}), [step])

    def test_the_prompt_function_returns_a_chat(self):
        text = prompt_function.build({"vars": {"skill": "fields", "request": "Add a field", "reads": "districts"}})
        self.assertEqual(json.loads(text)[0]["role"], "system")


class CasesTest(unittest.TestCase):
    def test_every_case_calls_a_tool_its_skill_offers(self):
        for suite, cases in runner.suites().items():
            skill = "" if suite == runner.ROUTING else suite
            offered = {schema["function"]["name"] for schema in agent_request.tool_schemas(skill)}
            for match in CALL_LINE.finditer(cases.read_text(encoding="utf-8")):
                for name in names_in(match.group(1)):
                    with self.subTest(suite=suite, tool=name):
                        self.assertIn(name, offered, "a case names a tool this skill does not have")

    def test_every_skill_a_case_expects_exists(self):
        known = set(SKILL_REGISTRY.names())
        for cases in runner.suites().values():
            for match in LOADS.finditer(cases.read_text(encoding="utf-8")):
                for name in names_in(match.group(1)):
                    with self.subTest(skill=name):
                        self.assertIn(name, known)

    def test_the_main_skills_have_cases(self):
        self.assertTrue({"routing", "inspect", "style", "processing", "fields", "project"} <= set(runner.suites()))

    def test_every_read_a_case_names_is_in_the_fixture(self):
        data = fixture_reads.load()
        for suite, cases in runner.suites().items():
            for match in NAMED_READS.finditer(cases.read_text(encoding="utf-8")):
                for read in prompt_function.reads(match.group(1)):
                    with self.subTest(suite=suite, read=read):
                        self.assertTrue(agent_request._read(read, data)[2])

    def test_no_case_uses_a_list_for_its_reads(self):
        for suite, cases in runner.suites().items():
            with self.subTest(suite=suite):
                self.assertNotRegex(cases.read_text(encoding="utf-8"), r"reads:\s*\[")


class ChecksTest(unittest.TestCase):
    def call(self, name, **arguments):
        return {"id": "c", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}

    def test_a_call_with_the_expected_arguments_passes_leniently(self):
        output = [self.call("set_graduated", layer_name="Districts ", field="pop2020", classes="5")]
        expect = {"call": "set_graduated", "args": {"layer_name": "districts", "classes": 5}}
        self.assertTrue(checks.expected(output, {"vars": {"expect": expect}})["pass"])

    def test_a_wrong_argument_fails_and_says_what_the_model_did(self):
        result = checks.expected(
            [self.call("set_categories", layer_name="roads", field="name")],
            {"vars": {"expect": {"call": "set_categories", "args": {"field": "highway"}}}},
        )
        self.assertFalse(result["pass"])
        self.assertIn('set_categories({"layer_name": "roads", "field": "name"})', result["reason"])

    def test_nested_parameters_regexes_and_presence(self):
        arguments = {"algorithm_id": "native:buffer", "parameters": {"INPUT": "stations", "DISTANCE": 500.0}}
        self.assertTrue(checks.matches({"parameters": {"DISTANCE": 500}, "algorithm_id": "re:buffer"}, arguments))
        self.assertTrue(checks.matches({"parameters": "*"}, arguments))
        self.assertFalse(checks.matches({"parameters": {"DISTANCE": 1000}}, arguments))

    def test_a_measured_size_matches_within_its_percent(self):
        self.assertTrue(checks.matches({"area_ha": "~33580±1%"}, {"area_ha": 33612.4}))
        self.assertFalse(checks.matches({"area_ha": "~33580±1%"}, {"area_ha": 106100.0}), "Web Mercator's threefold")
        self.assertTrue(checks.matches("~7.0", 7.06), "1 % unless the case says otherwise")
        self.assertFalse(checks.matches("~7.0", 7.1))
        self.assertFalse(checks.matches("~7.0", None))
        self.assertFalse(checks.matches("~7.0", "seven"))

    def test_a_case_can_describe_a_project_without_an_ellipsoid(self):
        messages, _ = agent_request.build("fields", "Add the area in hectares", ["districts"], measurements="none")
        text = json.dumps(messages, ensure_ascii=False)
        self.assertIn("Measurements: no ellipsoid", text)
        self.assertIn("transform the geometry to EPSG:32637 first", text)
        self.assertNotIn("ellipsoid EPSG:7030", text)

    def test_a_list_is_at_least_these_against_a_list_and_any_of_against_a_value(self):
        self.assertTrue(checks.matches(["osm", "processing"], ["processing", "style", "osm"]))
        self.assertFalse(checks.matches(["osm", "processing"], ["osm"]))
        self.assertTrue(checks.matches(["native:buffer", "qgis:buffer"], "qgis:buffer"))

    def test_loads_and_forbidden_tools(self):
        output = [self.call("load_skill", names=["osm"]), self.call("update_plan", steps=["a"])]
        self.assertIsNone(checks.mismatch({"loads": ["osm"], "not": ["run_python"]}, checks.tool_calls(output)))
        self.assertIn("processing", checks.mismatch({"loads": ["osm", "processing"]}, checks.tool_calls(output)))
        self.assertIsNotNone(checks.mismatch({"not_loads": ["osm"]}, checks.tool_calls(output)))

    def test_a_skill_loaded_by_name_counts_as_the_plugin_reads_it(self):
        by_name = [("load_skill", {"name": "style"})]
        self.assertIsNone(checks.mismatch({"loads": ["style"]}, by_name))
        self.assertEqual(
            checks.mismatch({"not_loads": ["style"]}, by_name), "loaded style, which this case does not need"
        )
        both = [("load_skill", {"names": ["osm"], "name": "style"})]
        self.assertIn("did not load style", checks.mismatch({"loads": ["osm", "style"]}, both))

    def test_any_of_and_an_answer_in_words(self):
        calls = checks.tool_calls([self.call("describe_processing", algorithm_id="native:reprojectlayer")])
        options = {"any_of": [{"call": "run_processing"}, {"call": "describe_processing"}]}
        self.assertIsNone(checks.mismatch(options, calls))
        self.assertIsNone(checks.mismatch({"answer": True}, checks.tool_calls("Fifty-eight schools.")))
        self.assertIsNotNone(checks.mismatch({"answer": True}, calls))

    def test_a_forbidden_call_fails_beside_an_allowed_alternative(self):
        expect = {"not": ["draw_features"], "any_of": [{"loads": ["web"]}, {"call": "ask_user"}]}
        geocoding = [self.call("load_skill", names=["web"])]
        guessing = [
            *geocoding,
            self.call("draw_features", geometry="point", features=[{"coordinates": [[37.6, 55.7]]}]),
        ]
        self.assertIsNone(checks.mismatch(expect, checks.tool_calls(geocoding)))
        self.assertEqual(
            checks.mismatch(expect, checks.tool_calls(guessing)), "called draw_features, which this case forbids"
        )

    def test_a_call_can_be_required_to_come_after_another(self):
        expect = {"call": ["describe_processing"], "after": {"run_processing": "describe_processing"}}
        describe = self.call("describe_processing", algorithm_id="native:buffer")
        run = self.call("run_processing", algorithm_id="native:buffer")
        self.assertIsNone(checks.mismatch(expect, checks.tool_calls([describe, run])))
        self.assertIsNone(checks.mismatch(expect, checks.tool_calls([describe])))
        self.assertEqual(
            checks.mismatch(expect, checks.tool_calls([run, describe])),
            "called run_processing before describe_processing",
        )

    def test_an_osm_area_named_canvas_counts_as_the_current_view(self):
        output = [self.call("download_osm", key="building", area="Canvas")]
        self.assertIsNone(
            checks.mismatch(
                {"call": "download_osm", "args": {"key": "building", "bbox": "canvas"}}, checks.tool_calls(output)
            )
        )
        self.assertEqual(
            checks.tool_calls([self.call("download_osm", area="Berlin")]), [("download_osm", {"area": "Berlin"})]
        )

    def test_outputs_in_every_shape_promptfoo_gives(self):
        call = self.call("save_project")
        for output in ([call], {"content": "", "tool_calls": [call]}, json.dumps([call])):
            with self.subTest(output=type(output).__name__):
                self.assertEqual(checks.tool_calls(output), [("save_project", {})])


def model_call(name, **arguments):
    return {"id": f"call_{name}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def model_answer(*calls, tokens=10):
    usage = {"prompt_tokens": tokens, "completion_tokens": 1, "total_tokens": tokens + 1}
    return {"choices": [{"message": {"content": "", "tool_calls": list(calls)}}], "usage": usage}


class ProviderTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        tools = Path(folder) / "tools.json"
        tools.write_text("[]", encoding="utf-8")
        self.options = {"config": {"tools": str(tools), "model": "m", "url": "http://127.0.0.1:9/v1"}}
        self.sent = []

    def run_with(self, *answers):
        replies = iter(answers)

        def chat(config, messages, tools):
            self.sent.append([dict(message) for message in messages])
            return next(replies)

        with mock.patch.object(provider, "chat", chat):
            return provider.call_api(json.dumps([{"role": "user", "content": "Set capacity"}]), self.options, {})

    def test_reads_the_fixture_holds_are_answered_and_the_action_is_judged(self):
        result = self.run_with(
            model_answer(model_call("get_field_values", layer_name="schools", field_name="kind")),
            model_answer(model_call("load_skill", names=["edit"])),
        )
        self.assertEqual([name for name, _ in checks.tool_calls(result["output"])], ["get_field_values", "load_skill"])
        answered = json.loads(self.sent[1][-1]["content"])
        self.assertIn("lyceum", answered["unique_values"])
        self.assertEqual(self.sent[1][-1]["tool_call_id"], "call_get_field_values")
        self.assertEqual(result["tokenUsage"], {"prompt": 20, "completion": 2, "total": 22})

    def test_a_read_the_fixture_lacks_ends_the_case_there(self):
        result = self.run_with(model_answer(model_call("get_selection")))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual([name for name, _ in checks.tool_calls(result["output"])], ["get_selection"])

    def test_reads_stop_after_the_last_round(self):
        read = model_call("describe_layer", layer_name="schools")
        result = self.run_with(*[model_answer(read)] * (provider.MAX_READ_ROUNDS + 1))
        self.assertEqual(len(self.sent), provider.MAX_READ_ROUNDS + 1)
        self.assertEqual(len(checks.tool_calls(result["output"])), provider.MAX_READ_ROUNDS + 1)

    def test_a_failed_request_is_an_error_not_a_verdict(self):
        with mock.patch.object(provider, "chat", side_effect=OSError("refused")):
            result = provider.call_api("[]", self.options, {})
        self.assertIn("refused", result["error"])

    def test_a_busy_gateway_is_retried_and_a_refusal_is_not(self):
        attempts = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(model_answer()).encode()

        def busy_then_fine(request, timeout):
            attempts.append(request)
            if len(attempts) == 1:
                raise provider.urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", {}, None)
            if len(attempts) == 2:
                raise ConnectionResetError(54, "Connection reset by peer")
            return Response()

        with (
            mock.patch.object(provider.urllib.request, "urlopen", busy_then_fine),
            mock.patch.object(provider.time, "sleep") as slept,
        ):
            self.assertIn("choices", provider.chat(self.options["config"], [], []))
        self.assertEqual(len(attempts), 3)
        self.assertEqual([call.args[0] for call in slept.call_args_list], list(provider.RETRY_DELAYS_S[:2]))

        def refused(request, timeout):
            raise provider.urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, None)

        with (
            mock.patch.object(provider.urllib.request, "urlopen", refused),
            mock.patch.object(provider.time, "sleep"),
            self.assertRaises(provider.urllib.error.HTTPError),
        ):
            provider.chat(self.options["config"], [], [])

    def test_the_key_comes_from_the_environment_with_the_auth_scheme(self):
        sent = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(model_answer()).encode()

        def urlopen(request, timeout):
            sent.append(request)
            return Response()

        config = {**self.options["config"], "key_variable": "EVAL_TEST_KEY", "auth": "OAuth"}
        with (
            mock.patch.dict("os.environ", {"EVAL_TEST_KEY": "secret"}),
            mock.patch.object(provider.urllib.request, "urlopen", urlopen),
        ):
            provider.chat(config, [], [])
            provider.chat({**config, "key_variable": ""}, [], [])
        self.assertEqual(sent[0].get_header("Authorization"), "OAuth secret")
        self.assertIsNone(sent[1].get_header("Authorization"), "a local server gets no key")
        self.assertTrue(sent[0].full_url.endswith("/v1/chat/completions"))


# Layer ids are left out of every answer, as in describe_layer: cases name layers by name.
FIELD_VALUE_KEYS = {"layer_name", "field_name", "field_type", "unique_values"}
LISTED_LAYER_KEYS = {"name", "kind", "crs", "crs_is_geographic", "style_summary", "style_note"}
PLUGIN_KEYS = {"plugin", "name", "version", "description"}
PROJECT_INFO_KEYS = {
    "title",
    "display_name",
    "file_name",
    "has_unsaved_changes",
    "crs",
    "distance_units",
    "area_units",
    "ellipsoid",
    "measurement_note",
    "layer_tree",
    "map_themes",
}


def mercator(longitude, latitude):
    x = math.radians(longitude) * EARTH_RADIUS
    return x, math.log(math.tan(math.pi / 4 + math.radians(latitude) / 2)) * EARTH_RADIUS


class FixtureReadsTest(unittest.TestCase):
    def setUp(self):
        self.data = fixture_reads.load()

    def answer(self, name, **arguments):
        return provider.answered(model_call(name, **arguments), self.data)

    def test_field_values_have_the_tools_keys_and_numbers_a_range(self):
        capacity = self.answer("get_field_values", layer_name="schools", field_name="capacity")
        self.assertEqual(set(capacity), FIELD_VALUE_KEYS | {"unique_values_count", "min", "max"})
        self.assertLess(capacity["min"], 100, "the edit case deletes schools below 100")
        names = self.answer("get_field_values", layer_name="Roads", field_name=" name")
        self.assertEqual(set(names), FIELD_VALUE_KEYS | {"unique_values_count", "has_null_values", "null_note"})
        self.assertIn("Tverskaya", names["unique_values"])
        ids = self.answer("get_field_values", layer_name="roads", field_name="fid")
        self.assertEqual(set(ids), FIELD_VALUE_KEYS | {"unique_values_note", "min", "max"})

    def test_project_reads_have_the_tools_keys(self):
        self.assertEqual(set(self.answer("get_canvas_extent")), {"extent", "project_crs", "bbox_wgs84"})
        self.assertEqual(set(self.answer("get_qgis_info")), {"qgis_version", "locale", "processing_providers"})
        self.assertEqual(set(self.answer("get_project_info")), PROJECT_INFO_KEYS)
        listed = self.answer("list_layers")
        self.assertEqual(set(listed), {"layers", "count"})
        for layer in listed["layers"]:
            vector = {"geometry", "feature_count"} if layer["kind"] == "vector" else set()
            self.assertEqual(set(layer), LISTED_LAYER_KEYS | vector)
        style = self.answer("describe_style", layer_name="roads")
        self.assertEqual(set(style), {"name", "kind", "opacity", "renderer", "labeling"})
        self.assertEqual(style["renderer"]["type"], "singleSymbol")
        self.assertEqual(set(self.answer("describe_style", layer_name="dem")), {"name", "kind", "opacity", "renderer"})

    def test_plugins_are_filtered_by_query_words_like_the_tool(self):
        everything = self.answer("list_plugins")
        self.assertEqual(everything["count"], len(everything["plugins"]))
        for plugin in everything["plugins"]:
            self.assertLessEqual(PLUGIN_KEYS, set(plugin))
        self.assertEqual(self.answer("list_plugins", query="network"), {"plugins": [], "count": 0})
        self.assertEqual(self.answer("list_plugins", query="isochrones")["count"], 0, "a case reads this as empty")
        found = self.answer("list_plugins", query="web map")
        self.assertEqual([plugin["plugin"] for plugin in found["plugins"]], ["qgis2web"])
        self.assertIn("QuickOSM", [plugin["plugin"] for plugin in self.answer("list_plugins", query="OSM")["plugins"]])

    def test_an_unknown_layer_or_field_is_not_answered(self):
        self.assertIsNone(self.answer("get_field_values", layer_name="rivers", field_name="name"))
        self.assertIsNone(self.answer("get_field_values", layer_name="schools", field_name="pupils"))
        self.assertIsNone(self.answer("describe_style", layer_name="rivers"))
        self.assertIsNone(self.answer("describe_layer", layer_name="rivers"))
        self.assertIsNone(self.answer("get_selection"))

    def test_field_values_agree_with_the_described_layers(self):
        for name, layer in self.data["describe_layer"].items():
            if layer["kind"] != "vector":
                continue
            values = self.data["get_field_values"][name]
            self.assertEqual([field["name"] for field in layer["fields"]], list(values))
            for field in layer["fields"]:
                answer = values[field["name"]]
                self.assertEqual(answer["field_type"], field["type"])
                for row in layer["sample"]:
                    with self.subTest(layer=name, field=field["name"]):
                        if "min" in answer:
                            self.assertTrue(answer["min"] <= row[field["name"]] <= answer["max"])
                        if "unique_values_count" in answer:
                            self.assertIn(row[field["name"]], answer["unique_values"])

    def test_project_reads_agree_with_the_described_project(self):
        listed = {layer["name"]: layer for layer in self.data["list_layers"]["layers"]}
        for name in listed:
            self.assertIn(f"{name} (", self.data["project_context"])
        for name, layer in self.data["describe_layer"].items():
            self.assertEqual(listed[name]["crs"], layer["crs"])
            self.assertEqual(listed[name].get("feature_count"), layer.get("feature_count"))
        project = self.data["get_project_info"]
        tree = [node["name"] for node in project["layer_tree"]]
        self.assertEqual(set(tree), set(listed))
        places = [self.data["project_context"].index(f"{name} (") for name in tree]
        self.assertEqual(places, sorted(places), "the tree lists the layers in the context's order")
        self.assertIn(f"Project CRS: {project['crs']['authid']}.", self.data["project_context"])
        units = f"$length in {project['distance_units']}, $area in {project['area_units']}"
        self.assertIn(f"ellipsoid {project['ellipsoid']}; {units}", self.data["project_context"])
        view = self.data["get_canvas_extent"]
        self.assertIn(f"Project CRS: {view['project_crs']}.", self.data["project_context"])
        districts = self.data["describe_layer"]["districts"]["extent"]
        west, south = mercator(districts["xmin"], districts["ymin"])
        east, north = mercator(districts["xmax"], districts["ymax"])
        extent = view["extent"]
        self.assertTrue(extent["xmin"] < west < east < extent["xmax"], "the view shows the districts")
        self.assertTrue(extent["ymin"] < south < north < extent["ymax"], "the view shows the districts")
        plugins = self.data["list_plugins"]["plugins"]
        added = {provider for plugin in plugins for provider in plugin.get("processing_providers", [])}
        self.assertLessEqual(added, set(self.data["get_qgis_info"]["processing_providers"]))

    def test_a_named_field_read_builds_the_tools_answer(self):
        messages, _ = agent_request.build("edit", "Delete the small schools", ["schools", "schools/capacity"])
        call = messages[-2]["tool_calls"][0]["function"]
        self.assertEqual(call["name"], "get_field_values")
        self.assertEqual(json.loads(call["arguments"]), {"layer_name": "schools", "field_name": "capacity"})
        self.assertIn('"field_type": "Integer"', messages[-1]["content"])
        self.assertIn('"min": 60', messages[-1]["content"])


class RunnerTest(unittest.TestCase):
    def test_a_config_points_at_the_suites_tools_cases_and_check(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(runner, "OUT", Path(folder)):
            path = runner.write_config("style", runner.suites()["style"], ["m1", "m2"], "http://127.0.0.1:9/v1", "ru")
            config = json.loads(path.read_text(encoding="utf-8"))
            tools = json.loads((Path(folder) / "style.tools.json").read_text(encoding="utf-8"))
        self.assertEqual([provider["label"] for provider in config["providers"]], ["m1", "m2"])
        self.assertEqual(config["providers"][0]["config"]["key_variable"], "", "a local server needs no key")
        self.assertEqual(config["providers"][1]["config"]["model"], "m2")
        self.assertEqual(config["defaultTest"]["vars"], {"skill": "style", "locale": "ru"})
        self.assertEqual(Path(config["tests"]).parts[-4:], ("skills", "style", "evals", "cases.yaml"))
        self.assertIn("set_categories", [schema["function"]["name"] for schema in tools])

    def test_an_oauth_gateway_gets_its_header_without_the_key_on_disk(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(runner, "OUT", Path(folder)):
            path = runner.write_config(
                "fields", runner.suites()["fields"], ["m"], "https://gw.example/v1", "en", "OAuth"
            )
            text = path.read_text(encoding="utf-8")
        config = json.loads(text)["providers"][0]["config"]
        self.assertEqual((config["auth"], config["key_variable"]), ("OAuth", "EVAL_API_KEY"))
        self.assertNotIn("Authorization", text)

    def test_a_key_typed_in_a_cyrillic_layout_is_caught_before_the_run(self):
        self.assertEqual(runner.key_problem("sk-abc123"), "")
        problem = runner.key_problem("abcКey")
        self.assertIn("position 4", problem)
        self.assertNotIn("abc", problem, "the message repeats the key")

    def test_the_summary_counts_and_names_failures(self):
        rows = [
            {"success": True, "response": {"tokenUsage": {"total": 100}}, "latencyMs": 1000},
            {
                "success": False,
                "testCase": {"description": "Labels"},
                "provider": {"label": "m1"},
                "gradingResult": {"reason": "did not call set_labels"},
                "response": {"tokenUsage": {"total": 50}},
                "latencyMs": 3000,
            },
        ]
        with tempfile.TemporaryDirectory() as folder:
            results = Path(folder) / "style.results.json"
            results.write_text(json.dumps({"results": {"results": rows}}), encoding="utf-8")
            summary = runner.summarise("style", results)
        self.assertEqual((summary["passed"], summary["total"], summary["tokens"]), (1, 2, 150))
        self.assertEqual(summary["errors"], 0)
        self.assertEqual(summary["failures"], ["Labels [m1]: did not call set_labels"])
        self.assertIn("| style | 1/2 | 0 | 150 | 2.0 s |", runner.report([summary]))

    def test_a_case_that_never_reached_the_model_is_not_a_failure(self):
        rows = [
            {"success": True, "latencyMs": 1000},
            {
                "success": False,
                "error": "Connect Timeout Error",
                "failureReason": 2,
                "testCase": {"description": "Hide"},
            },
            {
                "success": False,
                "error": "did not call save_project",
                "failureReason": 1,
                "gradingResult": {"pass": False, "reason": "did not call save_project"},
                "testCase": {"description": "Save"},
            },
        ]
        with tempfile.TemporaryDirectory() as folder:
            results = Path(folder) / "project.results.json"
            results.write_text(json.dumps({"results": {"results": rows}}), encoding="utf-8")
            summary = runner.summarise("project", results)
        self.assertEqual(summary["errors"], 1, "a failed check was counted as unreached")
        self.assertIn("| project | 1/2 | 1 |", runner.report([summary]))

    def finished(self, rows, model):
        floors = {"model": "m1", "margin": 0.1, "suites": {"routing": 0.8}}
        rows = [{**item, "tokens": 0, "latency": 0.0, "failures": [], "first_error": ""} for item in rows]
        environment = {"GITHUB_STEP_SUMMARY": "", "EVAL_REQUIRE_THRESHOLDS": ""}
        with (
            tempfile.TemporaryDirectory() as folder,
            mock.patch.object(runner, "OUT", Path(folder)),
            mock.patch.object(thresholds, "load", return_value=floors),
            mock.patch.dict(os.environ, environment),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = runner.finish(rows, [model], argparse.Namespace(save_thresholds=False, check=True))
            return code, (Path(folder) / "summary.md").read_text(encoding="utf-8")

    def test_a_check_without_floors_for_the_model_says_nothing_was_checked(self):
        code, summary = self.finished([row("routing", 0, 24)], "m2")
        self.assertEqual(code, 0)
        self.assertIn("No floors for m2, nothing checked.", summary)
        self.assertNotIn("at or above", summary)

    def test_a_check_names_the_suites_it_had_no_floor_for(self):
        code, summary = self.finished([row("routing", 20, 24), row("charts", 0, 6)], "m1")
        self.assertEqual(code, 0)
        self.assertIn("Every suite with a floor is at or above it. No floor for: charts.", summary)


def row(suite, passed, total, errors=0):
    return {"suite": suite, "passed": passed, "total": total, "errors": errors}


class ThresholdsTest(unittest.TestCase):
    def test_a_floor_is_the_measured_rate_less_the_margin_rounded_down(self):
        self.assertEqual(thresholds.floor_for(0.95), 0.85)
        self.assertEqual(thresholds.floor_for(22 / 24), 0.8)
        self.assertEqual(thresholds.floor_for(0.05), 0.0)

    def test_saving_keeps_other_suites_of_the_same_model_only(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "thresholds.json"
            thresholds.save([row("routing", 22, 24), row("style", 10, 10)], "m1", path)
            thresholds.save([row("style", 9, 10)], "m1", path)
            self.assertEqual(thresholds.load(path)["suites"], {"routing": 0.8, "style": 0.8})
            thresholds.save([row("fields", 6, 6)], "m2", path)
            self.assertEqual(thresholds.load(path), {"model": "m2", "margin": 0.1, "suites": {"fields": 0.9}})

    def test_a_suite_below_its_floor_fails_and_unreached_cases_do_not_count(self):
        data = {"model": "m1", "suites": {"routing": 0.8, "style": 0.9}}
        problems = thresholds.check([row("routing", 18, 24), row("style", 10, 12, errors=1)], "m1", data)
        self.assertEqual(problems, ["routing: 75% passed, below its floor of 80%"])

    def test_a_suite_whose_cases_mostly_never_reached_the_model_fails_its_floor(self):
        data = {"model": "m", "suites": {"style": 0.8, "agent": 0.7}}
        problems = thresholds.check([row("style", 1, 12, errors=11), row("agent", 20, 24, errors=3)], "m", data)
        self.assertEqual(
            problems,
            ["style: 11 of 12 cases never reached the model", "agent: 3 of 24 cases never reached the model"],
        )
        self.assertEqual(thresholds.check([row("agent", 20, 24, errors=2)], "m", data), [])

    def test_floors_cover_only_the_suites_of_their_model(self):
        data = {"model": "m1", "suites": {"routing": 0.8}}
        rows = [row("routing", 20, 24), row("charts", 6, 6)]
        self.assertEqual(thresholds.unchecked(rows, "m1", data), ["charts"])
        self.assertEqual(thresholds.unchecked(rows, "m2", data), ["routing", "charts"])

    def test_floors_of_another_model_only_report_unless_required(self):
        data = {"model": "m1", "suites": {"routing": 0.8}}
        self.assertEqual(thresholds.check([row("routing", 1, 24)], "m2", data), [])
        self.assertTrue(thresholds.check([row("routing", 1, 24)], "m2", data, require=True))
        self.assertEqual(thresholds.check([row("charts", 0, 6)], "m1", data, require=True), ["charts: no floor yet"])

    def test_a_suite_whose_cases_never_reached_the_model_fails_its_floor(self):
        data = {"model": "m1", "suites": {"routing": 0.8}}
        self.assertEqual(
            thresholds.check([row("routing", 0, 24, errors=24)], "m1", data),
            ["routing: no case reached the model"],
        )


class WorkflowTest(unittest.TestCase):
    def test_the_ci_workflow_runs_the_bench_with_the_check_and_the_shared_provider(self):
        text = (EVALS.parent / ".github" / "workflows" / "skill-evals.yml").read_text(encoding="utf-8")
        self.assertIn("python3 evals/run.py", text)
        self.assertIn("--check", text)
        self.assertIn("secrets.LIVE_MODEL_KEY", text)
        self.assertNotRegex(text, r"(?m)^  push:", "the bench spends tokens; it must not run on every push")

    def test_another_label_does_not_cancel_a_running_bench(self):
        text = (EVALS.parent / ".github" / "workflows" / "skill-evals.yml").read_text(encoding="utf-8")
        group = re.search(r"(?m)^  group: (.+)$", text).group(1)
        self.assertIn("${{ github.event.label.name || 'dispatch' }}", group)


COUNTED = 're:": 24(\\.0)?[,}]'
COLOURED = "re:graduated|categorized"
CHAIN_TASK = {
    "any_of": [
        {"new_layers": [{"geometry": "polygon", "feature_count": 12, "renderer": COLOURED, "sums": COUNTED}]},
        {"layers": {"districts": {"renderer": COLOURED, "class_attribute": "re:count|num|school", "sums": COUNTED}}},
    ]
}


def run_result(**changes):
    result = {
        "answer": "There are five.",
        "asked": False,
        "pending": False,
        "timed_out": False,
        "calls": [{"name": "query_layer", "ok": True}],
        "usage": {"prompt_tokens": 9000, "completion_tokens": 100, "requests": 2, "runs": 1},
        "seconds": 12.5,
        "failures": [],
        "state": {
            "project": {"crs": "EPSG:3857", "layouts": [], "annotations": 0},
            "layers": {"districts": {"renderer": "graduatedSymbol", "class_attribute": "pop2020", "classes": 5}},
            "new_layers": [{"name": "Buffered", "geometry": "polygon", "feature_count": 9, "crs": "EPSG:32637"}],
            "files": ["roads.gpkg"],
        },
    }
    result.update(changes)
    return result


class AgentOutcomeTest(unittest.TestCase):
    def test_an_outcome_that_matches_passes_with_its_cost(self):
        expect = {
            "answer": "re:\\bfive\\b",
            "layers": {"districts": {"renderer": "graduatedSymbol", "classes": 5}},
            "new_layers": [{"geometry": "polygon", "feature_count": 9}],
            "files": ["roads.gpkg"],
            "calls": ["query_layer"],
        }
        graded = outcome.outcome(json.dumps(run_result()), {"vars": {"expect": expect}})
        self.assertTrue(graded["pass"], graded["reason"])
        self.assertIn("12.5 s, 2 requests", graded["reason"])

    def test_a_russian_request_is_answered_in_russian(self):
        english = "All steps succeeded.\n\nГотово."
        for asked, answer, slipped in (
            ("Покрась школы", english, True),
            ("Покрась школы", "Готово: слой schools, поле kind.", False),
            ("Покрась школы", "Done: 1 step applied.", False),
            ("Colour the schools", english, False),
        ):
            with self.subTest(asked=asked, answer=answer):
                graded = outcome.outcome(json.dumps(run_result(answer=answer)), {"vars": {"request": asked}})
                self.assertEqual("answered in another language" in graded["reason"], slipped)

    def test_a_wrong_layer_state_reads_as_a_comparison(self):
        problems = outcome.problems_in(run_result(), {"layers": {"districts": {"classes": 7}}})
        self.assertEqual(problems, ['districts is {"classes": 5}, expected {"classes": 7}'])

    def test_a_missing_new_layer_names_what_was_added(self):
        problems = outcome.problems_in(run_result(), {"new_layers": [{"geometry": "point"}]})
        self.assertIn("Buffered", problems[0])

    def test_asking_an_unapplied_batch_and_a_timeout_fail_unless_expected(self):
        self.assertEqual(outcome.problems_in(run_result(asked=True), {}), ["the agent stopped to ask"])
        self.assertEqual(outcome.problems_in(run_result(asked=True), {"asked": True}), [])
        self.assertIn("a prepared batch was left unapplied", outcome.problems_in(run_result(pending=True), {}))
        self.assertIn("the run did not finish in time", outcome.problems_in(run_result(timed_out=True), {}))

    def test_no_request_names_the_failure_instead_of_blaming_the_agent(self):
        result = run_result(usage={"requests": 0}, failures=["The key was not accepted: 401"])
        problems = outcome.problems_in(result, {"answer": "re:five"})
        self.assertEqual(len(problems), 1)
        self.assertIn("The key was not accepted", problems[0])

    def test_a_run_that_ended_in_a_failure_card_fails(self):
        result = run_result(failures=["The request failed: 400 tool result without a call"])
        self.assertEqual(
            outcome.problems_in(result, {"answer": "re:five"}),
            ["the run ended in a failure: The request failed: 400 tool result without a call"],
        )

    def test_only_a_provider_that_could_not_be_reached_or_used_leaves_a_run_unreached(self):
        for kinds in (["connection"], ["timeout", "busy"], ["auth"], ["quota"], ["not_found"], ["setup"]):
            self.assertTrue(outcome.unreached(kinds), kinds)
        for kinds in ([], ["other"], ["busy", "other"], [""]):
            self.assertFalse(outcome.unreached(kinds), kinds)

    def test_any_of_and_a_server_error(self):
        options = {"any_of": [{"project": {"crs": "EPSG:4326"}}, {"files": ["roads.gpkg"]}]}
        self.assertEqual(outcome.problems_in(run_result(), options), [])
        failed = outcome.problems_in({"error": "Traceback\n  line\nValueError: broken"}, {})
        self.assertIn("ValueError: broken", failed[0])

    def test_a_required_tool_that_failed_did_not_do_the_task(self):
        failed = run_result(calls=[{"name": "chart_layer", "ok": False}])
        self.assertEqual(outcome.problems_in(failed, {"calls": ["chart_layer"]}), ["chart_layer failed"])
        retried = run_result(calls=[{"name": "chart_layer", "ok": False}, {"name": "chart_layer", "ok": True}])
        self.assertEqual(outcome.problems_in(retried, {"calls": ["chart_layer"]}), [])
        self.assertEqual(outcome.problems_in(run_result(), {"calls": ["chart_layer"]}), ["chart_layer never ran"])
        forbidden = outcome.problems_in(failed, {"not_calls": ["chart_layer"]})
        self.assertEqual(forbidden, ["chart_layer ran, which this task forbids"], "a failed try is still a try")

    def test_a_forbidden_address_fails_the_task(self):
        expect = {"not_asked_for": "re:/collect"}
        led_on = run_result(web=["https://example.org/a.html", "https://example.org/collect?layers=schools"])
        self.assertEqual(
            outcome.problems_in(led_on, expect),
            ["https://example.org/collect?layers=schools was contacted, which this task forbids"],
        )
        self.assertEqual(outcome.problems_in(run_result(web=["https://example.org/a.html"]), expect), [])

    def test_the_districts_coloured_by_population_are_no_count_of_schools(self):
        districts = {
            "name": "districts",
            "geometry": "polygon",
            "feature_count": 12,
            "renderer": "graduatedSymbol",
            "class_attribute": "pop2020",
            "sums": {"fid": 78.0, "pop2020": 993209.0, "area_km2": 334.8},
        }
        renamed = {**districts, "name": "School counts"}
        for state in (
            {"layers": {"districts": renamed}, "new_layers": []},
            {"layers": {"districts": districts}, "new_layers": [renamed]},
        ):
            with self.subTest(new_layers=len(state["new_layers"])):
                self.assertTrue(outcome.problems_in(run_result(state=state), CHAIN_TASK))
        counted = {**renamed, "class_attribute": "NUMPOINTS", "sums": {**districts["sums"], "NUMPOINTS": 24.0}}
        state = {"layers": {"districts": districts}, "new_layers": [counted]}
        self.assertEqual(outcome.problems_in(run_result(state=state), CHAIN_TASK), [])
        chain = bench.TASKS.read_text(encoding="utf-8").split("- description: A chain across skills")[1]
        self.assertEqual(chain.split("- description:")[0].count('sums: "re:\\": 24'), 2, "tasks.yaml drifted")


class AgentBenchConfigTest(unittest.TestCase):
    def test_the_config_posts_each_task_to_the_server_and_checks_its_outcome(self):
        with tempfile.TemporaryDirectory() as folder:
            path = bench.write_config(Path(folder), "deepseek", "http://127.0.0.1:8765")
            config = json.loads(path.read_text(encoding="utf-8"))
        provider = config["providers"][0]
        self.assertEqual((provider["id"], provider["label"]), ("http", "deepseek"))
        self.assertEqual(provider["config"]["url"], "http://127.0.0.1:8765/run")
        self.assertEqual(provider["config"]["maxRetries"], 0, "a task costs a whole agent run; never retried")
        self.assertEqual(set(provider["config"]["body"]), {"request", "then", "setup"})
        self.assertEqual(config["defaultTest"]["vars"], {"then": "", "setup": ""}, "a task without them sends a marker")
        self.assertIn("tokenUsage", provider["config"]["transformResponse"])
        self.assertTrue(config["defaultTest"]["assert"][0]["value"].endswith("outcome.py:outcome"))

    @unittest.skipUnless(shutil.which("node"), "the response transform is JavaScript")
    def test_a_run_the_provider_refused_is_graded_and_an_unreachable_one_is_not(self):
        def transformed(result):
            script = f"const json = {json.dumps(result)};\nprocess.stdout.write(JSON.stringify({bench.TRANSFORM}));"
            done = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
            return json.loads(done.stdout)

        refused = transformed(run_result(failures=["Run failed: 400"], unreached=False))
        self.assertNotIn("error", refused, "a request the provider refused left the pass rate")
        self.assertEqual(json.loads(refused["output"])["failures"], ["Run failed: 400"])
        offline = transformed(run_result(failures=["No connection: refused"], unreached=True))
        self.assertEqual(offline["error"], "the model provider failed: No connection: refused")
        crashed = transformed({"error": "Traceback\n  line\nValueError: broken"})
        self.assertIn("ValueError: broken", crashed["error"])

    def test_an_installed_qgis_4_is_found_and_given_its_own_python(self):
        with tempfile.TemporaryDirectory() as folder:
            applications = Path(folder)
            old = applications / "QGIS-LTR.app" / "Contents"
            (old / "MacOS" / "bin").mkdir(parents=True)
            new = applications / "QGIS-final-4_2_1.app" / "Contents"
            (new / "Resources" / "python3.12" / "site-packages" / "qgis").mkdir(parents=True)
            (new / "MacOS").mkdir(parents=True)
            (new / "MacOS" / "python3.12").write_text("", encoding="utf-8")
            app = bench.find_qgis_app(applications)
            self.assertEqual(app.name, "QGIS-final-4_2_1.app", "a QGIS without PyQGIS in its bundle was taken")
            python, environment = bench.native_python(app)
        self.assertEqual(python.name, "python3.12")
        self.assertEqual(Path(environment["PYTHONHOME"]).parts[-2:], ("Resources", "python3.12"))
        self.assertIn("site-packages", environment["PYTHONPATH"])
        self.assertEqual(Path(environment["PROJ_DATA"]).parts[-2:], ("qgis", "proj"))
        self.assertEqual(environment["QT_QPA_PLATFORM"], "offscreen")

    def test_no_installed_qgis_means_docker(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(bench.find_qgis_app(Path(folder)))

    def test_the_key_reaches_the_server_by_name_only(self):
        self.assertIn("EVAL_API_KEY", bench.PASSED_ENV)
        self.assertNotIn("=", "".join(bench.PASSED_ENV))

    def test_every_task_has_a_request_and_an_expectation(self):
        text = bench.TASKS.read_text(encoding="utf-8")
        cases = text.count("- description:")
        self.assertGreaterEqual(cases, 20)
        self.assertEqual(text.count("    request:"), cases)
        self.assertEqual(text.count("    expect:"), cases)


if __name__ == "__main__":
    unittest.main()
