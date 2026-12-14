import unittest
from unittest.mock import patch

from ai_agent.core.llm.turns import ToolCall
from ai_agent.core.orchestrator.planning import EFFECT_EXTERNAL, EFFECT_NETWORK, destructive_lines, plan_line
from ai_agent.qgis_tools.base import SAFETY_DESTRUCTIVE, SAFETY_WRITE
from ai_agent.qgis_tools.processing.effects import writes_external_data
from ai_agent.qgis_tools.processing.run_processing import RunProcessingTool


class ProcessingEffectsTest(unittest.TestCase):
    def test_source_writes_require_destructive_confirmation_and_external_warning(self):
        for identifier in (
            "native:truncatetable",
            "native:createattributeindex",
            "native:createspatialindex",
            "native:zonalstatistics",
            "native:repairshapefile",
            "native:definecurrentprojection",
            "native:setlayermetadata",
            "native:copylayermetadata",
            "native:openurl",
            "native:uploadgpsdata",
            "native:atlaslayouttoimage",
            "native:atlaslayouttomultiplepdf",
            "native:postgisexecuteandloadsql",
            "native:spatialiteexecutesqlregistered",
            "native:importintospatialiteregistered",
            "gdal:assignprojection",
            "gdal:extractprojection",
            "gdal:overviews",
            "gdal:rasterize_over",
            "gdal:rasterize_over_fixed_value",
        ):
            with self.subTest(identifier=identifier):
                call = ToolCall(
                    "test", "run_processing", {"algorithm_id": identifier, "parameters": {"INPUT": "roads"}}
                )
                self.assertEqual(RunProcessingTool().safety_for(call.arguments), SAFETY_DESTRUCTIVE)
                self.assertTrue(RunProcessingTool().has_external_effect(call.arguments))
                self.assertIn(EFFECT_EXTERNAL, plan_line(call))
                self.assertEqual(len(destructive_lines([call])[0]), 1)

    def test_algorithms_creating_new_layers_remain_regular_writes(self):
        for identifier in (
            "native:buffer",
            "native:deletecolumn",
            "native:renametablefield",
            "gdal:cliprasterbymasklayer",
        ):
            with self.subTest(identifier=identifier):
                params = {"algorithm_id": identifier, "parameters": {"OUTPUT": "TEMPORARY_OUTPUT"}}
                self.assertEqual(RunProcessingTool().safety_for(params), SAFETY_WRITE)
                self.assertFalse(RunProcessingTool().has_external_effect(params))

    def test_aligned_rasters_are_files_written_outside_the_project(self):
        layers = [{"inputFile": "/data/in.tif", "outputFile": "/data/aligned.tif"}]
        params = {"algorithm_id": "native:alignrasters", "parameters": {"LAYERS": layers}}
        self.assertTrue(RunProcessingTool().has_external_effect(params))
        self.assertEqual(RunProcessingTool().safety_for({**params, "overwrite_outputs": True}), SAFETY_DESTRUCTIVE)

    def test_a_new_folder_is_outside_the_project_but_replaces_nothing(self):
        params = {"algorithm_id": "native:createdirectory", "parameters": {"PATH": "/tmp/new"}}
        self.assertEqual(RunProcessingTool().safety_for(params), SAFETY_WRITE)
        self.assertTrue(RunProcessingTool().has_external_effect(params))
        self.assertIn(EFFECT_EXTERNAL, plan_line(ToolCall("dir", "run_processing", params)))

    def test_sql_that_reaches_every_function_needs_its_own_confirmation(self):
        for identifier in ("qgis:executesql", "native:executesql", "gdal:executesql"):
            with self.subTest(identifier=identifier):
                params = {"algorithm_id": identifier, "parameters": {"OUTPUT": "TEMPORARY_OUTPUT"}}
                self.assertEqual(RunProcessingTool().safety_for(params), SAFETY_DESTRUCTIVE)
                self.assertFalse(RunProcessingTool().has_network_access(params))

    def test_unclassified_providers_are_not_assumed_reversible(self):
        for identifier in ("script:buffer", "model:buffer", "custom:buffer", "grass:v.out.postgis"):
            self.assertTrue(writes_external_data(identifier), identifier)

    def test_security_risk_flag_overrides_a_builtin_identifier(self):
        self.assertTrue(writes_external_data("native:buffer", security_risk=True))

    def test_prepare_binds_canonical_id_and_replaces_injected_flags(self):
        class Algorithm:
            @staticmethod
            def id():
                return "native:truncatetable"

        tool = RunProcessingTool()
        with (
            patch.object(tool, "_prepare", return_value=(Algorithm(), {"INPUT": "roads-id"}, "")),
            patch("ai_agent.qgis_tools.processing.run_processing.destination_parameter_names", return_value=[]),
            patch("ai_agent.qgis_tools.processing.run_processing._security_risk", return_value=True),
        ):
            prepared = tool.prepare({"algorithm_id": "alias:truncate", "_algorithm_security_risk": False})
        self.assertEqual(prepared["algorithm_id"], "native:truncatetable")
        self.assertTrue(prepared["_algorithm_security_risk"])
        self.assertEqual(tool.safety_for(prepared), SAFETY_DESTRUCTIVE)


class ProcessingNetworkTest(unittest.TestCase):
    def test_network_algorithms_announce_the_external_service(self):
        for identifier in ("native:batchnominatimgeocoder", "native:downloadvectortiles", "native:fileuploader"):
            with self.subTest(identifier=identifier):
                call = ToolCall("net", "run_processing", {"algorithm_id": identifier, "parameters": {}})
                self.assertTrue(RunProcessingTool().has_network_access(call.arguments))
                self.assertIn(EFFECT_NETWORK, plan_line(call))
        downloads = {"algorithm_id": "native:downloadvectortiles", "parameters": {}}
        self.assertEqual(RunProcessingTool().safety_for(downloads), SAFETY_WRITE)

    def test_algorithms_that_can_send_data_need_their_own_confirmation(self):
        for identifier in (
            "native:filedownloader",
            "native:httprequest",
            "NATIVE:FileDownloader",
            "native:fileuploader",
            "native:batchnominatimgeocoder",
        ):
            with self.subTest(identifier=identifier):
                params = {"algorithm_id": identifier, "parameters": {"URL": "https://example.com", "METHOD": 1}}
                self.assertTrue(RunProcessingTool().has_network_access(params))
                self.assertEqual(RunProcessingTool().safety_for(params), SAFETY_DESTRUCTIVE)

    def test_local_algorithms_do_not_claim_network_access(self):
        self.assertFalse(RunProcessingTool().has_network_access({"algorithm_id": "native:buffer"}))
        self.assertFalse(RunProcessingTool().has_network_access({}))

    def test_detail_lists_every_parameter(self):
        params = {
            "algorithm_id": "native:filedownloader",
            "parameters": {"URL": "https://example.com/upload", "METHOD": 1, "DATA": "secret=1", "OUTPUT": "x"},
        }
        call = ToolCall("net", "run_processing", params)
        _lines, detail = destructive_lines([call])
        for fragment in ("native:filedownloader", "URL = https://example.com/upload", "DATA = secret=1", "OUTPUT = x"):
            self.assertIn(fragment, detail)
        self.assertTrue(RunProcessingTool().detail_call({"parameters": "broken"}))
