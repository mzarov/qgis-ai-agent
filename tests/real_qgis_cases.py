import json
import math
import os
import pathlib
import re
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from osgeo import gdal, osr
from processing.core.ProcessingConfig import ProcessingConfig
from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCoordinateTransformContext,
    QgsDistanceArea,
    QgsExpression,
    QgsExpressionContext,
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsLayoutItemMapGrid,
    QgsLayoutSize,
    QgsMapRendererSequentialJob,
    QgsMapSettings,
    QgsPointXY,
    QgsPrintLayout,
    QgsProcessingContext,
    QgsProject,
    QgsRasterLayer,
    QgsRasterRange,
    QgsRectangle,
    QgsRenderContext,
    QgsSettings,
    QgsVector3D,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsVectorLayerJoinInfo,
    QgsVectorLayerSimpleLabeling,
    qgsfunction,
)
from qgis.gui import QgsGui, QgsMapCanvas
from qgis.PyQt.QtCore import QCoreApplication, QDate, QDateTime, QEvent, QEventLoop, QMetaType, QSize, QTime, QTimer
from qgis.PyQt.QtGui import QColor, QImage, QPainter
from qgis.PyQt.QtWidgets import QMainWindow
from view3d import give_3d_views

from ai_agent.core.agent.auto_apply import applies_itself
from ai_agent.core.agent.batch import WriteBatch
from ai_agent.core.agent.executor import ToolExecutor
from ai_agent.core.agent.loop import AgentLoop
from ai_agent.core.context.project import measurement_line
from ai_agent.core.llm.turns import ToolCall
from ai_agent.i18n import tr_n
from ai_agent.plugin import QgisAiAgentPlugin
from ai_agent.qgis_tools.base import SAFETY_DESTRUCTIVE
from ai_agent.qgis_tools.charts import chart_layer
from ai_agent.qgis_tools.common.background import STOPPED, InTask
from ai_agent.qgis_tools.common.colors import parse_color
from ai_agent.qgis_tools.common.editing import edit_session
from ai_agent.qgis_tools.common.expressions import build_context
from ai_agent.qgis_tools.common.layers import suggest_metric_crs
from ai_agent.qgis_tools.draw.draw_features import DrawFeaturesTool
from ai_agent.qgis_tools.inspect import canvas_extent
from ai_agent.qgis_tools.processing import model_builder
from ai_agent.qgis_tools.processing.run_processing import RunProcessingTool
from ai_agent.qgis_tools.project import scratch_copies
from ai_agent.qgis_tools.project.snapshots import take_snapshot
from ai_agent.qgis_tools.python.sandbox import run_snippet
from ai_agent.qgis_tools.quality import scan as quality_scan
from ai_agent.qgis_tools.registry import get_tool_by_name
from ai_agent.ui.dock_widget import AgentDockWidget

BACKGROUND_WAIT_S = 120
WORK_ENDED_S = 1.0
MANY_POINTS = 20000
MODEL_NAME = "Buffer in UTM"
MODELS_FOLDER_SETTING = "MODELS_FOLDER"
MODELS_FOLDER_KEY = "Processing/Configuration/MODELS_FOLDER"
MOSCOW_POINTS = ("POINT (37.6 55.75)", "POINT (37.7 55.8)")
CUSTOM_WEST = "PROJ:+proj=tmerc +lat_0=0 +lon_0=30 +k=1 +x_0=500000 +y_0=0 +ellps=WGS84 +units=m +no_defs"
CUSTOM_EAST = "PROJ:+proj=tmerc +lat_0=0 +lon_0=33 +k=1 +x_0=500000 +y_0=0 +ellps=WGS84 +units=m +no_defs"
CUSTOM_POINT = (500000.0, 6000000.0)


def _models_setting() -> str:
    if MODELS_FOLDER_SETTING in ProcessingConfig.settings:
        return str(ProcessingConfig.getSetting(MODELS_FOLDER_SETTING) or "")
    return str(QgsSettings().value(MODELS_FOLDER_KEY, "") or "")


def _set_models_setting(folder: str) -> None:
    # QGIS 4.4 registers the setting only with the Processing GUI: headless it lives in QgsSettings alone.
    if MODELS_FOLDER_SETTING in ProcessingConfig.settings:
        ProcessingConfig.setSettingValue(MODELS_FOLDER_SETTING, folder)
    else:
        QgsSettings().setValue(MODELS_FOLDER_KEY, folder)


# QGIS built with assertions (the nightly image) aborts when a Processing task is cancelled before it ran.
cancels_an_unstarted_algorithm = unittest.skipIf(
    os.environ.get("QGIS_ASSERTS"), "QGIS asserts on a Processing task cancelled before it ran"
)


class GisWorkflowsTest(unittest.TestCase):
    def setUp(self):
        # Windows: QGIS keeps a GeoPackage open in its connection pool for a while after the layer is gone.
        self.temporary = tempfile.TemporaryDirectory(prefix="ai-agent-workflow-", ignore_cleanup_errors=True)
        self.addCleanup(self.temporary.cleanup)
        self.root = pathlib.Path(self.temporary.name)
        self.project = QgsProject.instance()
        self.project.clear()
        self.layer = self._layer("points")

    def tearDown(self):
        self.project.clear()

    def _layer(self, name):
        layer = QgsVectorLayer("Point?crs=EPSG:3857&field=name:string&field=count:integer", name, "memory")
        self.assertTrue(layer.isValid())
        features = []
        for index, x in enumerate((0, 100)):
            feature = QgsFeature(layer.fields())
            feature.setGeometry(QgsGeometry.fromWkt(f"POINT ({x} 0)"))
            feature.setAttributes([f"point-{index}", index])
            features.append(feature)
        success, _ = layer.dataProvider().addFeatures(features)
        self.assertTrue(success)
        layer.updateExtents()
        self.project.addMapLayer(layer)
        return layer

    def _applied(self, batch, progress=None):
        ended = []
        batch.apply(lambda call: None, lambda call, result: None, done=ended.append, on_progress=progress)
        deadline = time.monotonic() + BACKGROUND_WAIT_S
        while not ended and time.monotonic() < deadline:
            QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
            time.sleep(0.005)
        self.assertTrue(ended, "the batch never ended")
        return ended[0]

    def _run(self, tool_name, **arguments):
        batch = WriteBatch(ToolExecutor())
        queued = batch.add(ToolCall("integration", tool_name, arguments))
        results = self._applied(batch)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].ok, results[0].payload)
        return queued, results[0].payload

    def test_an_export_onto_a_layers_own_file_is_refused(self):
        source = self.root / "roads.gpkg"
        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName = "GPKG"
        QgsVectorFileWriter.writeAsVectorFormatV3(self.layer, str(source), QgsCoordinateTransformContext(), options)
        roads = QgsVectorLayer(str(source), "roads", "ogr")
        self.project.addMapLayer(roads)
        batch = WriteBatch(ToolExecutor())
        for overwrite in (False, True):
            with self.subTest(overwrite=overwrite):
                arguments = {"layer_name": "roads", "path": str(source), "overwrite": overwrite}
                with self.assertRaisesRegex(ValueError, "holds the data of layer 'roads'"):
                    batch.add(ToolCall("export", "export_layer", arguments))
        self.assertEqual(roads.featureCount(), 2)

    def test_a_project_in_web_mercator_never_offers_it_for_metres(self):
        schools = QgsVectorLayer("Point?crs=EPSG:4326", "schools", "memory")
        feature = QgsFeature(schools.fields())
        feature.setGeometry(QgsGeometry.fromWkt("POINT (37.62 55.75)"))
        schools.dataProvider().addFeatures([feature])
        schools.updateExtents()
        self.project.removeAllMapLayers()
        self.project.addMapLayer(schools)
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        self.project.setEllipsoid("NONE")
        self.assertEqual(suggest_metric_crs(schools), "EPSG:32637")
        self.assertIn("transform the geometry to EPSG:32637 first", measurement_line(self.project))
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:32637"))
        self.assertEqual(suggest_metric_crs(schools), "EPSG:32637", "a local projected project CRS is kept")
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:2154"))
        self.assertEqual(suggest_metric_crs(schools), "EPSG:32637", "Lambert-93 is for France, not Moscow")

    def test_a_project_crs_is_offered_for_metres_only_inside_its_area_of_use(self):
        self.project.removeAllMapLayers()
        ward = "POLYGON ((139.6 35.6, 139.8 35.6, 139.8 35.8, 139.6 35.8, 139.6 35.6))"
        tokyo = self._memory("Polygon?crs=EPSG:4326", "tokyo wards", [(ward, [])])
        projected = self._memory("Point?crs=EPSG:3857", "tokyo station", [("POINT (15551270 4259000)", [])])
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:32633"))
        self.project.setEllipsoid("NONE")
        self.assertEqual(suggest_metric_crs(tokyo), "EPSG:32654")
        self.assertEqual(suggest_metric_crs(projected), "EPSG:32654")
        self.assertIn("EPSG:32654", measurement_line(self.project))
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:32654"))
        self.assertEqual(suggest_metric_crs(tokyo), "EPSG:32654")
        self.assertIn("EPSG:32654", measurement_line(self.project))

    def test_a_text_note_and_a_marker_land_on_the_map(self):
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        _, note = self._run("add_annotation", kind="text", x=37.6175, y=55.752, text="start here")
        _, marker = self._run("add_annotation", kind="marker", x=37.62, y=55.75)
        items = self.project.mainAnnotationLayer().items()
        self.assertIn(note["id"], items)
        self.assertIn(marker["id"], items)
        text = items[note["id"]]
        self.assertEqual(text.text(), "start here")
        self.assertAlmostEqual(text.point().y(), 7_509_000, delta=5_000, msg="the note is not where Moscow is")

    def test_a_note_reads_back_with_its_place_in_lon_lat(self):
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        queued, note = self._run("add_annotation", kind="text", x=37.6175, y=55.752, text="start here")
        tool = get_tool_by_name("add_annotation")
        self.assertTrue(tool.confirm_applied(queued.arguments, note))
        self.assertFalse(tool.confirm_applied({**queued.arguments, "text": "end here"}, note))
        self.assertFalse(tool.confirm_applied({**queued.arguments, "x": 30.3}, note), "a note in the wrong place")
        listed = get_tool_by_name("list_annotations").execute({})["annotations"]
        place = next((item["lon"], item["lat"]) for item in listed if item["id"] == note["id"])
        self.assertAlmostEqual(place[0], 37.6175, places=5)
        self.assertAlmostEqual(place[1], 55.752, places=5)

    def test_a_note_lands_in_the_annotation_layers_crs_after_a_project_crs_change(self):
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        self._run("add_annotation", kind="text", x=30.3, y=59.9, text="first")
        # A layer holding items keeps its CRS when the project's changes.
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        layer = self.project.mainAnnotationLayer()
        self.assertEqual(layer.crs().authid(), "EPSG:3857")
        queued, marker = self._run("add_annotation", kind="marker", x=37.62, y=55.75)
        centre = layer.items()[marker["id"]].boundingBox().center()
        self.assertAlmostEqual(centre.x(), 4_187_839, delta=10)
        self.assertAlmostEqual(centre.y(), 7_508_808, delta=10)
        tool = get_tool_by_name("add_annotation")
        self.assertTrue(tool.confirm_applied(queued.arguments, marker))
        self.assertFalse(tool.confirm_applied({**queued.arguments, "x": 30.3}, marker))
        listed = get_tool_by_name("list_annotations").execute({})["annotations"]
        place = next((item["lon"], item["lat"]) for item in listed if item["id"] == marker["id"])
        self.assertEqual(place, (37.62, 55.75))

    def test_a_marker_and_a_note_come_in_the_asked_colour(self):
        tool = get_tool_by_name("add_annotation")
        for kind, extra in (("marker", {}), ("text", {"text": "start here"})):
            with self.subTest(kind=kind):
                queued, added = self._run("add_annotation", kind=kind, x=37.62, y=55.75, color="#2040d0", **extra)
                item = self.project.mainAnnotationLayer().items()[added["id"]]
                colour = item.symbol().color() if kind == "marker" else item.format().color()
                self.assertEqual(colour.name(), "#2040d0")
                self.assertTrue(tool.confirm_applied(queued.arguments, added))
                self.assertFalse(tool.confirm_applied({**queued.arguments, "color": "#d02020"}, added))

    def _custom_crs_target(self):
        west, east = QgsCoordinateReferenceSystem(CUSTOM_WEST), QgsCoordinateReferenceSystem(CUSTOM_EAST)
        self.assertTrue(west.isValid() and east.isValid())
        self.assertEqual((west.authid(), east.authid()), ("", ""))
        target = QgsCoordinateTransform(west, east, self.project).transform(QgsPointXY(*CUSTOM_POINT))
        self.assertGreater(abs(target.x() - CUSTOM_POINT[0]), 100_000, "the zones must be far apart")
        return east, target

    def test_a_note_between_two_custom_crss_lands_where_asked(self):
        east, target = self._custom_crs_target()
        self.project.setCrs(east)
        x, y = CUSTOM_POINT
        queued, marker = self._run("add_annotation", kind="marker", x=x, y=y, crs=CUSTOM_WEST)
        centre = self.project.mainAnnotationLayer().items()[marker["id"]].boundingBox().center()
        self.assertAlmostEqual(centre.x(), target.x(), delta=0.01)
        self.assertAlmostEqual(centre.y(), target.y(), delta=0.01)
        self.assertTrue(get_tool_by_name("add_annotation").confirm_applied(queued.arguments, marker))

    def test_drawing_between_two_custom_crss_moves_the_coordinates(self):
        east, target = self._custom_crs_target()
        survey = QgsVectorLayer("Point", "survey", "memory")
        survey.setCrs(east)
        self.project.addMapLayer(survey)
        features = [{"coordinates": [list(CUSTOM_POINT)]}]
        self._run("draw_features", layer_name="survey", geometry="point", crs=CUSTOM_WEST, features=features)
        drawn = next(survey.getFeatures()).geometry().asPoint()
        self.assertAlmostEqual(drawn.x(), target.x(), delta=0.01)
        self.assertAlmostEqual(drawn.y(), target.y(), delta=0.01)

    def test_a_graduated_style_brings_its_legend_for_the_feed_only(self):
        batch = WriteBatch(ToolExecutor())
        arguments = {"layer_name": self.layer.name(), "field": "count", "classes": 2}
        batch.add(ToolCall("graduate", "set_graduated", arguments))
        result = self._applied(batch)[0]
        self.assertTrue(result.ok, result.payload)
        self.assertNotIn("visual_for_user", result.payload, "the legend reached the model's payload")
        legend = result.visual
        self.assertEqual((legend["type"], legend["kind"], legend["title"]), ("legend", "ranges", self.layer.name()))
        self.assertEqual(len(legend["items"]), 2)
        ranges = self.layer.renderer().ranges()
        self.assertEqual(legend["items"][0]["color"], ranges[0].symbol().color().name())
        self.assertEqual(legend["items"][-1]["high"], ranges[-1].upperValue())

    def test_a_class_count_other_than_asked_is_said_with_the_result(self):
        _, jenks = self._run("set_graduated", layer_name=self.layer.name(), field="count", classes=5, mode="jenks")
        self.assertLess(jenks["class_count"], 5)
        self.assertIn("mode=equal", jenks["note"])
        _, equal = self._run("set_graduated", layer_name=self.layer.name(), field="count", classes=5, mode="equal")
        self.assertEqual(equal["class_count"], 5)
        self.assertNotIn("note", equal)

    def test_a_one_point_layer_is_framed_with_the_area_around_it(self):
        point = QgsVectorLayer("Point?crs=EPSG:4326", "Red Square", "memory")
        feature = QgsFeature(point.fields())
        feature.setGeometry(QgsGeometry.fromWkt("POINT (37.6208 55.7539)"))
        point.dataProvider().addFeatures([feature])
        point.updateExtents()
        self.project.addMapLayer(point)
        canvas = QgsMapCanvas()
        self.addCleanup(canvas.deleteLater)
        canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        canvas.resize(400, 300)
        canvas.setLayers([point])
        with patch("qgis.utils.iface", SimpleNamespace(mapCanvas=lambda: canvas)):
            result = get_tool_by_name("render_map").execute({"layer_name": "Red Square", "width": 400})
        extent = result["extent"]
        self.assertAlmostEqual(extent["xmax"] - extent["xmin"], 1000, delta=1, msg="500 m either side of the point")
        self.assertTrue(result["image_base64"])

    def test_a_computed_value_is_written_into_a_real_field_on_the_ellipsoid(self):
        cell = QgsVectorLayer("Polygon?crs=EPSG:4326&field=area_ha:double", "cells", "memory")
        feature = QgsFeature(cell.fields())
        ring = "37.45 55.65, 37.53 55.65, 37.53 55.7, 37.45 55.7, 37.45 55.65"
        feature.setGeometry(QgsGeometry.fromWkt(f"POLYGON (({ring}))"))
        cell.dataProvider().addFeatures([feature])
        self.project.addMapLayer(cell)
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        self.project.setEllipsoid("EPSG:7030")
        _, result = self._run("update_attributes", layer_name="cells", expressions={"area_ha": "$area / 10000"})
        self.assertEqual(result["fields"], ["area_ha"])
        self.assertAlmostEqual(next(cell.getFeatures())["area_ha"], 2801.9, delta=1.0)

    def test_a_count_from_another_layer_is_a_virtual_field(self):
        district = QgsVectorLayer("Polygon?crs=EPSG:4326&field=name:string", "districts", "memory")
        feature = QgsFeature(district.fields())
        feature.setGeometry(QgsGeometry.fromWkt("POLYGON ((37 55, 38 55, 38 56, 37 56, 37 55))"))
        district.dataProvider().addFeatures([feature])
        schools = QgsVectorLayer("Point?crs=EPSG:4326", "schools", "memory")
        points = []
        for x in (37.5, 37.6, 39.0):
            point = QgsFeature(schools.fields())
            point.setGeometry(QgsGeometry.fromWkt(f"POINT ({x} 55.5)"))
            points.append(point)
        schools.dataProvider().addFeatures(points)
        self.project.addMapLayers([district, schools])
        expression = "aggregate('schools', 'count', $id, intersects($geometry, geometry(@parent)))"
        self._run("add_field", layer_name="districts", name="schools_n", expression=expression)
        self.assertEqual(next(district.getFeatures())["schools_n"], 2)

    def test_a_parent_outside_aggregate_is_refused_with_a_form_that_works(self):
        self._memory(
            "Polygon?crs=EPSG:4326&field=name:string",
            "areas",
            [("POLYGON ((37 55, 38 55, 38 56, 37 56, 37 55))", ["Arbat"])],
        )
        # Another CRS: a filter that compares raw coordinates would find nothing.
        self._memory("Point?crs=EPSG:3857", "stops", [("POINT (4174443 7473547)", []), ("POINT (0 0)", [])])
        query = get_tool_by_name("query_layer")
        asked = {"layer_name": "stops", "aggregate": "count"}
        lost = "intersects(geometry(@parent), geometry(get_feature('areas', 'name', 'Arbat')))"
        with self.assertRaisesRegex(ValueError, "only inside aggregate"):
            query.execute({**asked, "filter": lost})
        found = query.execute({**asked, "filter": "overlay_within('areas', filter:=\"name\" = 'Arbat')"})
        self.assertEqual(found["value"], 1)

    def test_moving_a_layer_moves_it_in_a_custom_drawing_order_too(self):
        square = "POLYGON ((0 0, 1 0, 1 1, 0 1, 0 0))"
        first = self._memory("Polygon?crs=EPSG:3857", "A", [(square, [])])
        second = self._memory("Polygon?crs=EPSG:3857", "B", [(square, [])])
        root = self.project.layerTreeRoot()
        root.setHasCustomLayerOrder(True)
        root.setCustomLayerOrder([second, self.layer, first])

        def drawn():
            return [layer.name() for layer in root.layerOrder()]

        queued, payload = self._run("reorder_layers", layer_names=["A", "B"])
        self.assertEqual(drawn(), ["A", "B", "points"])
        self.assertTrue(get_tool_by_name("reorder_layers").confirm_applied(queued.arguments, payload))
        root.setCustomLayerOrder([second, self.layer, first])
        self.assertFalse(get_tool_by_name("reorder_layers").confirm_applied(queued.arguments, payload))
        configure = get_tool_by_name("configure_layer")
        for position, expected in ((0, ["points", "B", "A"]), (9, ["B", "A", "points"])):
            with self.subTest(position=position):
                queued, payload = self._run("configure_layer", layer_name="points", properties={"position": position})
                self.assertEqual(drawn(), expected)
                self.assertTrue(configure.confirm_applied(queued.arguments, payload))
        get_tool_by_name("add_basemap").execute({"preset": "osm"})
        self.assertEqual(len(drawn()), 4)
        self.assertNotIn(drawn()[-1], ("A", "B", "points"), "the basemap is not drawn at the bottom")

    def test_showing_a_layer_in_a_hidden_group_shows_the_group_too(self):
        root = self.project.layerTreeRoot()
        group = root.addGroup("Transport")
        node = root.findLayer(self.layer.id())
        group.insertChildNode(0, node.clone())
        root.removeChildNode(node)
        group.setItemVisibilityChecked(False)
        root.findLayer(self.layer.id()).setItemVisibilityChecked(False)
        queued, payload = self._run("configure_layer", layer_name="points", properties={"visible": True})
        self.assertTrue(root.findLayer(self.layer.id()).isVisible())
        self.assertTrue(payload["visible"])
        tool = get_tool_by_name("configure_layer")
        self.assertTrue(tool.confirm_applied(queued.arguments, payload))
        group.setItemVisibilityChecked(False)
        self.assertFalse(tool.confirm_applied(queued.arguments, payload), "a layer in a hidden group is not drawn")

    def test_symbol_changes_are_visible_in_the_actual_renderer(self):
        self._run("set_symbol", layer_name=self.layer.name(), properties={"color": "#123456", "size": 4})
        symbol = self.layer.renderer().symbol()
        self.assertEqual(symbol.color().name(), "#123456")
        self.assertAlmostEqual(symbol.size(), 4)

    def test_edits_and_schema_changes_target_one_of_two_identically_named_layers(self):
        other = self._layer(self.layer.name())
        target = {"layer_name": self.layer.name(), "layer_id": self.layer.id()}
        self._run("update_attributes", **target, values={"count": 42})
        self.assertEqual([feature["count"] for feature in self.layer.getFeatures()], [42, 42])
        self.assertEqual([feature["count"] for feature in other.getFeatures()], [0, 1])
        self.assertFalse(self.layer.isEditable())
        self._run("add_field", **target, name="status", type="text")
        self.assertIn("status", self.layer.fields().names())
        self.assertNotIn("status", other.fields().names())
        self._run("delete_features", **target, filter="\"name\" = 'point-0'")
        self.assertEqual(self.layer.featureCount(), 1)
        self.assertEqual(other.featureCount(), 2)

    def test_refused_mutation_is_not_reported_as_success_and_closes_edit_buffer(self):
        tool = ToolExecutor()
        call = ToolCall("failure", "update_attributes", {"layer_name": self.layer.name(), "values": {"count": 42}})
        with patch.object(self.layer, "changeAttributeValue", return_value=False):
            result = tool.run(call)
        self.assertFalse(result.ok)
        self.assertFalse(self.layer.isEditable())
        self.assertEqual([feature["count"] for feature in self.layer.getFeatures()], [0, 1])

    def test_exception_rolls_back_real_uncommitted_changes(self):
        feature = next(self.layer.getFeatures())
        with self.assertRaisesRegex(ValueError, "interrupted"), edit_session(self.layer, "the test edits"):
            self.assertTrue(self.layer.changeAttributeValue(feature.id(), 1, 99))
            raise ValueError("interrupted")
        self.assertFalse(self.layer.isEditable())
        self.assertEqual(self.layer.getFeature(feature.id())["count"], 0)

    def test_processing_builds_buffer_geometries_without_changing_input(self):
        self._run(
            "run_processing",
            algorithm_id="native:buffer",
            parameters={"INPUT": self.layer.id(), "DISTANCE": 10, "SEGMENTS": 8, "DISSOLVE": False},
            output_name="buffers",
        )
        output = self.project.mapLayersByName("buffers")[0]
        self.assertEqual(output.featureCount(), 2)
        for feature in output.getFeatures():
            self.assertAlmostEqual(feature.geometry().area(), 312.1445, places=3)
            self.assertTrue(feature.geometry().isGeosValid())
        self.assertEqual(self.layer.featureCount(), 2)
        self.assertEqual(next(self.layer.getFeatures()).geometry().asWkt(), "Point (0 0)")

    def test_processing_reads_parameters_the_way_models_write_them(self):
        tool = RunProcessingTool()

        def prepared(algorithm_id, **parameters):
            return tool.prepare({"algorithm_id": algorithm_id, "parameters": parameters})["parameters"]

        calculated = prepared(
            "native:fieldcalculator", input="points", field_name="twice", FIELD_TYPE="float", FORMULA='"count" * 2'
        )
        self.assertEqual((calculated["INPUT"], calculated["FIELD_TYPE"]), (self.layer.id(), 0))
        self.assertEqual(prepared("native:buffer", INPUT={"layer_name": "points"}, DISTANCE="10 m")["DISTANCE"], 10.0)
        self.assertEqual(
            prepared("native:retainfields", INPUT="points", FIELDS="Name, count")["FIELDS"], ["name", "count"]
        )
        self.assertEqual(
            prepared("native:extractbyattribute", INPUT="points", FIELD="count", OPERATOR="==", VALUE="1")["OPERATOR"],
            0,
        )
        for crs in ("EPSG:4326", 4326, "ProjectCrs", "points"):
            with self.subTest(crs=crs):
                prepared("native:reprojectlayer", INPUT="points", TARGET_CRS=crs)
        for crs in ("UTM zone 37N", "EPSG:99999"):
            with self.subTest(crs=crs), self.assertRaisesRegex(ValueError, "is not a coordinate reference system"):
                prepared("native:reprojectlayer", INPUT="points", TARGET_CRS=crs)
        with self.assertRaisesRegex(ValueError, "Similar identifiers: native:fieldcalculator"):
            prepared("native:fieldcalc", INPUT="points")
        merged = {"algorithm_id": "native:mergevectorlayers", "parameters": {"LAYERS": "points, nothing"}}
        with self.assertRaisesRegex(ValueError, "Layer not found: 'nothing' for LAYERS"):
            tool.execute(tool.prepare(merged))

    def test_an_ogr_destination_never_replaces_an_existing_table_unasked(self):
        package = self.root / "precious.gpkg"
        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName = "GPKG"
        options.layerName = "roads"
        QgsVectorFileWriter.writeAsVectorFormatV3(self.layer, str(package), QgsCoordinateTransformContext(), options)
        batch = WriteBatch(ToolExecutor())

        def buffer_into(output, overwrite=False):
            parameters = {"INPUT": self.layer.id(), "DISTANCE": 5, "OUTPUT": output}
            arguments = {"algorithm_id": "native:buffer", "parameters": parameters, "load_output": False}
            return batch.add(ToolCall("ogr", "run_processing", {**arguments, "overwrite_outputs": overwrite}))

        for output in (
            f"ogr:dbname='{package}' table=\"roads\" (geom)",
            f"ogr:dbname='{package}' table=\"ROADS\" (geom)",
            f"ogr://dbname='{package}' table=roads",
            f"ogr:{package}",
        ):
            with self.subTest(output=output), self.assertRaisesRegex(ValueError, "already exists"):
                buffer_into(output)
        replacing = buffer_into(f"ogr:dbname='{package}' table=\"roads\" (geom)", overwrite=True)
        self.assertEqual(RunProcessingTool().safety_for(replacing.arguments), SAFETY_DESTRUCTIVE)
        database = buffer_into('postgres:dbname=\'gis\' table="public"."roads" (geom)')
        self.assertEqual(RunProcessingTool().safety_for(database.arguments), SAFETY_DESTRUCTIVE)
        batch.clear()
        added = buffer_into(f"ogr:dbname='{package}' table=\"zones\" (geom)")
        self.assertEqual(RunProcessingTool().safety_for(added.arguments), "write")
        results = self._applied(batch)
        self.assertTrue(results[0].ok, results[0].payload)
        roads = QgsVectorLayer(f"{package}|layername=roads", "roads", "ogr")
        zones = QgsVectorLayer(f"{package}|layername=zones", "zones", "ogr")
        self.assertEqual(sorted(feature["name"] for feature in roads.getFeatures()), ["point-0", "point-1"])
        self.assertEqual(zones.featureCount(), 2)
        _queued, loaded = self._run("add_layer", source=str(package), name="Zones")
        self.assertEqual((loaded["name"], loaded["geometry"]), ("Zones", "polygon"))
        with self.assertRaisesRegex(ValueError, "holds 2 layers"):
            get_tool_by_name("add_layer").prepare({"source": str(package)})

    def test_a_file_output_takes_the_name_a_later_step_refers_to(self):
        centres = {"INPUT": self.layer.id(), "OUTPUT": str(self.root / "centres.gpkg")}
        zones = {"INPUT": "centres", "DISTANCE": 10, "OUTPUT": str(self.root / "zones.shp")}
        batch = WriteBatch(ToolExecutor())
        for algorithm_id, parameters, name in (
            ("native:centroids", centres, "centres"),
            ("native:buffer", zones, "zones"),
        ):
            batch.add(
                ToolCall(
                    name,
                    "run_processing",
                    {"algorithm_id": algorithm_id, "parameters": parameters, "output_name": name},
                )
            )
        results = self._applied(batch)
        self.assertTrue(all(result.ok for result in results), [result.payload for result in results])
        self.assertEqual([result.payload["result_layer_name"] for result in results], ["centres", "zones"])
        self.assertEqual(self.project.mapLayersByName("centres")[0].source(), centres["OUTPUT"])
        self.assertEqual(self.project.mapLayersByName("zones")[0].featureCount(), 2)

        tool = RunProcessingTool()
        on_main = {
            "algorithm_id": "native:buffer",
            "parameters": {"INPUT": self.layer.id(), "DISTANCE": 10, "OUTPUT": str(self.root / "on_main.gpkg")},
            "output_name": "on the main thread",
        }
        payload = tool.execute(tool.prepare(on_main))
        self.assertEqual(payload["result_layer_name"], "on the main thread")
        self.assertEqual(self.project.mapLayersByName("on the main thread")[0].featureCount(), 2)

    def test_a_result_says_what_the_project_really_got(self):
        def applied(algorithm_id, parameters, **extra):
            batch = WriteBatch(ToolExecutor())
            arguments = {"algorithm_id": algorithm_id, "parameters": parameters, **extra}
            batch.add(ToolCall(algorithm_id, "run_processing", arguments))
            result = self._applied(batch)[0]
            self.assertTrue(result.ok, result.payload)
            return result.payload

        buffer = {"INPUT": self.layer.id(), "DISTANCE": 10}
        unnamed = applied("native:buffer", buffer)
        self.assertTrue(unnamed["loaded_to_project"])
        self.assertEqual(len(self.project.mapLayersByName(unnamed["result_layer_name"])), 1)

        kept_out = applied("native:buffer", {**buffer, "DISTANCE": 20}, load_output=False, output_name="apart")
        self.assertEqual((kept_out["loaded_to_project"], kept_out["result_layer_name"]), (False, ""))
        self.assertEqual(self.project.mapLayersByName("apart"), [])

        split = {"INPUT": self.layer.id(), "FIELD": "name", "FILE_TYPE": 0, "OUTPUT": str(self.root / "by_name")}
        files = applied("native:splitvectorlayer", split)
        self.assertEqual((files["loaded_to_project"], files["result_layer_name"]), (False, ""))
        self.assertEqual(len(files["outputs"]["OUTPUT_LAYERS"]), 2)

    def test_a_long_algorithm_runs_off_the_main_thread_and_reports_progress(self):
        many = QgsVectorLayer("Point?crs=EPSG:3857", "many", "memory")
        features = []
        for index in range(MANY_POINTS):
            feature = QgsFeature(many.fields())
            feature.setGeometry(QgsGeometry.fromWkt(f"POINT ({index * 10} {index % 100 * 10})"))
            features.append(feature)
        many.dataProvider().addFeatures(features)
        self.project.addMapLayer(many)
        ticks = []
        timer = QTimer()
        timer.setInterval(10)
        timer.timeout.connect(lambda: ticks.append(True))
        timer.start()
        progress = []
        batch = WriteBatch(ToolExecutor())
        batch.add(
            ToolCall(
                "buffer",
                "run_processing",
                {"algorithm_id": "native:buffer", "parameters": {"INPUT": "many", "DISTANCE": 5, "SEGMENTS": 32}},
            )
        )
        results = self._applied(batch, lambda percent, done: progress.append(percent))
        timer.stop()
        self.assertTrue(results[0].ok, results[0].payload)
        self.assertTrue(progress, "the algorithm's progress never reached the batch")
        self.assertGreater(len(ticks), 2, "the main thread was blocked while the algorithm ran")
        self.assertEqual(self.project.mapLayersByName("Buffered")[0].featureCount(), MANY_POINTS)

    def test_a_step_stopped_by_an_invalid_geometry_runs_on_a_repaired_copy(self):
        bow_tie = "POLYGON ((0 0, 20 20, 20 0, 0 20, 0 0))"
        zones = QgsVectorLayer("Polygon?crs=EPSG:3857", "zones", "memory")
        feature = QgsFeature(zones.fields())
        feature.setGeometry(QgsGeometry.fromWkt(bow_tie))
        zones.dataProvider().addFeatures([feature])
        spots = QgsVectorLayer("Point?crs=EPSG:3857", "spots", "memory")
        for wkt in ("POINT (2 10)", "POINT (10 2)"):
            spot = QgsFeature(spots.fields())
            spot.setGeometry(QgsGeometry.fromWkt(wkt))
            spots.dataProvider().addFeatures([spot])
        self.project.addMapLayers([zones, spots])
        batch = WriteBatch(ToolExecutor())
        arguments = {
            "algorithm_id": "native:clip",
            "parameters": {"INPUT": "spots", "OVERLAY": "zones"},
            "output_name": "Clipped spots",
        }
        batch.add(ToolCall("clip", "run_processing", arguments))
        result = self._applied(batch)[0]
        self.assertTrue(result.ok, result.payload)
        self.assertIn("ran on a repaired copy", " ".join(result.payload["warnings"]))
        self.assertEqual(self.project.mapLayersByName("Clipped spots")[0].featureCount(), 1)
        self.assertEqual(next(zones.getFeatures()).geometry().asWkt(), QgsGeometry.fromWkt(bow_tie).asWkt())
        self.assertEqual(len(self.project.mapLayers()), 4, "the repaired copy stayed in the project")

    @cancels_an_unstarted_algorithm
    def test_a_background_algorithm_past_the_tool_timeout_is_stopped_with_the_limit_named(self):
        batch = WriteBatch(ToolExecutor())
        arguments = {"algorithm_id": "native:buffer", "parameters": {"INPUT": self.layer.id(), "DISTANCE": 10}}
        batch.add(ToolCall("buffer", "run_processing", arguments))
        with patch("ai_agent.config.limits.tool_seconds", return_value=0):
            results = self._applied(batch)
        self.assertFalse(results[0].ok)
        self.assertIn("0 s tool timeout", results[0].payload["error"])
        self.assertEqual(self.project.mapLayersByName("Buffered"), [])

    @cancels_an_unstarted_algorithm
    def test_stopping_cancels_an_algorithm_working_in_the_background(self):
        batch = WriteBatch(ToolExecutor())
        arguments = {"algorithm_id": "native:buffer", "parameters": {"INPUT": self.layer.id(), "DISTANCE": 10}}
        batch.add(ToolCall("buffer", "run_processing", arguments))
        batch.add(ToolCall("opacity", "set_opacity", {"layer_name": self.layer.name(), "opacity": 0.5}))
        ended = []
        batch.apply(lambda call: None, lambda call, result: None, done=ended.append)
        batch.clear()
        deadline = time.monotonic() + BACKGROUND_WAIT_S
        while not ended and time.monotonic() < deadline:
            QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        self.assertEqual([result.ok for result in ended[0]], [False, False])
        self.assertAlmostEqual(self.layer.opacity(), 1.0, msg="a step after the stopped one ran")

    def test_a_stop_after_a_background_work_ended_keeps_nothing(self):
        worked = threading.Event()
        made, ended = [], []
        work = InTask("answer", lambda feedback: worked.set() or "answer", made.append)
        work.finished.connect(ended.append)
        work.start()
        self.assertTrue(worked.wait(BACKGROUND_WAIT_S), "the work never ran")
        time.sleep(WORK_ENDED_S)
        work.cancel()
        deadline = time.monotonic() + BACKGROUND_WAIT_S
        while not ended and time.monotonic() < deadline:
            QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        self.assertEqual(made, [], "the work's value was used after the stop")
        self.assertEqual([str(outcome) for outcome in ended], [STOPPED])

    def _ended_with(self, work):
        ended = []
        work.finished.connect(ended.append)
        work.start()
        self.assertEqual(ended, [], "finished arrived before start returned")
        deadline = time.monotonic() + BACKGROUND_WAIT_S
        while not ended and time.monotonic() < deadline:
            QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        self.assertEqual(len(ended), 1, "the work never ended")
        return ended[0]

    def test_a_work_runs_off_the_main_thread_and_its_result_is_made_on_it(self):
        threads = {}

        def work(feedback):
            threads["work"] = threading.current_thread() is threading.main_thread()
            return 42

        def complete(value):
            threads["complete"] = threading.current_thread() is threading.main_thread()
            return {"value": value}

        self.assertEqual(self._ended_with(InTask("threads", work, complete)), {"value": 42})
        self.assertEqual(threads, {"work": False, "complete": True})

    def test_a_work_that_raises_ends_with_its_error_and_keeps_nothing(self):
        made = []
        outcome = self._ended_with(InTask("broken", lambda feedback: 1 / 0, made.append))
        self.assertIsInstance(outcome, ZeroDivisionError)
        self.assertEqual(made, [])

    def test_a_result_that_cannot_be_made_is_the_outcome(self):
        def complete(value):
            raise ValueError(f"no features in the {value}")

        outcome = self._ended_with(InTask("empty", lambda feedback: "answer", complete))
        self.assertEqual(str(outcome), "no features in the answer")

    def test_a_work_that_cannot_launch_ends_after_start_returns(self):
        class Unlaunchable(InTask):
            def _launch(self):
                raise RuntimeError("no task manager")

        outcome = self._ended_with(Unlaunchable("never", lambda feedback: None, lambda value: {}))
        self.assertEqual(str(outcome), "no task manager")

    def test_truncate_is_classified_destructive_using_the_real_algorithm(self):
        tool = RunProcessingTool()
        prepared = tool.prepare({"algorithm_id": "native:truncatetable", "parameters": {"INPUT": self.layer.id()}})
        self.assertEqual(tool.safety_for(prepared), SAFETY_DESTRUCTIVE)
        self.assertTrue(tool.has_external_effect(prepared))
        self.assertEqual(self.layer.featureCount(), 2)

    def test_an_algorithm_past_the_tool_timeout_is_cancelled_with_the_limit_named(self):
        tool = RunProcessingTool()
        arguments = {
            "algorithm_id": "native:buffer",
            "parameters": {"INPUT": self.layer.id(), "DISTANCE": 10, "OUTPUT": "memory:"},
            "load_output": False,
        }
        prepared = tool.prepare(arguments)
        with patch("ai_agent.config.limits.tool_seconds", return_value=0), self.assertRaises(TimeoutError) as caught:
            tool.execute(prepared)
        self.assertIn("0 s tool timeout", str(caught.exception))
        _queued, payload = self._run("run_processing", **arguments)
        self.assertEqual(payload["algorithm_id"], "native:buffer", "with the usual limit it runs")

    def _models_folder(self):
        folder = self.root / "models"
        folder.mkdir()
        saved = _models_setting()
        _set_models_setting(str(folder))

        def restore():
            _set_models_setting(saved)
            QgsApplication.processingRegistry().providerById(model_builder.MODEL_PROVIDER_ID).refreshAlgorithms()

        self.addCleanup(restore)
        self.assertEqual(model_builder.models_folder(), str(folder))
        return folder

    def test_search_finds_a_model_again_after_its_provider_refreshes(self):
        self._models_folder()
        self._run(
            "create_processing_model",
            name="auditbufferzz",
            inputs=[{"name": "layer", "type": "vector"}],
            steps=[{"id": "b", "algorithm_id": "native:buffer", "parameters": {"INPUT": {"input": "layer"}}}],
            outputs=[{"name": "Buffered", "step": "b"}],
        )
        search = get_tool_by_name("search_processing")
        self.assertEqual(search.execute({"query": "auditbufferzz"})["algorithms"][0]["id"], "model:auditbufferzz")
        registry = QgsApplication.processingRegistry()
        count = len(registry.algorithms())
        registry.providerById(model_builder.MODEL_PROVIDER_ID).refreshAlgorithms()
        self.assertEqual(len(registry.algorithms()), count)
        found = search.execute({"query": "auditbufferzz"})["algorithms"]
        self.assertEqual([item["id"] for item in found], ["model:auditbufferzz"])

    def test_two_steps_become_a_model_that_runs_on_other_data(self):
        folder = self._models_folder()
        arguments = {
            "name": MODEL_NAME,
            "group": "AI Agent tests",
            "inputs": [
                {"name": "points", "type": "vector", "description": "Points"},
                {"name": "distance", "type": "distance", "default": 100},
            ],
            "steps": [
                {
                    "id": "reproject",
                    "algorithm_id": "native:reprojectlayer",
                    "parameters": {"INPUT": {"input": "points"}, "TARGET_CRS": "EPSG:32637"},
                },
                {
                    "id": "buffer",
                    "algorithm_id": "native:buffer",
                    "parameters": {
                        "INPUT": {"step": "reproject", "output": "OUTPUT"},
                        "DISTANCE": {"input": "distance"},
                        "SEGMENTS": 8,
                        "OUTPUT": "TEMPORARY_OUTPUT",
                    },
                },
            ],
            "outputs": [{"name": "Buffered", "step": "buffer"}],
        }
        queued, payload = self._run("create_processing_model", **arguments)
        model_id = f"model:{MODEL_NAME}"
        self.assertEqual(payload["algorithm_id"], model_id)
        self.assertEqual(payload["path"], str(folder / f"{MODEL_NAME}.model3"))
        self.assertTrue((folder / f"{MODEL_NAME}.model3").is_file())
        self.assertIsNotNone(QgsApplication.processingRegistry().algorithmById(model_id))
        tool = get_tool_by_name("create_processing_model")
        self.assertTrue(tool.confirm_applied(queued.arguments, payload))

        towns = QgsVectorLayer("Point?crs=EPSG:4326", "towns", "memory")
        for wkt in MOSCOW_POINTS:
            feature = QgsFeature(towns.fields())
            feature.setGeometry(QgsGeometry.fromWkt(wkt))
            towns.dataProvider().addFeatures([feature])
        towns.updateExtents()
        self.project.addMapLayer(towns)
        self._run(
            "run_processing",
            algorithm_id=model_id,
            parameters={"points": "towns", "distance": 500},
            output_name="town buffers",
        )
        buffers = self.project.mapLayersByName("town buffers")[0]
        self.assertEqual(buffers.featureCount(), len(MOSCOW_POINTS))
        self.assertEqual(buffers.crs().authid(), "EPSG:32637")
        for feature in buffers.getFeatures():
            self.assertAlmostEqual(feature.geometry().area(), 3.14159 * 500**2, delta=0.02 * 3.14159 * 500**2)

        batch = WriteBatch(ToolExecutor())
        with self.assertRaisesRegex(ValueError, "already exists"):
            batch.add(ToolCall("again", "create_processing_model", arguments))
        replacing = batch.add(ToolCall("replace", "create_processing_model", {**arguments, "overwrite": True}))
        self.assertEqual(tool.safety_for(replacing.arguments), SAFETY_DESTRUCTIVE)
        broken = {**arguments, "steps": [{**arguments["steps"][1], "id": "buffer", "parameters": {}}]}
        with self.assertRaisesRegex(ValueError, "INPUT"):
            batch.add(ToolCall("broken", "create_processing_model", {**broken, "name": "Broken", "inputs": []}))

    def test_a_run_from_the_processing_dialog_is_listed_with_its_layer_named(self):
        algorithm = QgsApplication.processingRegistry().createAlgorithmById("native:buffer")
        context = QgsProcessingContext()
        context.setProject(self.project)
        parameters = {"INPUT": self.layer.id(), "DISTANCE": 25, "OUTPUT": "TEMPORARY_OUTPUT"}
        details = {"algorithm_id": algorithm.id(), "parameters": algorithm.asMap(parameters, context)}
        entry_id, added = QgsGui.historyProviderRegistry().addEntry("processing", details)
        self.assertTrue(added)
        QgsGui.historyProviderRegistry().updateEntry(entry_id, {**details, "results": {"OUTPUT": self.layer.id()}})
        payload = get_tool_by_name("list_processing_history").execute({"limit": 5})
        self.assertTrue(payload["available"], payload)
        latest = payload["entries"][-1]
        self.assertEqual(latest["algorithm_id"], "native:buffer")
        self.assertEqual(latest["parameters"]["DISTANCE"], 25)
        self.assertEqual(latest["project_layers"], {"INPUT": "points"})
        self.assertEqual(latest["result_layers"], {"OUTPUT": "points"})
        self.assertTrue(latest["finished"])

    def test_snapshot_restores_styling_and_keeps_file_backed_features(self):
        path = self.root / "points.gpkg"
        self._run("export_layer", layer_name=self.layer.name(), path=str(path))
        self.project.removeMapLayer(self.layer.id())
        self.layer = QgsVectorLayer(str(path), "persisted", "ogr")
        self.assertTrue(self.layer.isValid())
        self.project.addMapLayer(self.layer)
        identifier = self.layer.id()
        self.assertTrue(take_snapshot())
        self._run("set_opacity", layer_name="persisted", opacity=0.25)
        self.assertAlmostEqual(self.layer.opacity(), 0.25)
        self._run("undo_last_apply")
        restored = self.project.mapLayer(identifier)
        self.assertIsNotNone(restored)
        self.assertAlmostEqual(restored.opacity(), 1.0)
        self.assertEqual(restored.featureCount(), 2)

    def test_a_save_as_neither_stops_the_batch_nor_blocks_its_undo(self):
        self.assertTrue(take_snapshot())
        target = self.root / "city.qgz"
        batch = WriteBatch(ToolExecutor())
        batch.add(ToolCall("save", "save_project", {"path": str(target)}))
        batch.add(ToolCall("fade", "set_opacity", {"layer_name": self.layer.name(), "opacity": 0.3}))
        results = self._applied(batch)
        self.assertTrue(all(result.ok for result in results), [result.payload for result in results])
        self.assertEqual(pathlib.Path(self.project.fileName()), target)
        _, result = self._run("undo_last_apply")
        self.assertAlmostEqual(self.project.mapLayersByName("points")[0].opacity(), 1.0)
        self.assertEqual(self.project.fileName(), "")
        self.assertIn("city.qgz", result["saved_as_note"])

    def test_undo_brings_scratch_layers_back_with_their_features(self):
        identifier = self.layer.id()
        self.assertTrue(take_snapshot())
        self._run("remove_layer", layer_name=self.layer.name())
        self.assertIsNone(self.project.mapLayer(identifier))
        _, result = self._run("undo_last_apply")
        restored = self.project.mapLayer(identifier)
        self.assertIsNotNone(restored)
        self.assertNotIn("empty_scratch_layers", result)
        self.assertEqual(sorted(feature["name"] for feature in restored.getFeatures()), ["point-0", "point-1"])
        self.assertEqual(
            sorted(feature.geometry().asWkt() for feature in restored.getFeatures()),
            [
                "Point (0 0)",
                "Point (100 0)",
            ],
        )

    def test_undo_keeps_the_features_a_scratch_layers_filter_hides(self):
        self.assertTrue(self.layer.setSubsetString("count = 1"))
        identifier = self.layer.id()
        with patch.object(scratch_copies, "MAX_PRESERVED_FEATURES", 1):
            self.assertIn(identifier, scratch_copies.scratch_layers_over_budget(self.project), "counted filtered")
        self.assertTrue(take_snapshot())
        self.assertEqual((self.layer.subsetString(), self.layer.featureCount()), ("count = 1", 1))
        self._run("set_opacity", layer_name=self.layer.name(), opacity=0.5)
        _, result = self._run("undo_last_apply")
        restored = self.project.mapLayer(identifier)
        self.assertNotIn("empty_scratch_layers", result)
        self.assertEqual(restored.subsetString(), "count = 1")
        self.assertEqual([feature["name"] for feature in restored.getFeatures()], ["point-1"])
        self.assertTrue(restored.setSubsetString(""))
        self.assertEqual(sorted(feature["name"] for feature in restored.getFeatures()), ["point-0", "point-1"])

    def test_undoing_a_style_change_keeps_a_scratch_layers_feature_ids(self):
        third = QgsFeature(self.layer.fields())
        third.setGeometry(QgsGeometry.fromWkt("POINT (200 0)"))
        third.setAttributes(["point-2", 2])
        self.assertTrue(self.layer.dataProvider().addFeatures([third])[0])
        self.assertTrue(self.layer.dataProvider().deleteFeatures([2]))
        self._run("add_field", layer_name=self.layer.name(), name="row", expression="$id")
        identifier = self.layer.id()
        self.assertTrue(take_snapshot())
        self._run("set_opacity", layer_name=self.layer.name(), opacity=0.5)
        _, result = self._run("undo_last_apply")
        restored = self.project.mapLayer(identifier)
        self.assertNotIn("renumbered_scratch_layers", result)
        rows = sorted((feature.id(), feature["name"], feature["row"]) for feature in restored.getFeatures())
        self.assertEqual(rows, [(1, "point-0", 1), (3, "point-2", 3)])
        self.assertEqual(restored.featureCount(), 2)
        added = QgsFeature(restored.fields())
        added.setAttributes(["point-3", 3])
        ok, (fresh,) = restored.dataProvider().addFeatures([added])
        self.assertEqual(fresh.id(), 4, "a feature added after the undo took an id that was in use")

    def test_a_drawn_utm_point_and_its_buffer_chain_in_one_batch(self):
        batch = WriteBatch(ToolExecutor())
        point = {
            "new_layer_name": "Town hall",
            "geometry": "point",
            "layer_crs": "utm",
            "features": [{"coordinates": [[49.11, 55.79]], "attributes": {"name": "Town hall"}}],
        }
        batch.add(ToolCall("draw", "draw_features", point))
        buffer = {
            "algorithm_id": "native:buffer",
            "parameters": {"INPUT": "Town hall", "DISTANCE": 500},
            "output_name": "Town hall 500 m",
        }
        batch.add(ToolCall("buffer", "run_processing", buffer))
        results = self._applied(batch)
        self.assertTrue(all(result.ok for result in results), [result.payload for result in results])
        drawn = self.project.mapLayersByName("Town hall")[0]
        self.assertEqual((drawn.providerType(), drawn.crs().authid()), ("memory", "EPSG:32639"))
        self.assertEqual(next(drawn.getFeatures())["name"], "Town hall")
        zone = next(self.project.mapLayersByName("Town hall 500 m")[0].getFeatures())
        self.assertAlmostEqual(zone.geometry().boundingBox().width(), 1000, delta=1)

    def test_drawing_into_a_file_layer_commits_in_its_crs_and_asks_twice(self):
        path = self.root / "points.gpkg"
        self._run("export_layer", layer_name=self.layer.name(), path=str(path))
        persisted = QgsVectorLayer(str(path), "persisted", "ogr")
        self.assertTrue(persisted.isValid())
        self.project.addMapLayer(persisted)
        arguments = {
            "layer_name": "persisted",
            "geometry": "point",
            "features": [{"coordinates": [[37.62, 55.75]], "attributes": {"name": "Kremlin", "count": 7}}],
        }
        tool = DrawFeaturesTool()
        self.assertEqual(tool.safety_for(tool.prepare(arguments)), SAFETY_DESTRUCTIVE)
        self._run("draw_features", **arguments)
        self.assertFalse(persisted.isEditable())
        reread = QgsVectorLayer(str(path), "reread", "ogr")
        self.assertEqual(reread.featureCount(), 3)
        added = [feature for feature in reread.getFeatures() if feature["name"] == "Kremlin"][0]
        self.assertEqual(added["count"], 7)
        self.assertAlmostEqual(added.geometry().asPoint().x(), 4187839.69, delta=1)

    def test_an_open_ring_closes_and_a_crossing_ring_never_queues(self):
        ring = [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0]]
        self._run("draw_features", new_layer_name="Zone", geometry="polygon", features=[{"coordinates": ring}])
        polygon = next(self.project.mapLayersByName("Zone")[0].getFeatures()).geometry()
        self.assertTrue(polygon.isGeosValid())
        vertices = polygon.asPolygon()[0]
        self.assertEqual(len(vertices), 4)
        self.assertEqual(vertices[0], vertices[-1])
        self.assertAlmostEqual(polygon.area(), 50.0)
        bow_tie = [[0.0, 0.0], [10.0, 10.0], [10.0, 0.0], [0.0, 10.0]]
        batch = WriteBatch(ToolExecutor())
        crossing = {"new_layer_name": "Bow tie", "geometry": "polygon", "features": [{"coordinates": bow_tie}]}
        with self.assertRaisesRegex(ValueError, "crosses itself"):
            batch.add(ToolCall("crossing", "draw_features", crossing))
        self.assertEqual(batch.pending(), [])

    def test_a_64_bit_id_reaches_a_drawn_layer_exactly(self):
        osm_id = 2**53 + 1
        features = [{"coordinates": [[37.62, 55.75]], "attributes": {"osm_id": osm_id}}]
        self._run("draw_features", new_layer_name="Nodes", geometry="point", features=features)
        self.assertEqual(next(self.project.mapLayersByName("Nodes")[0].getFeatures())["osm_id"], osm_id)
        too_big = {**features[0], "attributes": {"osm_id": 2**63}}
        appended = {"layer_name": "Nodes", "geometry": "point", "features": [too_big]}
        with self.assertRaisesRegex(ValueError, "64-bit"):
            WriteBatch(ToolExecutor()).add(ToolCall("too big", "draw_features", appended))

    def test_undo_removes_a_drawn_scratch_layer(self):
        self.assertTrue(take_snapshot())
        line = {"new_layer_name": "Route", "geometry": "line", "features": [{"coordinates": [[0, 0], [1, 1]]}]}
        self._run("draw_features", **line)
        self.assertEqual(len(self.project.mapLayersByName("Route")), 1)
        self._run("undo_last_apply")
        self.assertEqual(self.project.mapLayersByName("Route"), [])

    def test_a_text_virtual_field_shows_values_not_null(self):
        queued, result = self._run("add_field", layer_name=self.layer.name(), name="label", expression="upper(name)")
        self.assertEqual(queued.arguments["type"], "text")
        self.assertEqual(result["type"], "text")
        self.assertEqual(sorted(feature["label"] for feature in self.layer.getFeatures()), ["POINT-0", "POINT-1"])

    def test_native_aggregates_answer_filtered_questions(self):
        tool = ToolExecutor()
        count = tool.run(
            ToolCall(
                "count", "query_layer", {"layer_name": self.layer.name(), "aggregate": "count", "filter": "count > 0"}
            )
        )
        total = tool.run(
            ToolCall(
                "sum", "query_layer", {"layer_name": self.layer.name(), "aggregate": "sum", "expression": "count + 1"}
            )
        )
        self.assertEqual((count.payload["matched"], count.payload["value"]), (1, 1))
        self.assertEqual((total.payload["matched"], total.payload["value"]), (2, 3.0))

    def test_selected_only_answers_over_the_selected_features_the_filter_accepts(self):
        numbers = self._memory(
            "Point?crs=EPSG:3857&field=n:integer", "numbers", [(f"POINT ({n} 0)", [n]) for n in (1, 2, 3)]
        )
        numbers.selectByExpression("n <= 2")
        executor = ToolExecutor()

        def query(**arguments):
            arguments = {"layer_name": "numbers", "selected_only": True, "filter": "n >= 2", **arguments}
            result = executor.run(ToolCall("selected", "query_layer", arguments))
            self.assertTrue(result.ok, result.payload)
            return result.payload

        self.assertEqual([row["n"] for row in query()["features"]], [2])
        self.assertEqual(query(aggregate="count")["value"], 1)
        self.assertEqual(query(aggregate="sum", expression="n")["value"], 2)
        self.assertEqual(query(aggregate="concatenate", expression="n")["value"], "2")
        grouped = query(aggregate="count", group_by="n")["groups"]
        self.assertEqual([(group["group"], group["count"]) for group in grouped], [(2, 1)])
        self.assertEqual(query(aggregate="count", filter="n = 3")["value"], 0)

    def _counts(self):
        pairs = ((1, "a"), (None, "a"), (3, "a"), (None, "b"), (5, "b"))
        rows = [("POINT (0 0)", [value, kind]) for value, kind in pairs]
        return self._memory("Point?crs=EPSG:3857&field=n:integer&field=kind:string", "counts", rows)

    def test_a_count_of_an_expression_skips_its_nulls(self):
        self._counts()
        query = get_tool_by_name("query_layer")
        self.assertEqual(query.execute({"layer_name": "counts", "aggregate": "count", "expression": "n"})["value"], 3)
        filtered = {"layer_name": "counts", "aggregate": "count", "expression": "n", "filter": "kind = 'a'"}
        self.assertEqual(query.execute(filtered)["value"], 2)
        grouped = query.execute({"layer_name": "counts", "aggregate": "count", "expression": "n", "group_by": "kind"})
        self.assertEqual([(group["group"], group["value"]) for group in grouped["groups"]], [("a", 2), ("b", 1)])
        self.assertEqual(query.execute({"layer_name": "counts", "aggregate": "count"})["value"], 5)

    def test_a_filtered_table_counts_every_match_not_the_rows_shown(self):
        self._counts()
        arguments = {"layer_name": "counts", "filter": "kind = 'a'", "limit": 1}
        result = ToolExecutor().run(ToolCall("table", "show_table", arguments))
        self.assertTrue(result.ok, result.payload)
        self.assertEqual((result.payload["rows_shown"], result.visual["total"]), (1, 3))

    def test_a_pie_of_means_folds_the_rest_into_their_mean(self):
        rows = [(f"POINT ({index} 0)", [index * 10 + offset, f"g{index}"]) for index in range(10) for offset in (0, 2)]
        self._memory("Point?crs=EPSG:3857&field=n:integer&field=kind:string", "groups", rows)
        arguments = {"layer_name": "groups", "kind": "pie", "aggregate": "mean", "value": "n", "group_by": "kind"}
        result = ToolExecutor().run(ToolCall("pie", "chart_layer", arguments))
        self.assertTrue(result.ok, result.payload)
        pie = dict(zip(result.visual["labels"], result.visual["series"][0]["values"], strict=True))
        self.assertEqual(len(pie), 8)
        self.assertEqual(pie["g9"], 91.0)
        self.assertEqual(pie["Other"], 11.0, "a sum of means is no mean")

    def test_a_chart_past_the_feature_cap_says_it_is_partial(self):
        rows = [("POINT (0 0)", ["a"]), ("POINT (1 0)", ["a"]), ("POINT (2 0)", ["b"])]
        self._memory("Point?crs=EPSG:3857&field=kind:string", "kinds", rows)
        arguments = {"layer_name": "kinds", "group_by": "kind"}
        whole = ToolExecutor().run(ToolCall("whole", "chart_layer", arguments))
        self.assertTrue(whole.ok, whole.payload)
        self.assertEqual(whole.payload["features"], 3)
        self.assertNotIn("partial", whole.payload)
        with patch.object(chart_layer, "MAX_FEATURES", 2):
            capped = ToolExecutor().run(ToolCall("capped", "chart_layer", arguments))
        self.assertTrue(capped.ok, capped.payload)
        self.assertEqual((capped.payload["features"], capped.payload.get("partial")), (2, True))
        self.assertIn("first 2", capped.payload["note"])

    def _lakes(self):
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        self.project.setEllipsoid("EPSG:7030")
        memory = QgsVectorLayer("Polygon?crs=EPSG:4326&field=name:string", "lakes", "memory")
        # Square degrees mislead: the arctic lake covers twice the equator's, yet is the smaller one.
        rows = [
            ("POLYGON((10 0, 10.01 0, 10.01 0.01, 10 0.01, 10 0))", ["equator lake"]),
            ("POLYGON((10 70, 10.02 70, 10.02 70.01, 10 70.01, 10 70))", ["arctic lake"]),
            ("POLYGON((11 60, 11.0002 60, 11.0002 60.00009, 11 60.00009, 11 60))", ["pond"]),
        ]
        features = []
        for wkt, attributes in rows:
            feature = QgsFeature(memory.fields())
            feature.setGeometry(QgsGeometry.fromWkt(wkt))
            feature.setAttributes(attributes)
            features.append(feature)
        memory.dataProvider().addFeatures(features)
        return self._saved(memory, "lakes.gpkg", "GPKG")

    def _saved(self, memory, file_name, driver):
        path = self.root / file_name
        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName = driver
        written = QgsVectorFileWriter.writeAsVectorFormatV3(memory, str(path), QgsCoordinateTransformContext(), options)
        self.assertEqual(written[0], QgsVectorFileWriter.WriterError.NoError, written)
        layer = QgsVectorLayer(str(path), memory.name(), "ogr")
        self.assertTrue(layer.isValid())
        self.project.addMapLayer(layer)
        return layer

    def test_a_filter_and_an_order_measure_on_the_ellipsoid_like_the_aggregates(self):
        lakes = self._lakes()
        query = get_tool_by_name("query_layer")
        small = {"layer_name": "lakes", "filter": "$area < 10000"}
        self.assertEqual([row["name"] for row in query.execute(small)["features"]], ["pond"])
        self.assertEqual(query.execute({**small, "aggregate": "count"})["value"], 1)
        grouped = query.execute({**small, "aggregate": "count", "group_by": "name"})["groups"]
        self.assertEqual([group["group"] for group in grouped], ["pond"])
        largest = query.execute({"layer_name": "lakes", "order_by": "$area DESC", "limit": 1})["features"]
        self.assertEqual([row["name"] for row in largest], ["equator lake"])
        chart = get_tool_by_name("chart_layer").execute({**small, "group_by": "name"})
        self.assertEqual(chart["features"], 1)
        table = get_tool_by_name("show_table").execute({**small, "fields": ["name"]})
        self.assertEqual(table["first_rows"], [["pond"]])
        queued, deleted = self._run("delete_features", **small)
        self.assertEqual((queued.arguments["matched_estimate"], deleted["deleted"]), (1, 1))
        self.assertEqual(sorted(feature["name"] for feature in lakes.getFeatures()), ["arctic lake", "equator lake"])

    def _kinds(self, name):
        rows = [(f"POINT ({index} 0)", [f"p{index}", kind]) for index, kind in enumerate("abbcc")]
        return self._memory("Point?crs=EPSG:4326&field=name:string&field=kind:string", name, rows)

    def test_a_step_refuses_feature_ids_an_earlier_deletion_renumbered(self):
        memory = self._kinds("memory points")
        later = (
            ("delete_features", {"filter": "kind = 'b'"}),
            ("update_attributes", {"filter": "kind = 'b'", "values": {"name": "x"}}),
        )
        for tool_name, arguments in later:
            with self.subTest(tool_name):
                path = self.root / f"{tool_name}.shp"
                target = {"layer_id": self._saved(memory, path.name, "ESRI Shapefile").id()}
                batch = WriteBatch(ToolExecutor())
                batch.add(ToolCall("first", "delete_features", {**target, "filter": "kind = 'a'"}))
                batch.add(ToolCall("second", tool_name, {**target, **arguments}))
                first, second = self._applied(batch)
                self.assertTrue(first.ok, first.payload)
                self.assertFalse(second.ok, second.payload)
                self.assertIn("no longer match the filter", second.payload["error"])
                written = QgsVectorLayer(str(path), "check", "ogr")
                rows = sorted((feature["name"], feature["kind"]) for feature in written.getFeatures())
                self.assertEqual(rows[-4:], [("p1", "b"), ("p2", "b"), ("p3", "c"), ("p4", "c")])

    def test_a_step_keeps_to_its_planned_features_when_more_match_later(self):
        points = self._kinds("kinds")
        batch = WriteBatch(ToolExecutor())
        changed = {"layer_name": "kinds", "filter": "name = 'p0'", "values": {"kind": "b"}}
        batch.add(ToolCall("first", "update_attributes", changed))
        batch.add(ToolCall("second", "delete_features", {"layer_name": "kinds", "filter": "kind = 'b'"}))
        first, second = self._applied(batch)
        self.assertTrue(first.ok and second.ok, second.payload)
        self.assertEqual(second.payload["deleted"], 2)
        self.assertEqual(sorted(feature["name"] for feature in points.getFeatures()), ["p0", "p3", "p4"])

    def _survey(self):
        uri = "Point?crs=EPSG:4326&field=name:string&field=d:date&field=dt:datetime&field=note:string"
        rows = [("POINT (10 60)", ["a", QDate(2024, 1, 1), None, None]), ("POINT (11 60)", ["b", None, None, None])]
        memory = self._memory(uri, "survey memory", rows)
        survey = self._saved(memory, "survey.gpkg", "GPKG")
        survey.setName("survey")
        return memory, survey

    def test_date_fields_take_real_dates_from_expressions_and_text(self):
        memory, survey = self._survey()
        day = "to_date('2024-05-17')"
        expressions = {"d": day, "dt": "make_datetime(2024,5,17,10,30,0)", "note": day}
        for layer in (survey, memory):
            with self.subTest(provider=layer.providerType()):
                self._run("update_attributes", layer_id=layer.id(), filter="name = 'a'", expressions=expressions)
                self._run("update_attributes", layer_id=layer.id(), filter="name = 'b'", values={"d": "2024-06-01"})
                stored = {feature["name"]: feature for feature in layer.getFeatures()}
                self.assertEqual(stored["a"]["d"], QDate(2024, 5, 17))
                self.assertEqual(stored["a"]["dt"], QDateTime(QDate(2024, 5, 17), QTime(10, 30)))
                self.assertEqual(stored["a"]["note"], "2024-05-17")
                self.assertEqual(stored["b"]["d"], QDate(2024, 6, 1))

    def test_dates_read_as_iso_text_and_colour_by_category(self):
        memory, _ = self._survey()
        memory.dataProvider().changeAttributeValues({1: {2: QDateTime(QDate(2024, 5, 17), QTime(10, 30))}})
        values = get_tool_by_name("get_field_values").execute({"layer_name": "survey memory", "field_name": "d"})
        self.assertEqual(values["unique_values"], ["2024-01-01"])
        row = get_tool_by_name("query_layer").execute({"layer_name": "survey memory", "filter": "name = 'a'"})
        self.assertEqual((row["features"][0]["d"], row["features"][0]["dt"]), ("2024-01-01", "2024-05-17T10:30:00.000"))
        for field in ("d", "dt"):
            with self.subTest(field=field):
                memory.dataProvider().changeAttributeValues({2: {1: QDate(2024, 2, 1)}})
                self._run("set_categories", layer_name="survey memory", field=field)
                renderer = memory.renderer()
                context = QgsRenderContext()
                renderer.startRender(context, memory.fields())
                drawn = [renderer.symbolForFeature(feature, context) is not None for feature in memory.getFeatures()]
                renderer.stopRender(context)
                self.assertEqual(drawn[0], True, "a dated feature gets no symbol")

    def test_a_filter_on_the_selection_finds_the_selected_features(self):
        lakes = self._lakes()
        lakes.selectByExpression("name = 'pond'")
        selected = {"layer_name": "lakes", "filter": "is_selected()"}
        query = get_tool_by_name("query_layer")
        self.assertEqual([row["name"] for row in query.execute(selected)["features"]], ["pond"])
        self.assertEqual(query.execute({**selected, "aggregate": "count"})["value"], 1)
        both = {**selected, "selected_only": True, "filter": "is_selected() and $area < 10000"}
        self.assertEqual(query.execute(both)["matched"], 1)
        update = get_tool_by_name("update_attributes").prepare({**selected, "values": {"name": "tarn"}})
        self.assertEqual(update["matched_estimate"], 1)
        self.assertEqual(get_tool_by_name("delete_features").prepare(selected)["matched_estimate"], 1)
        table = get_tool_by_name("show_table").execute({**selected, "fields": ["name"]})
        self.assertEqual(table["first_rows"], [["pond"]])

    def test_a_field_named_in_two_words_is_read_alone_and_named_in_a_filter(self):
        towns = QgsVectorLayer("Point?crs=EPSG:4326", "old_towns", "memory")
        towns.dataProvider().addAttributes(
            [QgsField("Area km2", QMetaType.Type.Double), QgsField("name:ru", QMetaType.Type.QString)]
        )
        towns.updateFields()
        features = []
        for area, name in ((10.0, "a"), (20.0, "b")):
            feature = QgsFeature(towns.fields())
            feature.setGeometry(QgsGeometry.fromWkt("POINT(1 1)"))
            feature.setAttributes([area, name])
            features.append(feature)
        towns.dataProvider().addFeatures(features)
        self.project.addMapLayer(towns)
        query = get_tool_by_name("query_layer")
        largest = query.execute({"layer_name": "@Old towns", "order_by": "Area km2 DESC NULLS LAST", "limit": 1})
        self.assertEqual(largest["features"][0]["name:ru"], "b")
        self.assertEqual(len(query.execute({"layer_name": "old_towns", "group_by": "name:ru"})["groups"]), 2)
        total = query.execute({"layer_name": "old_towns", "aggregate": "total", "expression": "Area km2"})
        self.assertEqual(total["value"], 30.0)
        with self.assertRaisesRegex(ValueError, 'double quotes: "Area km2"'):
            query.execute({"layer_name": "old_towns", "filter": "Area km2 > 5"})
        select = get_tool_by_name("select_features")
        with self.assertRaisesRegex(ValueError, r'maximum\("Area km2"\)'):
            select.execute({"layer_name": "old_towns", "filter": '"Area km2" = max("Area km2")'})
        chosen = select.execute({"layer_name": "old_towns", "filter": '"Area km2" = maximum("Area km2")'})
        self.assertEqual(chosen["selected"], 1)

    def _memory(self, uri, name, rows):
        layer = QgsVectorLayer(uri, name, "memory")
        self.assertTrue(layer.isValid())
        features = []
        for wkt, attributes in rows:
            feature = QgsFeature(layer.fields())
            feature.setGeometry(QgsGeometry.fromWkt(wkt))
            feature.setAttributes(attributes)
            features.append(feature)
        self.assertTrue(layer.dataProvider().addFeatures(features)[0])
        layer.updateExtents()
        self.project.addMapLayer(layer)
        return layer

    def _districts_and_schools(self):
        square = "POLYGON(({0} 0, {1} 0, {1} 100, {0} 100, {0} 0))"
        districts = self._memory(
            "Polygon?crs=EPSG:3857&field=name:string&field=code:integer",
            "districts",
            [
                (square.format(0, 100), ["North", 1]),
                (square.format(200, 300), ["South", 2]),
                (square.format(400, 500), ["East", 3]),
            ],
        )
        schools = self._memory(
            "Point?crs=EPSG:3857&field=name:string&field=district:integer&field=capacity:integer",
            "schools",
            [
                ("POINT (10 10)", ["s1", 1, 300]),
                ("POINT (50 50)", ["s2", 1, 500]),
                ("POINT (250 50)", ["s3", 2, 200]),
                ("POINT (900 900)", ["s4", 2, 100]),
            ],
        )
        return districts, schools

    def _query(self, sql):
        return ToolExecutor().run(ToolCall("sql", "query_sql", {"sql": sql}))

    def test_sql_groups_a_join_of_two_layers(self):
        self._districts_and_schools()
        result = self._query(
            'SELECT d.name, count(s.name) AS schools, sum(s.capacity) AS seats FROM "districts" d '
            'JOIN "schools" s ON s.district = d.code GROUP BY d.name ORDER BY d.name;'
        )
        self.assertTrue(result.ok, result.payload)
        self.assertEqual(result.payload["columns"], ["name", "schools", "seats"])
        self.assertEqual(result.payload["rows"], [["North", 2, 800], ["South", 2, 300]])
        self.assertEqual(result.payload["row_count"], 2)

    def test_sql_counts_points_in_polygons(self):
        self._districts_and_schools()
        result = self._query(
            'SELECT d.name, count(s.geometry) AS inside FROM "districts" d LEFT JOIN "schools" s '
            "ON ST_Contains(d.geometry, s.geometry) AND s._search_frame_ = d.geometry GROUP BY d.name ORDER BY d.name"
        )
        self.assertTrue(result.ok, result.payload)
        self.assertEqual(result.payload["rows"], [["East", 0], ["North", 2], ["South", 1]])
        areas = self._query('SELECT name, ST_Area(geometry) AS area, geometry FROM "districts" ORDER BY name')
        self.assertEqual([row[1] for row in areas.payload["rows"]], [10000.0, 10000.0, 10000.0])
        self.assertEqual((areas.payload["geometry"], areas.payload["crs"]), ("polygon", "EPSG:3857"))
        self.assertEqual(areas.payload["columns"], ["name", "area"], "the geometry itself is never sent")

    def test_sql_binds_a_shared_name_only_by_id(self):
        self._districts_and_schools()
        twin = self._memory("Point?crs=EPSG:3857&field=name:string", "schools", [("POINT (0 0)", ["twin"])])
        refused = self._query('SELECT count(*) FROM "schools"')
        self.assertFalse(refused.ok)
        self.assertIn("ambiguous", refused.payload["error"])
        chosen = self._query(f'SELECT name FROM "{twin.id()}"')
        self.assertEqual(chosen.payload["rows"], [["twin"]])

    def test_a_sql_layer_is_added_live_and_valid(self):
        districts, schools = self._districts_and_schools()
        sql = (
            'SELECT d.name, count(s.geometry) AS inside, d.geometry FROM "districts" d LEFT JOIN "schools" s '
            "ON ST_Contains(d.geometry, s.geometry) GROUP BY d.name"
        )
        queued, payload = self._run("create_sql_layer", sql=sql, name="school counts")
        layer = self.project.mapLayer(payload["layer_id"])
        self.assertTrue(layer.isValid())
        self.assertEqual((layer.name(), layer.providerType(), layer.featureCount()), ("school counts", "virtual", 3))
        self.assertEqual((payload["feature_count"], payload["geometry"]), (3, "polygon"))
        self.assertIn("inside", payload["fields"])
        self.assertTrue(get_tool_by_name("create_sql_layer").confirm_applied(queued.arguments, payload))
        extra = QgsFeature(schools.fields())
        extra.setGeometry(QgsGeometry.fromWkt("POINT (450 50)"))
        extra.setAttributes(["s5", 3, 50])
        schools.dataProvider().addFeatures([extra])
        layer.reload()
        counts = {feature["name"]: feature["inside"] for feature in layer.getFeatures()}
        self.assertEqual(counts, {"North": 2, "South": 1, "East": 1})
        with self.assertRaisesRegex(ValueError, "already in the project"):
            WriteBatch(ToolExecutor()).add(ToolCall("again", "create_sql_layer", {"sql": sql, "name": "school counts"}))

    def test_bad_sql_comes_back_as_a_clear_error(self):
        self._districts_and_schools()
        syntax = self._query('SELEC name FROM "districts"')
        self.assertFalse(syntax.ok)
        self.assertIn("Only a read-only SELECT", syntax.payload["error"])
        column = self._query('SELECT nme FROM "districts"')
        self.assertFalse(column.ok)
        self.assertTrue(column.payload["error"].startswith("The query failed: no such column: nme."), column.payload)
        self.assertNotIn("_tview", column.payload["error"])
        broken = self._query("SELECT name FROM \"districts\" WHERE name = = 'North'")
        self.assertIn('near "=": syntax error', broken.payload["error"])
        missing = self._query('SELECT name FROM "distrcts"')
        self.assertIn("distrcts", missing.payload["error"])
        self.assertIn("named in double quotes:", missing.payload["error"])
        for name in ('"districts"', '"schools"', '"points"'):
            self.assertIn(name, missing.payload["error"])
        with self.assertRaisesRegex(ValueError, "The query failed: no such column: nme"):
            WriteBatch(ToolExecutor()).add(
                ToolCall("bad", "create_sql_layer", {"sql": 'SELECT nme FROM "districts"', "name": "never"})
            )
        self.assertEqual(self.project.mapLayersByName("never"), [])

    def _counters(self):
        path = self.root / "counters.sqlite"
        connection = sqlite3.connect(path)
        with connection:
            connection.execute("CREATE TABLE counters (id INTEGER, name TEXT)")
            connection.execute("INSERT INTO counters VALUES (5, 'a')")
        connection.close()
        return path

    def _counter_rows(self, path):
        connection = sqlite3.connect(path)
        try:
            return connection.execute("SELECT id, name FROM counters ORDER BY id").fetchall()
        finally:
            connection.close()

    def test_sql_refuses_qgis_functions_that_reach_outside_the_query(self):
        self._districts_and_schools()
        counters = self._counters()
        touched = []

        @qgsfunction(group="Custom", referenced_columns=[])
        def ai_agent_probe(value, feature, parent):
            touched.append(value)
            return value

        # QGIS keeps only a pointer: the Python function must outlive its registration.
        self.probe = ai_agent_probe
        self.addCleanup(QgsExpression.unregisterFunction, "ai_agent_probe")
        for sql in (
            f"SELECT sqlite_fetch_and_increment('{counters}', 'counters', 'id', 'name', 'zz', map('name', 'zz')) AS v",
            "SELECT env('HOME') AS home",
            f"SELECT load_layer('{counters}', 'ogr') AS layer",
            "SELECT layer_property('districts', 'source') AS source",
            'SELECT ai_agent_probe(name) FROM "districts"',
        ):
            with self.subTest(sql=sql):
                refused = self._query(sql)
                self.assertFalse(refused.ok, refused.payload)
                self.assertIn("is not allowed here", refused.payload["error"])
        with self.assertRaisesRegex(ValueError, "is not allowed here"):
            WriteBatch(ToolExecutor()).add(
                ToolCall("live", "create_sql_layer", {"sql": "SELECT env('HOME') AS home", "name": "home"})
            )
        self.assertEqual(self._counter_rows(counters), [(5, "a")])
        self.assertEqual(touched, [])
        pure = self._query('SELECT _left(name, 2) AS short, to_string(code) AS code FROM "districts" ORDER BY name')
        self.assertTrue(pure.ok, pure.payload)
        self.assertEqual(pure.payload["rows"], [["Ea", "3"], ["No", "1"], ["So", "2"]])

    def test_expressions_never_write_files_or_read_the_environment(self):
        counters = self._counters()
        executor = ToolExecutor()
        write = f"sqlite_fetch_and_increment('{counters}', 'counters', 'id', 'name', 'zz', map('name', 'zz')) > 0"
        for name, arguments in (
            ("query_layer", {"layer_name": "points", "aggregate": "max", "expression": "env('HOME')"}),
            ("query_layer", {"layer_name": "points", "filter": "eval('1 = 1')"}),
            ("select_features", {"layer_name": "points", "filter": write}),
        ):
            with self.subTest(name=name, arguments=arguments):
                refused = executor.run(ToolCall("expression", name, arguments))
                self.assertFalse(refused.ok, refused.payload)
                self.assertIn("is not allowed in", refused.payload["error"])
        with self.assertRaisesRegex(ValueError, "is not allowed in"):
            WriteBatch(executor).add(
                ToolCall("edit", "update_attributes", {"layer_name": "points", "expressions": {"name": "env('HOME')"}})
            )
        self.assertEqual(self._counter_rows(counters), [(5, "a")])
        counted = executor.run(
            ToolCall("expression", "query_layer", {"layer_name": "points", "filter": "upper(name) = 'POINT-1'"})
        )
        self.assertEqual(counted.payload["matched"], 1)

    def test_processing_expressions_never_write_files_or_read_the_environment(self):
        counters = self._counters()
        write = f"sqlite_fetch_and_increment('{counters}', 'counters', 'id', 'name', 'zz', map('name', 'zz'))"
        batch = WriteBatch(ToolExecutor())
        for algorithm_id, parameters in (
            ("native:fieldcalculator", {"FIELD_NAME": "home", "FIELD_TYPE": 2, "FORMULA": "env('HOME')"}),
            ("native:extractbyexpression", {"EXPRESSION": f"{write} > 0"}),
            ("native:refactorfields", {"FIELDS_MAPPING": [{"name": "n", "type": 2, "expression": "eval('1')"}]}),
            ("native:aggregate", {"GROUP_BY": "NULL", "AGGREGATES": [{"aggregate": "max", "input": "env('HOME')"}]}),
        ):
            with self.subTest(algorithm_id=algorithm_id), self.assertRaisesRegex(ValueError, "is not allowed in"):
                batch.add(
                    ToolCall(
                        "expression",
                        "run_processing",
                        {"algorithm_id": algorithm_id, "parameters": {"INPUT": "points", **parameters}},
                    )
                )
        self.assertEqual(self._counter_rows(counters), [(5, "a")])
        self._run(
            "run_processing",
            algorithm_id="native:fieldcalculator",
            parameters={"INPUT": "points", "FIELD_NAME": "loud", "FIELD_TYPE": 2, "FORMULA": "upper(name)"},
            output_name="loud points",
        )
        loud = self.project.mapLayersByName("loud points")[0]
        self.assertEqual(sorted(feature["loud"] for feature in loud.getFeatures()), ["POINT-0", "POINT-1"])

    def test_processing_sql_with_qgis_functions_waits_for_its_own_confirmation(self):
        self._districts_and_schools()
        counters = self._counters()
        sql = (
            f"SELECT sqlite_fetch_and_increment('{counters}', 'counters', 'id', 'name', 'zz', map('name', 'zz')) "
            "AS v, * FROM input1"
        )
        call = ToolCall(
            "sql",
            "run_processing",
            {
                "algorithm_id": "qgis:executesql",
                "parameters": {"INPUT_DATASOURCES": ["districts"], "INPUT_QUERY": sql, "OUTPUT": "TEMPORARY_OUTPUT"},
                "load_output": False,
            },
        )
        queued = WriteBatch(ToolExecutor()).add(call)
        self.assertEqual(RunProcessingTool().safety_for(queued.arguments), SAFETY_DESTRUCTIVE)
        with patch("ai_agent.core.agent.auto_apply.get_auto_apply", return_value=True):
            self.assertFalse(applies_itself([queued]))
        self.assertEqual(self._counter_rows(counters), [(5, "a")])

    def test_changing_live_labels_keeps_the_field_and_the_rest(self):
        self._run("set_labels", layer_name=self.layer.name(), properties={"field": "name", "size": 14})
        self._run("set_labels", layer_name=self.layer.name(), properties={"bold": True})
        settings = self.layer.labeling().settings()
        self.assertEqual(settings.fieldName, "name")
        self.assertAlmostEqual(settings.format().size(), 14)
        self.assertTrue(settings.format().font().bold())

    def test_a_new_label_size_comes_in_points_and_millimetres(self):
        self._run("set_labels", layer_name=self.layer.name(), properties={"field": "name", "buffer_size": 1})
        settings = self.layer.labeling().settings()
        text_format = settings.format()
        text_format.setSizeUnit(Qgis.RenderUnit.MapUnits)
        buffer = text_format.buffer()
        buffer.setSizeUnit(Qgis.RenderUnit.MapUnits)
        text_format.setBuffer(buffer)
        settings.setFormat(text_format)
        self.layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
        self._run("set_labels", layer_name=self.layer.name(), properties={"bold": True})
        kept = self.layer.labeling().settings().format()
        self.assertEqual((kept.sizeUnit(), kept.buffer().sizeUnit()), (Qgis.RenderUnit.MapUnits,) * 2)
        self._run("set_labels", layer_name=self.layer.name(), properties={"size": 10, "buffer_size": 1.5})
        changed = self.layer.labeling().settings().format()
        self.assertEqual((changed.size(), changed.sizeUnit()), (10.0, Qgis.RenderUnit.Points))
        self.assertEqual((changed.buffer().size(), changed.buffer().sizeUnit()), (1.5, Qgis.RenderUnit.Millimeters))

    def _drawn(self, layer, half_width):
        settings = QgsMapSettings()
        settings.setLayers([layer])
        settings.setDestinationCrs(layer.crs())
        settings.setExtent(QgsRectangle(-half_width, -half_width, half_width, half_width))
        settings.setOutputSize(QSize(200, 200))
        settings.setBackgroundColor(QColor(255, 255, 255))
        job = QgsMapRendererSequentialJob(settings)
        job.start()
        job.waitForFinished()
        return job.renderedImage()

    def test_a_see_through_fill_comes_from_a_colour_with_alpha_in_css_order(self):
        square = "POLYGON ((-500 -500, 500 -500, 500 500, -500 500, -500 -500))"
        zones, _ = self._shapes("zones", "Polygon?crs=EPSG:3857", [square])
        self.assertEqual(parse_color("#ff000080").getRgb(), (255, 0, 0, 128))
        self.assertEqual(parse_color("rgb(31, 120, 180)").getRgb(), (31, 120, 180, 255))
        self.assertEqual(parse_color("RGBA(255,0,0,0.5)").getRgb(), (255, 0, 0, 128))
        self.assertEqual(parse_color("rgba(255, 0, 0, 64)").getRgb(), (255, 0, 0, 64))
        outline = {"stroke_color": "black", "stroke_width": 3}
        self._run("set_symbol", layer_name="zones", properties={"color": "#ff000080", **outline})
        image = self._drawn(zones, 1000)
        fill, edge = image.pixelColor(100, 100), image.pixelColor(150, 100)
        self.assertEqual((fill.red(), fill.blue()), (255, 127), "the fill is not half see-through red")
        self.assertEqual(edge.name(), "#000000", "the outline lost its colour")
        self._run("set_symbol", layer_name="zones", properties={"color": "red", "opacity": 0.3, **outline})
        self.assertGreater(self._drawn(zones, 1000).pixelColor(150, 100).red(), 100, "opacity fades the outline too")

    def test_a_stroke_colour_on_a_line_is_reported_not_claimed(self):
        roads, _ = self._shapes("roads", "LineString?crs=EPSG:3857", ["LINESTRING (0 0, 10 10)"])
        _, result = self._run("set_symbol", layer_name="roads", properties={"color": "orange", "stroke_color": "black"})
        self.assertEqual((result["applied"], result["skipped"]), (["color"], ["stroke_color"]))
        self.assertEqual(roads.renderer().symbol().color().name(), "#ffa500")

    def test_category_colours_follow_numbers_in_numeric_order(self):
        rows = [(f"POINT ({number} 0)", [number]) for number in (10, 1, 2)]
        classes = self._memory("Point?crs=EPSG:3857&field=cls:integer", "classes", rows)
        queued, _ = self._run("set_categories", layer_name="classes", field="cls", colors=["green", "yellow", "red"])
        self.assertEqual(queued.arguments["values"], [1, 2, 10])
        colours = {category.value(): category.symbol().color().name() for category in classes.renderer().categories()}
        self.assertEqual(colours, {1: "#008000", 2: "#ffff00", 10: "#ff0000"})

    def test_a_label_offset_moves_the_label_and_keeps_the_other_offsets_unit(self):
        name = self.layer.name()
        self._run("set_labels", layer_name=name, properties={"field": "name", "offset_x": 2})
        settings = self.layer.labeling().settings()
        self.assertEqual(settings.placement, Qgis.LabelPlacement.OverPoint, "around the point ignores offsets")
        self.assertEqual((settings.xOffset, settings.offsetUnits), (2.0, Qgis.RenderUnit.Millimeters))
        self._run("set_labels", layer_name=name, properties={"placement": "around", "offset_y": 1})
        self.assertEqual(self.layer.labeling().settings().placement, Qgis.LabelPlacement.AroundPoint)
        settings = self.layer.labeling().settings()
        settings.offsetUnits, settings.xOffset, settings.yOffset = Qgis.RenderUnit.Points, 0.0, 3.0
        self.layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
        self._run("set_labels", layer_name=name, properties={"offset_x": 2})
        kept = self.layer.labeling().settings()
        self.assertEqual((kept.offsetUnits, kept.yOffset), (Qgis.RenderUnit.Points, 3.0))
        self.assertAlmostEqual(kept.xOffset, 2 * 72 / 25.4)
        kept.offsetUnits = Qgis.RenderUnit.MapUnits
        self.layer.setLabeling(QgsVectorLayerSimpleLabeling(kept))
        lone = {"layer_name": name, "properties": {"offset_x": 1}}
        with self.assertRaisesRegex(ValueError, "offset_x and offset_y together"):
            WriteBatch(ToolExecutor()).add(ToolCall("lone", "set_labels", lone))
        self._run("set_labels", layer_name=name, properties={"offset_x": 1, "offset_y": -1})
        both = self.layer.labeling().settings()
        self.assertEqual((both.xOffset, both.yOffset, both.offsetUnits), (1.0, -1.0, Qgis.RenderUnit.Millimeters))

    def test_a_csv_export_keeps_the_geometry(self):
        path = self.root / "points.csv"
        self._run("export_layer", layer_name=self.layer.name(), path=str(path))
        header = path.read_text(encoding="utf-8").splitlines()[0]
        self.assertIn("WKT", header)

    def test_an_export_reads_back_from_the_file_it_wrote(self):
        path = self.root / "points.gpkg"
        queued, payload = self._run("export_layer", layer_name=self.layer.name(), path=str(path))
        arguments = queued.arguments
        tool = get_tool_by_name("export_layer")
        self.assertTrue(tool.confirm_applied(arguments, payload))
        self.assertFalse(tool.confirm_applied(arguments, {**payload, "feature_count": 1}), "two in the file")
        path.write_bytes(b"")
        self.assertFalse(tool.confirm_applied(arguments, payload), "an empty file is no export")

    def test_an_export_onto_a_delimited_text_source_is_refused(self):
        folder = self.root / "my data"
        folder.mkdir()
        path = folder / "stations.csv"
        path.write_text("id,name,lon,lat\n1,a,10,60\n2,b,11,61\n", encoding="utf-8")
        query = "?delimiter=,&xField=lon&yField=lat&crs=EPSG:4326"
        for uri in (path.as_uri() + query, f"file:///{path.as_posix().lstrip('/')}{query}"):
            with self.subTest(uri=uri):
                stations = QgsVectorLayer(uri, "stations", "delimitedtext")
                self.assertTrue(stations.isValid())
                self.project.addMapLayer(stations)
                arguments = {"layer_id": stations.id(), "path": str(path), "overwrite": True}
                with self.assertRaisesRegex(ValueError, "holds the data of layer 'stations'"):
                    WriteBatch(ToolExecutor()).add(ToolCall("export", "export_layer", arguments))
                self.project.removeMapLayer(stations.id())
        self.assertIn("2,b,11,61", path.read_text(encoding="utf-8"))

    def test_an_export_into_a_geopackage_replaces_only_its_own_table(self):
        path = self.root / "data.gpkg"
        roads = QgsVectorLayer("LineString?crs=EPSG:4326&field=name:string", "roads", "memory")
        line = QgsFeature(roads.fields())
        line.setGeometry(QgsGeometry.fromWkt("LINESTRING (0 0, 1 1)"))
        roads.dataProvider().addFeatures([line])
        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName = "GPKG"
        options.layerName = "roads"
        QgsVectorFileWriter.writeAsVectorFormatV3(roads, str(path), QgsCoordinateTransformContext(), options)
        square = "POLYGON ((0 0, 1 0, 1 1, 0 1, 0 0))"
        self._memory("Polygon?crs=EPSG:4326&field=name:string", "parks", [(square, ["central"])])
        tool = get_tool_by_name("export_layer")
        for _ in range(2):
            queued, payload = self._run("export_layer", layer_name="parks", path=str(path), overwrite=True)
            self.assertTrue(tool.confirm_applied(queued.arguments, payload))
        for table in ("roads", "parks"):
            written = QgsVectorLayer(f"{path}|layername={table}", table, "ogr")
            self.assertTrue(written.isValid(), f"table {table} is gone")
            self.assertEqual(written.featureCount(), 1)

    def test_a_shapefile_export_names_the_fields_it_cut_and_retyped(self):
        uri = "Point?crs=EPSG:4326&field=population_2020:integer&field=population_2021:integer"
        stats = self._memory(
            uri + "&field=observed_at:datetime&field=big:int8",
            "stats",
            [("POINT (1 1)", [100, 200, QDateTime(QDate(2024, 5, 17), QTime(14, 30)), 2**40 + 1])],
        )
        queued, payload = self._run("export_layer", layer_id=stats.id(), path=str(self.root / "stats.shp"))
        self.assertEqual(
            payload["renamed_fields"],
            {"population_2020": "population", "population_2021": "populati_1", "observed_at": "observed_a"},
        )
        self.assertEqual(payload["retyped_fields"], {"observed_at": "datetime → text", "big": "integer → real"})
        self.assertIsNone(get_tool_by_name("export_layer").confirm_applied(queued.arguments, payload))
        _, plain = self._run("export_layer", layer_name=self.layer.name(), path=str(self.root / "points.shp"))
        self.assertNotIn("renamed_fields", plain)

    def test_bookmarks_are_saved_into_the_project(self):
        before = len(self.project.bookmarkManager().bookmarks())
        self._run("save_bookmark", name="centre")
        names = [bookmark.name() for bookmark in self.project.bookmarkManager().bookmarks()]
        self.assertEqual(len(names), before + 1)
        self.assertIn("centre", names)

    def test_a_gray_raster_stretches_the_range_left_after_no_data(self):
        path = self.root / "dem.tif"
        driver = gdal.GetDriverByName("GTiff")
        dataset = driver.Create(str(path), 20, 20, 1, gdal.GDT_Float32)
        dataset.SetGeoTransform((0, 1, 0, 20, 0, -1))
        values = [-9999.0] + [float(value) for value in range(1, 400)]
        dataset.GetRasterBand(1).WriteRaster(0, 0, 20, 20, struct.pack("400f", *values))
        dataset = None
        raster = QgsRasterLayer(str(path), "dem")
        self.assertTrue(raster.isValid())
        self.project.addMapLayer(raster)
        _, result = self._run("set_raster_style", layer_name="dem", mode="gray", no_data_values=[-9999])
        self.assertEqual((result["min"], result["max"]), (1.0, 399.0))
        stretch = raster.renderer().contrastEnhancement()
        self.assertIsNotNone(stretch, "gray without a stretch paints the raw values, wrapping past 255")
        self.assertEqual((stretch.minimumValue(), stretch.maximumValue()), (1.0, 399.0))
        image = self._rendered(raster, 20)
        self.assertLessEqual(image.pixelColor(1, 0).red(), 2)
        self.assertGreaterEqual(image.pixelColor(19, 19).red(), 253)
        self.assertAlmostEqual(image.pixelColor(0, 10).red(), 127, delta=2)

    def test_a_pseudocolor_raster_paints_its_range_with_the_ramp(self):
        path = self.root / "heights.tif"
        dataset = gdal.GetDriverByName("GTiff").Create(str(path), 20, 20, 1, gdal.GDT_Float32)
        dataset.SetGeoTransform((0, 1, 0, 20, 0, -1))
        dataset.GetRasterBand(1).WriteRaster(0, 0, 20, 20, struct.pack("400f", *[float(v) for v in range(400)]))
        dataset = None
        raster = QgsRasterLayer(str(path), "heights")
        self.assertTrue(raster.isValid())
        self.project.addMapLayer(raster)
        _, result = self._run("set_raster_style", layer_name="heights", mode="pseudocolor", ramp="viridis", classes=7)
        self.assertEqual((result["min"], result["max"], result["classes"]), (0.0, 399.0, 7))
        items = raster.renderer().shader().rasterShaderFunction().colorRampItemList()
        self.assertEqual(len(items), 7)
        image = self._rendered(raster, 20)
        self.assertNotEqual(image.pixelColor(0, 0), image.pixelColor(19, 19), "the ramp left one colour")
        spectral = {"layer_name": "heights", "mode": "pseudocolor", "ramp": "Spectral"}
        red, blue = "#d7191c", "#2b83ba"
        for invert, ends in ((False, (red, blue)), (True, (blue, red))):
            _, result = self._run("set_raster_style", **spectral, invert=invert)
            self.assertEqual((result["color_at_min"], result["color_at_max"]), ends)
            seen = get_tool_by_name("describe_style").execute({"layer_name": "heights"})["renderer"]
            self.assertEqual((seen["color_at_min"], seen["color_at_max"]), ends)

    def test_a_hillshade_over_degrees_scales_the_heights_to_metres(self):
        path = self.root / "dem4326.tif"
        size = 200
        dataset = gdal.GetDriverByName("GTiff").Create(str(path), size, size, 1, gdal.GDT_Float32)
        dataset.SetGeoTransform((10.0, 0.001, 0, 60.2, 0, -0.001))
        reference = osr.SpatialReference()
        reference.ImportFromEPSG(4326)
        dataset.SetProjection(reference.ExportToWkt())
        distances = [math.hypot(row - 100, column - 100) for row in range(size) for column in range(size)]
        hill = [300.0 * math.exp(-((distance / 40.0) ** 2)) for distance in distances]
        dataset.GetRasterBand(1).WriteRaster(0, 0, size, size, struct.pack(f"{size * size}f", *hill))
        dataset = None
        dem = QgsRasterLayer(str(path), "dem")
        self.assertTrue(dem.isValid())
        self.project.addMapLayer(dem)
        self._run("set_raster_style", layer_name="dem", mode="hillshade")
        self.assertAlmostEqual(dem.renderer().zFactor(), 1 / (111320 * math.cos(math.radians(60.1))), delta=1e-7)
        image = self._rendered(dem, size)
        brightness = sorted(image.pixelColor(x, y).value() for x in range(0, size, 5) for y in range(0, size, 5))
        self.assertGreater(brightness[len(brightness) // 10], 100, "the relief renders near black")

    def test_hidden_values_add_to_a_rasters_no_data(self):
        path = self.root / "counts.tif"
        dataset = gdal.GetDriverByName("GTiff").Create(str(path), 20, 20, 1, gdal.GDT_Float32)
        dataset.SetGeoTransform((0, 1, 0, 20, 0, -1))
        dataset.GetRasterBand(1).WriteRaster(0, 0, 20, 20, struct.pack("400f", *[float(v) for v in range(400)]))
        dataset = None
        raster = QgsRasterLayer(str(path), "counts")
        self.assertTrue(raster.isValid())
        self.project.addMapLayer(raster)
        raster.dataProvider().setUserNoDataValue(1, [QgsRasterRange(399, 399)])
        for _ in range(2):
            self._run("set_raster_style", layer_name="counts", mode="gray", no_data_values=[0])
        ranges = sorted((item.min(), item.max()) for item in raster.dataProvider().userNoDataValues(1))
        self.assertEqual(ranges, [(0.0, 0.0), (399.0, 399.0)])

    def _rendered(self, layer, size):
        settings = QgsMapSettings()
        settings.setLayers([layer])
        settings.setExtent(layer.extent())
        settings.setOutputSize(QSize(size, size))
        job = QgsMapRendererSequentialJob(settings)
        job.start()
        job.waitForFinished()
        return job.renderedImage()

    def _shapes(self, name, uri, wkts, rows=None):
        layer = QgsVectorLayer(uri, name, "memory")
        self.assertTrue(layer.isValid())
        features = []
        for index, wkt in enumerate(wkts):
            feature = QgsFeature(layer.fields())
            feature.setGeometry(QgsGeometry.fromWkt(wkt))
            if rows:
                feature.setAttributes(rows[index])
            features.append(feature)
        self.assertTrue(layer.dataProvider().addFeatures(features)[0])
        layer.updateExtents()
        self.project.addMapLayer(layer)
        return layer, [feature.id() for feature in layer.getFeatures()]

    def _check(self, layer_name):
        result = ToolExecutor().run(ToolCall("check", "check_layer", {"layer_name": layer_name}))
        self.assertTrue(result.ok, result.payload)
        json.dumps(result.payload, allow_nan=False)
        return result.payload

    def test_a_bow_tie_polygon_is_reported_invalid_with_its_id(self):
        bow_tie = "POLYGON ((400000 6170000, 400010 6170010, 400010 6170000, 400000 6170010, 400000 6170000))"
        square = "POLYGON ((400020 6170000, 400030 6170000, 400030 6170010, 400020 6170010, 400020 6170000))"
        _, ids = self._shapes("parcels", "Polygon?crs=EPSG:32637", [bow_tie, square])
        payload = self._check("parcels")
        self.assertEqual(payload["problems"], {"invalid_geometry": 1})
        (sample,) = payload["invalid_geometry"]
        self.assertEqual(sample["id"], ids[0])
        self.assertIn("intersection", sample["reason"].lower())
        self.assertIn("native:fixgeometries", payload["suggestions"][0])

    def test_a_repeated_geometry_is_found_whatever_its_start_vertex(self):
        square = "POLYGON ((400000 6170000, 400010 6170000, 400010 6170010, 400000 6170010, 400000 6170000))"
        shifted = "POLYGON ((400010 6170010, 400000 6170010, 400000 6170000, 400010 6170000, 400010 6170010))"
        other = "POLYGON ((400020 6170000, 400030 6170000, 400030 6170010, 400020 6170000))"
        _, ids = self._shapes("plots", "Polygon?crs=EPSG:32637", [square, other, shifted])
        payload = self._check("plots")
        self.assertEqual(payload["problems"], {"duplicate_geometry": 1})
        self.assertEqual(payload["duplicate_geometry_groups"], [[ids[0], ids[2]]])

    def test_a_field_without_values_is_reported_and_gaps_are_counted(self):
        uri = "Point?crs=EPSG:32637&field=name:string&field=note:string&field=kind:string"
        points = ["POINT (400000 6170000)", "POINT (400100 6170100)", "POINT (400200 6170200)"]
        rows = [["a", None, "x"], ["b", None, ""], ["c", None, None]]
        self._shapes("wells", uri, points, rows)
        payload = self._check("wells")
        self.assertEqual(payload["problems"], {"empty_fields": 1})
        self.assertEqual(payload["empty_fields"], ["note"])
        self.assertEqual(payload["missing_values"], {"kind": {"null": 1, "blank": 1}})
        self.assertIn("delete_field", payload["suggestions"][0])

    def test_metres_under_a_geographic_crs_are_suspicious(self):
        points = ["POINT (4000000 6000000)", "POINT (4000100 6000100)"]
        self._shapes("stations", "Point?crs=EPSG:4326", points)
        payload = self._check("stations")
        self.assertEqual(payload["problems"], {"suspicious_coordinates": 1})
        self.assertEqual(payload["data_bounds"]["xmax"], 4000100.0)
        self.assertIn("native:assignprojection", payload["suggestions"][0])
        self.assertIn("Do not reproject", payload["suggestions"][0])

    def test_a_clean_layer_reports_no_problems(self):
        square = "POLYGON ((400000 6170000, 400010 6170000, 400010 6170010, 400000 6170010, 400000 6170000))"
        self._shapes("clean", "Polygon?crs=EPSG:32637&field=name:string", [square], [["ok"]])
        payload = self._check("clean")
        self.assertEqual((payload["problems"], payload["suggestions"]), ({}, []))
        self.assertEqual(
            (payload["checked_features"], payload["geometry"], payload["crs"]), (1, "polygon", "EPSG:32637")
        )
        self.assertNotIn("partial", payload)
        line = get_tool_by_name("check_layer").summarize_result({}, payload)
        self.assertTrue(line.startswith(tr_n("Checked %n feature(s)", 1)), line)

    def test_a_scan_past_the_cap_says_it_is_partial(self):
        points = ["POINT (400000 6170000)", "POINT (400100 6170100)", "POINT (400200 6170200)"]
        self._shapes("many", "Point?crs=EPSG:32637", points)
        with patch.object(quality_scan, "MAX_FEATURES", 2):
            payload = self._check("many")
        self.assertEqual((payload["checked_features"], payload["partial"]), (2, True))
        self.assertIn("of 3", payload["scan_note"])

    def test_no_crs_and_a_project_in_many_crss_are_said(self):
        layer, _ = self._shapes("lost", "Point?crs=EPSG:32637", ["POINT (400000 6170000)"])
        layer.setCrs(QgsCoordinateReferenceSystem())
        self._shapes("wgs", "Point?crs=EPSG:4326", ["POINT (37.6 55.7)"])
        self._shapes("utm", "Point?crs=EPSG:32637", ["POINT (400000 6170000)"])
        payload = self._check("lost")
        self.assertEqual((payload["problems"], payload["crs"]), ({"invalid_crs": 1}, "unknown"))
        self.assertIn("3 different CRSs", payload["project_crs"])
        self.assertIn("native:reprojectlayer", payload["suggestions"][-1])

    def test_a_raster_reports_its_nodata_or_its_absence(self):
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        driver = gdal.GetDriverByName("GTiff")
        for name, nodata in (("declared", -9999.0), ("bare", None)):
            dataset = driver.Create(str(self.root / f"{name}.tif"), 4, 4, 1, gdal.GDT_Float32)
            dataset.SetGeoTransform((37.5, 0.01, 0, 55.8, 0, -0.01))
            dataset.SetProjection(srs.ExportToWkt())
            dataset.GetRasterBand(1).Fill(1.0)
            if nodata is not None:
                dataset.GetRasterBand(1).SetNoDataValue(nodata)
            dataset = None
            self.project.addMapLayer(QgsRasterLayer(str(self.root / f"{name}.tif"), name))
        declared = self._check("declared")
        self.assertEqual((declared["kind"], declared["band_count"], declared["problems"]), ("raster", 1, {}))
        self.assertEqual(declared["nodata_by_band"], [-9999.0])
        self.assertNotIn("nodata_note", declared)
        bare = self._check("bare")
        self.assertEqual((bare["nodata_by_band"], bare["problems"]), ([None], {}))
        self.assertIn("no_data_values", bare["suggestions"][0])

    def test_layout_export_produces_a_pdf_with_real_layout_items(self):
        self._run("create_layout", name="Sheet", page="a4", orientation="landscape")
        self._run(
            "add_layout_item",
            layout_name="Sheet",
            item_type="map",
            x=10,
            y=10,
            width=100,
            height=100,
            properties={"extent": self.layer.name()},
        )
        path = self.root / "sheet.pdf"
        self._run("export_layout", layout_name="Sheet", path=str(path))
        self.assertTrue(path.read_bytes().startswith(b"%PDF-"))
        self.assertGreater(path.stat().st_size, 1000)

    def test_a_layout_in_inches_and_a_moved_item_read_in_millimetres(self):
        layout = QgsPrintLayout(self.project)
        layout.initializeDefaults()
        layout.setName("inch sheet")
        layout.pageCollection().page(0).setPageSize(QgsLayoutSize(11, 17, Qgis.LayoutUnit.Inches))
        self.project.layoutManager().addLayout(layout)
        listed = get_tool_by_name("list_layouts").execute({})["layouts"]
        self.assertEqual(listed[0]["page_mm"], [279.4, 431.8])
        label = {"item_type": "label", "x": 20, "y": 20, "properties": {"text": "Title"}}
        self._run("add_layout_item", layout_name="inch sheet", **label)
        self._run("create_layout", name="sheet", page="a4")
        frame = {"x": 20, "y": 20, "width": 180, "height": 120}
        self._run("add_layout_item", layout_name="sheet", item_type="map", id="main", **frame)
        for x in (20, 25, 20):
            self._run("configure_layout_item", layout_name="sheet", item_id="main", x=x)
        items = get_tool_by_name("describe_layout").execute({"layout_name": "sheet"})["items"]
        main = next(item for item in items if item["id"] == "main")
        self.assertEqual((main["x"], main["y"], main["width"], main["height"]), (20.0, 20.0, 180.0, 120.0))

    def test_a_legend_cut_down_to_a_layer_leaves_the_project_whole(self):
        for name in ("rivers", "lakes"):
            self.project.addMapLayer(QgsVectorLayer("Point?crs=EPSG:4326", name, "memory"))
        names = {layer.name() for layer in self.project.mapLayers().values()}
        self._run("create_layout", name="Sheet", page="a4")
        sheet = {"layout_name": "Sheet", "x": 10, "y": 10}
        self._run("add_layout_item", **sheet, item_type="map", id="main", width=100, height=100)
        self._run("add_layout_item", **sheet, item_type="legend", id="key", properties={"layers": ["rivers"]})
        for shown in (["lakes"], ["rivers", "lakes"], ["rivers"]):
            _, result = self._run(
                "configure_layout_item", layout_name="Sheet", item_id="key", properties={"layers": shown}
            )
            self.assertEqual(set(result["item"]["layers"]), set(shown))
        self.assertEqual({layer.name() for layer in self.project.mapLayers().values()}, names)
        self.assertEqual({node.name() for node in self.project.layerTreeRoot().findLayers()}, names)

    def test_a_placed_map_can_be_framed_on_a_layer(self):
        self._run("create_layout", name="Sheet", page="a4")
        frame = {"x": 10, "y": 10, "width": 100, "height": 100}
        self._run("add_layout_item", layout_name="Sheet", item_type="map", id="main", **frame)
        extent = {"extent": self.layer.name()}
        self._run("configure_layout_item", layout_name="Sheet", item_id="main", properties=extent)
        shown = self.project.layoutManager().layoutByName("Sheet").itemById("main")
        self.assertTrue(shown.extent().contains(self.layer.extent()), shown.extent().toString())

    def _two_squares(self):
        layer = QgsVectorLayer("Polygon?crs=EPSG:4326&field=name:string", "blocks", "memory")
        for name, x in (("near", 0), ("far", 10)):
            feature = QgsFeature(layer.fields())
            feature.setAttributes([name])
            feature.setGeometry(QgsGeometry.fromRect(QgsRectangle(x, 0, x + 1, 1)))
            layer.dataProvider().addFeatures([feature])
        layer.updateExtents()
        self.project.addMapLayer(layer)
        return layer

    def test_a_placed_map_can_be_framed_on_one_feature(self):
        self._two_squares()
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        self._run("create_layout", name="Sheet", page="a4")
        frame = {"x": 10, "y": 10, "width": 100, "height": 100}
        self._run("add_layout_item", layout_name="Sheet", item_type="map", id="main", **frame)
        framed = {"extent": "blocks", "filter": "\"name\" = 'far'"}
        self._run("configure_layout_item", layout_name="Sheet", item_id="main", properties=framed)
        shown = self.project.layoutManager().layoutByName("Sheet").itemById("main").extent()
        self.assertTrue(shown.contains(QgsRectangle(10, 0, 11, 1)), shown.toString())
        self.assertLess(shown.width(), 1.5)
        tool = get_tool_by_name("configure_layout_item")
        missing = {"extent": "blocks", "filter": "\"name\" = 'nowhere'"}
        with self.assertRaisesRegex(ValueError, "No feature of layer 'blocks'"):
            tool.prepare({"layout_name": "Sheet", "item_id": "main", "properties": missing})

    def test_one_point_picked_by_a_filter_gets_the_area_around_it(self):
        from ai_agent.qgis_tools.common.extents import layer_extent

        layer = QgsVectorLayer("Point?crs=EPSG:32637&field=name:string", "stops", "memory")
        feature = QgsFeature(layer.fields())
        feature.setAttributes(["A"])
        feature.setGeometry(QgsGeometry.fromWkt("Point (400000 6180000)"))
        layer.dataProvider().addFeatures([feature])
        shown = layer_extent(layer, "name = 'A'")
        self.assertAlmostEqual(shown.width(), 1100, delta=1)
        self.assertAlmostEqual(shown.center().x(), 400000, delta=1)

    def test_the_layers_inside_a_file_load_from_the_listed_sources(self):
        from osgeo import gdal

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            self.addCleanup(self.project.clear)
            path = str(pathlib.Path(folder) / "city.gpkg")
            options = QgsVectorFileWriter.SaveVectorOptions()
            options.driverName = "GPKG"
            for name in ("north", "south"):
                options.layerName = name
                context = self.project.transformContext()
                QgsVectorFileWriter.writeAsVectorFormatV3(self._two_squares(), path, context, options)
                options.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
            grid = gdal.GetDriverByName("MEM").Create("", 4, 4, 1)
            grid.SetGeoTransform([0, 1, 0, 4, 0, -1])
            relief = str(pathlib.Path(folder) / "relief.gpkg")
            gdal.Translate(relief, grid, format="GPKG", creationOptions=["RASTER_TABLE=hills"])
            tool = get_tool_by_name("list_files")
            files = tool.execute({"path": folder})["files"]
            self.assertEqual(
                [(entry["name"], entry["kind"], entry["layers"]) for entry in files],
                [("city.gpkg", "vector", ["north", "south"]), ("relief.gpkg", "raster", ["hills"])],
            )
            for file, kinds in ((path, ["vector", "vector"]), (relief, ["raster"])):
                layers = tool.execute({"path": file})["layers"]
                self.assertEqual([layer["kind"] for layer in layers], kinds)
                for layer in layers:
                    _, added = self._run("add_layer", **{key: layer[key] for key in ("source", "name", "kind")})
                    self.assertEqual(added["kind"], layer["kind"])
            self.project.clear()

    def test_a_snippet_that_drops_a_layer_says_so(self):
        self.project.addMapLayer(QgsVectorLayer("Point?crs=EPSG:4326", "rivers", "memory"))
        code = "root = project.layerTreeRoot()\nroot.removeLayer(project.mapLayersByName('rivers')[0])\nprint('done')"
        _, result = self._run("run_python", code=code, intent="Trim the legend")
        self.assertEqual(result["removed_layers"], ["rivers"])
        self.assertIn("undo_last_apply", result["removed_layers_note"])
        _, result = self._run("run_python", code="print(1)", intent="Print")
        self.assertNotIn("removed_layers", result)

    def test_class_labels_carry_no_needless_digits(self):
        layer = QgsVectorLayer("Point?crs=EPSG:4326&field=big:double&field=small:double", "values", "memory")
        rows = [(5104.1, 0.011), (5887.38, 0.034), (8020.3, 0.057), (8526.0, 0.081), (17958.3, 0.092)]
        features = []
        for big, small in rows:
            feature = QgsFeature(layer.fields())
            feature.setGeometry(QgsGeometry.fromWkt("Point (1 1)"))
            feature.setAttributes([big, small])
            features.append(feature)
        layer.dataProvider().addFeatures(features)
        self.project.addMapLayer(layer)
        for field, decimals in (("big", 0), ("small", 3)):
            self._run("set_graduated", layer_name="values", field=field, classes=3)
            labels = [item.label() for item in layer.renderer().ranges()]
            self.assertEqual(len(set(labels)), 3, labels)
            longest = max(len(part.partition(".")[2]) for label in labels for part in label.split(" - "))
            self.assertLessEqual(longest, decimals, labels)

    def test_a_scale_bar_follows_its_map_to_another_scale(self):
        self._schools()
        self._run("create_layout", name="Sheet", page="a4")
        at = {"layout_name": "Sheet", "x": 10}
        self._run("add_layout_item", **at, item_type="map", y=10, id="main", width=150, height=150)
        near = {"extent": "schools", "filter": "places = 0"}
        self._run("configure_layout_item", layout_name="Sheet", item_id="main", properties=near)
        _, payload = self._run("add_layout_item", **at, item_type="scale_bar", y=180, id="bar")
        layout = self.project.layoutManager().layoutByName("Sheet")
        before = layout.itemById("bar").unitsPerSegment()
        layout.itemById("main").setScale(layout.itemById("main").scale() * 0.01)
        layout.itemById("bar").applyDefaultSize()
        small = layout.itemById("bar").unitsPerSegment()
        self.assertLess(small, before)
        _, payload = self._run("configure_layout_item", layout_name="Sheet", item_id="main", properties=near)
        self.assertEqual(layout.itemById("bar").unitsPerSegment(), before)
        self.assertGreater(payload["item"]["scale"], 0)

    def test_a_table_takes_the_size_its_rows_need(self):
        self._schools()
        self._run("create_layout", name="Sheet", page="a4")
        at = {"layout_name": "Sheet", "item_type": "table", "x": 200, "y": 10}
        shown = {"layer": "schools", "headings": ["School", "Places"], "sort_by": "places", "descending": True}
        _, payload = self._run("add_layout_item", **at, id="table", properties=shown)
        self.assertEqual((payload["rows"], payload["fields"]), (5, ["name", "places"]))
        self.assertTrue(20 < payload["height"] < 60, payload)
        layout = self.project.layoutManager().layoutByName("Sheet")
        table = layout.itemById("table").multiFrame()
        self.assertEqual([row[0] for row in table.contents()][:2], ["school 4", "school 3"])
        self.assertAlmostEqual(table.totalSize().height(), payload["height"], places=1)
        _, payload = self._run("configure_layout_item", layout_name="Sheet", item_id="table", x=150)
        self.assertEqual((payload["item"]["type"], payload["item"]["x"]), ("table", 150))
        for properties, hint in (
            ({}, "properties.layer"),
            ({"layer": "schools", "fields": ["capacity"]}, "capacity"),
            ({"layer": "schools", "headings": ["One"]}, "one per field"),
            ({"layer": "schools", "filter": '"places" > 9000'}, "no rows"),
        ):
            self.assertIn(hint, self._refusal("add_layout_item", **at, properties=properties))
        self.assertIn("table needs", self._refusal("add_layout_item", **{**at, "y": 200}, properties=shown))
        moved = {"layout_name": "Sheet", "item_id": "table", "properties": {"limit": 2}}
        self.assertIn("only moves", self._refusal("configure_layout_item", **moved))
        self._run("remove_layout_item", layout_name="Sheet", item_id="table")
        self.assertEqual((layout.multiFrames(), layout.itemById("table")), ([], None))

    def test_a_table_of_one_field_from_a_wide_layer(self):
        layer = QgsVectorLayer("Point?" + "&".join(f"field=f{index}:string" for index in range(40)), "wide", "memory")
        feature = QgsFeature(layer.fields())
        feature.setAttributes([f"value {index}" for index in range(40)])
        layer.dataProvider().addFeatures([feature] * 12)
        self.project.addMapLayer(layer)
        self._run("create_layout", name="Sheet", page="a4")
        shown = {"layer": "wide", "fields": ["f7"], "font_size": 6}
        _, payload = self._run("add_layout_item", layout_name="Sheet", item_type="table", x=10, y=10, properties=shown)
        self.assertEqual((payload["rows"], payload["fields"]), (12, ["f7"]))

    def test_a_feature_moves_by_metres_on_the_ground(self):
        for crs, wkt in (("EPSG:3857", "POINT (4187500 7509000)"), ("EPSG:4326", "POINT (37.617 55.755)")):
            with self.subTest(crs):
                name = f"stops {crs[5:]}"
                layer = self._memory(f"Point?crs={crs}&field=name:string", name, [(wkt, ["a"]), (wkt, ["b"])])
                before = next(layer.getFeatures()).geometry().asPoint()
                call, payload = self._run(
                    "update_geometry", layer_name=name, filter="name = 'a'", north_m=100, east_m=-50
                )
                moved = {feature["name"]: feature.geometry().asPoint() for feature in layer.getFeatures()}
                measure = QgsDistanceArea()
                measure.setSourceCrs(layer.crs(), self.project.transformContext())
                measure.setEllipsoid("EPSG:7030")
                self.assertAlmostEqual(measure.measureLine(before, moved["a"]), 111.803, places=1)
                self.assertTrue(moved["a"].y() > before.y() and moved["a"].x() < before.x(), payload)
                self.assertEqual((payload["changed"], moved["b"]), (1, before))
                self.assertTrue(get_tool_by_name("update_geometry").confirm_applied(call.arguments, payload))
                self._run("update_geometry", layer_name=name, filter="name = 'b'", move_to=[37.5, 55.7])
                _, read = self._run("update_geometry", layer_name=name, filter="name = 'b'", north_m=0.001)
                self.assertEqual(read["first_center_was"], [37.5, 55.7])
                query = {"layer_name": name, "filter": "name = 'a'", "fields": ["name", "$x"]}
                row = get_tool_by_name("query_layer").execute(query)["features"][0]
                self.assertAlmostEqual(row["$x"], moved["a"].x(), places=5)

    def test_neighbours_moved_together_keep_their_border(self):
        squares = [("POLYGON ((0 0, 9 0, 9 9, 0 9, 0 0))", ["a"]), ("POLYGON ((9 0, 18 0, 18 9, 9 9, 9 0))", ["b"])]
        layer = self._memory("Polygon?crs=EPSG:3857&field=name:string", "cells", squares)
        self._run("update_geometry", layer_name="cells", filter="all", east_m=1000)
        left, right = [feature.geometry() for feature in layer.getFeatures()]
        self.assertEqual(left.boundingBox().xMaximum(), right.boundingBox().xMinimum())
        turned = {"layer_name": "cells", "filter": "name = 'a'"}
        self._run("update_geometry", **turned, expression="scale($geometry, 2, 2)")
        self.assertAlmostEqual(next(layer.getFeatures()).geometry().area(), 324, places=3)
        for change, hint in (
            ({}, "one change"),
            ({"north_m": 1, "expression": "$geometry"}, "one change"),
            ({"expression": "centroid($geometry)"}, "does not fit"),
            ({"expression": "$area"}, "not a geometry"),
        ):
            self.assertIn(hint, self._refusal("update_geometry", **turned, **change))
        several = {"layer_name": "cells", "filter": "all", "move_to": [37, 55]}
        self.assertIn("matches 2", self._refusal("update_geometry", **several))
        self._memory("Polygon?crs=EPSG:4326&field=name:string", "degrees", squares)
        wide = {"layer_name": "degrees", "filter": "name = 'a'", "expression": "buffer($geometry, 500)"}
        self.assertIn("in degrees", self._refusal("update_geometry", **wide))

    def test_features_merge_into_one_of_them(self):
        rows = [
            ("POLYGON ((0 0, 9 0, 9 9, 0 9, 0 0))", ["small", 5, "x"]),
            ("POLYGON ((9.0000001 0, 29 0, 29 9, 9.0000001 9, 9.0000001 0))", ["large", 7, "y"]),
            ("POLYGON ((90 0, 99 0, 99 9, 90 9, 90 0))", ["far", None, "z"]),
        ]
        fields = "&field=name:string&field=people:integer&field=code:string"
        single = self._memory("Polygon?crs=EPSG:3857" + fields, "blocks", rows)
        apart = {"layer_name": "blocks", "filter": "name != 'small'"}
        self.assertIn("do not touch", self._refusal("merge_features", **apart))
        near = {"layer_name": "blocks", "filter": "name IN ('small', 'large')"}
        for extra, hint in (
            ({"keep": "code IN ('x', 'y')"}, "exactly one"),
            ({"sum_fields": ["name"]}, "no numbers"),
            ({"values": {"title": "x"}}, "no field"),
            ({"filter": "name = 'small'"}, "at least two"),
        ):
            self.assertIn(hint, self._refusal("merge_features", **{**near, **extra}))
        call, payload = self._run("merge_features", **near, values={"NAME": "both"}, sum_fields=["people"])
        confirm = get_tool_by_name("merge_features").confirm_applied
        self.assertTrue(confirm(call.arguments, payload))
        self.assertFalse(confirm(call.arguments, {**payload, "set": {"people": 7}}))
        self.assertEqual((payload["merged"], payload["set"]), (2, {"name": "both", "people": 12}))
        self.assertEqual(
            sorted((item["name"], item["people"], item["code"]) for item in single.getFeatures())[0], ("both", 12, "y")
        )
        self.assertEqual(sorted(round(item.geometry().area(), 3) for item in single.getFeatures()), [81, 261])
        path = self._saved(self._memory("MultiPolygon?crs=EPSG:3857" + fields, "multi", rows), "multi.gpkg", "GPKG")
        everything = {"layer_id": path.id(), "filter": "all", "keep": "name = 'small'"}
        _, payload = self._run("merge_features", **everything, sum_fields=["people"])
        self.assertEqual((payload["merged"], payload["parts"]), (3, 2))
        self.assertEqual([(item["name"], item["people"]) for item in path.getFeatures()], [("small", 12)])

    def test_a_3d_view_gets_terrain_and_a_camera(self):
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        path = str(self.root / "relief.tif")
        relief = gdal.GetDriverByName("GTiff").Create(path, 20, 20, 1, gdal.GDT_Float32)
        relief.SetGeoTransform((0, 10, 0, 200, 0, -10))
        relief.SetProjection(QgsCoordinateReferenceSystem("EPSG:3857").toWkt())
        relief.GetRasterBand(1).Fill(50)
        relief = None
        self.project.addMapLayer(QgsRasterLayer(path, "relief"))
        screen = QgsMapCanvas()
        screen.setDestinationCrs(self.project.crs())
        screen.setExtent(QgsRectangle(0, 0, 200, 200))
        iface = SimpleNamespace(mapCanvas=lambda: screen)
        views = give_3d_views(iface)
        with patch("qgis.utils.iface", iface):
            self.assertIn("flat", self._refusal("open_3d_view", exaggeration=2))
            _, payload = self._run("open_3d_view", terrain_layer="relief", exaggeration=2)
            self.assertEqual((payload["opened"], payload["terrain"], payload["exaggeration"]), (True, "relief", 2))
            self.assertEqual((views[0].look[0].z(), payload["tilt"]), (100, 50))
            # The scene's origin follows the camera: the next look still has to land on the ground.
            views[0].mapSettings().setOrigin(QgsVector3D(100, 100, 700))
            _, payload = self._run("open_3d_view", heading=90)
            self.assertEqual((views[0].look[0].x(), views[0].look[0].z()), (0, -600))
            self.assertEqual((payload["opened"], payload["heading"], views[0].look[3]), (False, 90, 270))
            _, payload = self._run("open_3d_view", terrain_layer="flat", name="Plain")
            self.assertEqual((payload["terrain"], len(views)), ("flat", 2))
            self.assertIn("tilt", self._refusal("open_3d_view", tilt=120))

    def test_polygons_rise_to_a_height_from_their_fields(self):
        square = "POLYGON (({0} 0, {1} 0, {1} 9, {0} 9, {0} 0))"
        rows = [(square.format(at, at + 9), [f"b{at}", floors]) for at, floors in ((0, "2"), (20, "5"), (40, None))]
        layer = self._memory("Polygon?crs=EPSG:3857&field=name:string&field=levels:string", "blocks", rows)
        height = 'to_real("levels") * 3'
        _, payload = self._run("set_3d_height", layer_name="blocks", height=height, color="orange")
        self.assertEqual((payload["lowest_m"], payload["highest_m"], payload["without_height"]), (6, 15, 1))
        symbol = layer.renderer3D().symbol()
        self.assertEqual(symbol.altitudeClamping(), Qgis.AltitudeClamping.Relative)
        self.assertEqual(symbol.materialSettings().diffuse().name(), "#ffa500")
        self.assertIn("not a number", self._refusal("set_3d_height", layer_name="blocks", height="name"))
        self._schools()
        self.assertIn("polygons or lines", self._refusal("set_3d_height", layer_name="schools", height="5"))

    def test_a_map_gets_a_grid_and_a_locator(self):
        self._schools()
        self._run("create_layout", name="Sheet", page="a4")
        at = {"layout_name": "Sheet", "item_type": "map", "y": 10}
        self._run("add_layout_item", **at, x=10, id="main", width=150, height=150, properties={"extent": "schools"})
        extra = {"extent": "schools", "overview_of": "main"}
        self._run("add_layout_item", **at, x=200, id="locator", width=50, height=50, properties=extra)
        layout = self.project.layoutManager().layoutByName("Sheet")
        self.assertIs(layout.itemById("locator").overview().linkedMap(), layout.itemById("main"))
        for item_id, extra, marked in (("plain", {}, False), ("linked", {"overview_of": "main"}, True)):
            wide = {"extent": "schools", **extra}
            _, payload = self._run("add_layout_item", **at, x=200, id=item_id, width=50, height=50, properties=wide)
            self.assertEqual("note" in payload, not marked, payload)
        described = get_tool_by_name("describe_layout").execute({"layout_name": "Sheet"})
        notes = [item["id"] for item in described["items"] if "note" in item]
        self.assertEqual(notes, ["plain"])
        extent = layout.itemById("main").extent()
        change = {"layout_name": "Sheet", "item_id": "main"}
        for given, labels, interval in (
            ({"interval": 0.25}, QgsLayoutItemMapGrid.DegreeMinute, 0.25),
            ({"interval": 0.0123}, QgsLayoutItemMapGrid.DecimalWithSuffix, 0.0123),
            ({"interval": 1000, "crs": "EPSG:3857"}, QgsLayoutItemMapGrid.Decimal, 1000),
        ):
            _, payload = self._run("configure_layout_item", **change, properties={"grid": given})
            grid = layout.itemById("main").grid()
            self.assertEqual((grid.annotationFormat(), grid.intervalX()), (labels, interval))
        self.assertEqual(payload["item"]["grid"], {"interval": 1000, "crs": "EPSG:3857", "labels": True})
        self.assertEqual(layout.itemById("main").extent(), extent)
        _, payload = self._run("configure_layout_item", **change, properties={"grid": True})
        self.assertTrue(0 < payload["item"]["grid"]["interval"] < 0.01, payload)
        _, payload = self._run("configure_layout_item", **change, properties={"grid": False})
        self.assertNotIn("grid", payload["item"])
        for properties, hint in (
            ({"grid": {"step": 5}}, "interval"),
            ({"grid": {"crs": "EPSG:none"}}, "EPSG:none"),
            ({"overview_of": "main"}, "another map"),
        ):
            self.assertIn(hint, self._refusal("configure_layout_item", **change, properties=properties))
        lone = {"overview_of": "main"}
        self.assertIn("needs extent", self._refusal("add_layout_item", **at, x=10, properties=lone))

    def test_an_atlas_makes_a_page_for_each_feature(self):
        self._schools()
        self._run("create_layout", name="Sheet", page="a4")
        at = {"layout_name": "Sheet", "x": 10}
        self._run("add_layout_item", **at, y=30, item_type="map", id="main", width=150, height=150)
        self._run(
            "add_layout_item", **at, y=10, item_type="label", id="t", properties={"text": "[% @atlas_pagename %]"}
        )
        atlas = {"layout_name": "Sheet", "layer_name": "schools"}
        _, payload = self._run("configure_atlas", **atlas, page_name="name", filter='"places" > 100')
        self.assertEqual(payload["atlas"], {"layer": "schools", "pages": 3, "page_name": "name", "maps": ["main"]})
        described = get_tool_by_name("describe_layout").execute({"layout_name": "Sheet"})
        self.assertEqual(described["atlas"]["pages"], 3)
        layout = self.project.layoutManager().layoutByName("Sheet")
        render = get_tool_by_name("render_layout")
        render.execute({"layout_name": "Sheet", "page": 2})
        self.assertEqual(layout.itemById("t").currentText(), "school 3")
        with self.assertRaisesRegex(ValueError, "from 1 to 3"):
            render.execute({"layout_name": "Sheet", "page": 4})
        pdf, png = str(self.root / "atlas.pdf"), str(self.root / "atlas.png")
        _, payload = self._run("export_layout", layout_name="Sheet", path=pdf)
        self.assertEqual(payload["pages"], 3)
        self.assertEqual(len(re.findall(rb"/Type\s*/Page\b", pathlib.Path(pdf).read_bytes())), 3)
        _, payload = self._run("export_layout", layout_name="Sheet", path=png)
        self.assertEqual(
            [os.path.basename(path) for path in payload["files"]], ["atlas.png", "atlas_2.png", "atlas_3.png"]
        )
        self.assertIn("already exists", self._refusal("export_layout", layout_name="Sheet", path=png))
        self.assertIn("no pages", self._refusal("configure_atlas", **atlas, filter='"places" > 9000'))
        self._run("configure_atlas", layout_name="Sheet", enabled=False)
        self.assertNotIn("atlas", get_tool_by_name("describe_layout").execute({"layout_name": "Sheet"}))
        self.assertFalse(layout.itemById("main").atlasDriven())
        self.assertIn("no atlas", self._refusal("configure_atlas", layout_name="Sheet", enabled=False))

    def test_two_unnamed_labels_in_one_batch_both_land_on_the_layout(self):
        self._run("create_layout", name="Sheet", page="a4", orientation="landscape")
        batch = WriteBatch(ToolExecutor())
        for y, text in ((8, "Title"), (30, "Subtitle")):
            label = {"layout_name": "Sheet", "item_type": "label", "x": 10, "y": y, "properties": {"text": text}}
            batch.add(ToolCall(text, "add_layout_item", label))
        results = self._applied(batch)
        self.assertTrue(all(result.ok for result in results), [result.payload for result in results])
        self.assertEqual([result.payload["id"] for result in results], ["label-1", "label-2"])
        layout = self.project.layoutManager().layoutByName("Sheet")
        self.assertEqual(layout.itemById("label-2").text(), "Subtitle")

    def _numbered(self, name, count, table=None, kind="Point"):
        layer = QgsVectorLayer(f"{kind}?crs=EPSG:3857&field=name:string&field=places:integer", name, "memory")
        shapes = {"Point": "POINT ({0} 0)", "LineString": "LINESTRING ({0} 0, {0} 9)"}
        features = []
        for index in range(count):
            feature = QgsFeature(layer.fields())
            feature.setGeometry(QgsGeometry.fromWkt(shapes[kind].format(index)))
            feature.setAttributes([f"school {index}", index * 100])
            features.append(feature)
        layer.dataProvider().addFeatures(features)
        path = str(self.root / f"{name}.gpkg")
        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName, options.layerName = "GPKG", table or name
        QgsVectorFileWriter.writeAsVectorFormatV3(layer, path, self.project.transformContext(), options)
        return path

    def _schools(self):
        layer = QgsVectorLayer(self._numbered("schools", 5), "schools", "ogr")
        self.project.addMapLayer(layer)
        return layer

    def _refusal(self, tool_name, **arguments):
        with self.assertRaises(ValueError) as caught:
            get_tool_by_name(tool_name).prepare(arguments)
        return str(caught.exception)

    def test_a_filter_shows_part_of_a_layer_and_comes_off(self):
        layer = self._schools()
        queued, payload = self._run("configure_layer", layer_name="schools", properties={"filter": '"places" > 200'})
        self.assertEqual((payload["feature_count"], layer.featureCount()), (2, 2))
        self.assertEqual(payload["feature_count_without_filter"], 5)
        tool = get_tool_by_name("configure_layer")
        self.assertTrue(tool.confirm_applied(queued.arguments, payload))
        _, payload = self._run("configure_layer", layer_name="schools", properties={"filter": ""})
        self.assertEqual((payload["feature_count"], layer.subsetString()), (5, ""))
        self.assertFalse(tool.confirm_applied(queued.arguments, payload))

    def test_a_filter_the_source_cannot_run_is_refused_and_leaves_the_layer_alone(self):
        layer = self._schools()
        layer.setSubsetString('"places" > 0')
        self.assertEqual(layer.featureCount(), 4)
        for text, reason in (
            ('"place" > 200', "Similar fields: places"),
            ('"places" > 9000', "No feature"),
            ("regexp_match(\"name\", '1')", "did not understand"),
            ('"places" >', "Could not parse"),
        ):
            with self.subTest(text=text):
                self.assertIn(
                    reason, self._refusal("configure_layer", layer_name="schools", properties={"filter": text})
                )
        self.assertEqual((layer.subsetString(), layer.featureCount()), ('"places" > 0', 4))
        layer.setSubsetString("")
        layer.startEditing()
        try:
            refused = self._refusal("configure_layer", layer_name="schools", properties={"filter": '"places" > 0'})
        finally:
            layer.rollBack()
        self.assertIn("editing mode", refused)

    def test_a_layer_moves_to_a_new_file_with_its_style_and_filter(self):
        layer = self._schools()
        layer.renderer().symbol().setColor(QColor("#123456"))
        layer.setSubsetString('"places" > 200')
        moved = self._numbered("moved", 8, table="other")
        queued, payload = self._run("configure_layer", layer_name="schools", properties={"source": moved})
        self.assertEqual((payload["feature_count"], layer.name()), (5, "schools"))
        self.assertEqual(layer.renderer().symbol().color().name(), "#123456")
        self.assertIn("moved.gpkg", layer.source())
        tool = get_tool_by_name("configure_layer")
        self.assertTrue(tool.confirm_applied(queued.arguments, payload))
        lines = self._numbered("lines", 2, kind="LineString")
        for source, reason in ((lines, "add it as a new layer"), (str(self.root / "none.gpkg"), "There is no file")):
            self.assertIn(reason, self._refusal("configure_layer", layer_name="schools", properties={"source": source}))
        self.assertIn(
            "not from a file", self._refusal("configure_layer", layer_name="points", properties={"source": moved})
        )

    def test_a_broken_layer_is_repaired_and_filtered_in_one_call(self):
        layer = self._schools()
        layer.setDataSource(str(self.root / "lost" / "schools.gpkg"), "schools", "ogr")
        self.assertFalse(layer.isValid())
        properties = {"source": self._numbered("found", 5, table="schools"), "filter": '"places" > 200'}
        _, payload = self._run("configure_layer", layer_name="schools", properties=properties)
        self.assertTrue(layer.isValid())
        self.assertEqual(payload["feature_count"], 2)

    def test_a_raster_moves_to_a_new_file_too(self):
        from osgeo import gdal

        paths = [str(self.root / name) for name in ("old.tif", "new.tif")]
        for path in paths:
            gdal.GetDriverByName("GTiff").Create(path, 4, 4, 1).SetGeoTransform([0, 1, 0, 4, 0, -1])
        layer = QgsRasterLayer(paths[0], "dem", "gdal")
        self.project.addMapLayer(layer)
        queued, payload = self._run("configure_layer", layer_name="dem", properties={"source": paths[1]})
        self.assertNotIn("feature_count", payload)
        self.assertIn("new.tif", layer.source())
        self.assertTrue(get_tool_by_name("configure_layer").confirm_applied(queued.arguments, payload))
        self.assertIn(
            "cannot be filtered", self._refusal("configure_layer", layer_name="dem", properties={"filter": "1 = 1"})
        )

    def test_a_copy_of_a_layer_keeps_its_look_and_lives_apart(self):
        layer = self._schools()
        layer.renderer().symbol().setColor(QColor("#123456"))
        self.project.layerTreeRoot().findLayer(layer.id()).setItemVisibilityChecked(False)
        queued, payload = self._run("duplicate_layer", layer_name="schools")
        copy = self.project.mapLayer(payload["layer_id"])
        self.assertEqual((copy.name(), payload["copy_of"]), ("schools 2", "schools"))
        self.assertIn("same data", payload["note"])
        self.assertEqual(copy.renderer().symbol().color().name(), "#123456")
        order = [node.layerId() for node in self.project.layerTreeRoot().children()]
        self.assertEqual(order.index(copy.id()) + 1, order.index(layer.id()))
        self.assertFalse(self.project.layerTreeRoot().findLayer(copy.id()).itemVisibilityChecked())
        self.assertTrue(get_tool_by_name("duplicate_layer").confirm_applied(queued.arguments, payload))
        layer.setSubsetString('"places" > 100')
        queued, payload = self._run("duplicate_layer", layer_name="schools", new_name="low", filter='"places" < 100')
        copy = self.project.mapLayer(payload["layer_id"])
        self.assertEqual((copy.featureCount(), layer.featureCount()), (1, 3))
        self.assertEqual((payload["feature_count"], payload["feature_count_without_filter"]), (1, 5))
        _, whole = self._run("duplicate_layer", layer_name="schools", new_name="whole", filter="")
        self.assertEqual((whole["feature_count"], layer.featureCount()), (5, 3))
        self.assertTrue(get_tool_by_name("duplicate_layer").confirm_applied(queued.arguments, payload))
        self.assertIn(
            "already in the project", self._refusal("duplicate_layer", layer_name="schools", new_name="points")
        )

    def test_a_step_for_a_layer_still_in_the_queue_never_lands_on_one_with_a_similar_name(self):
        self._schools()
        for tool, more in (("remove_layer", {}), ("export_layer", {"path": str(self.root / "all.csv")})):
            refused = self._refusal(tool, layer_name="schools (all)", **more)
            self.assertIn("Layer not found: 'schools (all)'", refused)
            self.assertIn("only after apply_now", refused)

    def test_a_table_another_layer_reads_through_a_join_is_not_removed(self):
        layer = self._schools()
        table = QgsVectorLayer("None?field=places:integer&field=pupils:integer", "pupils", "memory")
        self.project.addMapLayer(table)
        self._join(layer, table)
        refused = self._refusal("remove_layer", layer_name="pupils")
        self.assertIn("'schools' reads columns from 'pupils'", refused)
        self.assertIn("remove_join", refused)
        layer.removeJoin(table.id())
        batch = WriteBatch(ToolExecutor())
        batch.add(ToolCall("drop", "remove_layer", {"layer_name": "pupils"}))
        self._join(layer, table)
        self.assertFalse(self._applied(batch)[0].ok, "the join came after the step was queued")
        self.assertIn("pupils_pupils", [field.name() for field in layer.fields()])

    def _join(self, layer, table):
        join = QgsVectorLayerJoinInfo()
        join.setJoinLayer(table)
        join.setJoinFieldName("places")
        join.setTargetFieldName("places")
        layer.addJoin(join)

    def test_the_check_keeps_the_last_layer_the_task_made(self):
        loop = AgentLoop()
        loop._task_layers.begin()
        loop._is_verification = True
        for name in ("draft", "parks"):
            self.project.addMapLayer(QgsVectorLayer("Point?crs=EPSG:4326", name, "memory"))
        try:
            removal = [
                loop._dispatch(ToolCall(name, "remove_layer", {"layer_name": name})) for name in ("draft", "parks")
            ]
            self.assertTrue(removal[0].ok, removal[0].error)
            self.assertIn("'parks' is the only layer of this task left", removal[1].error)
            self.assertTrue(loop._dispatch(ToolCall("old", "remove_layer", {"layer_name": self.layer.name()})).ok)
            copy = {"layer_name": "parks", "new_name": "parks fixed"}
            self.assertTrue(loop._dispatch(ToolCall("new", "duplicate_layer", copy)).ok)
            replaced = loop._dispatch(ToolCall("gone", "remove_layer", {"layer_name": "parks"}))
            self.assertTrue(replaced.ok, replaced.error)
        finally:
            loop.stop()

    def test_a_filtered_layer_is_exported_whole_in_one_batch(self):
        layer = self._schools()
        layer.setSubsetString('"places" > 200')
        path = self.root / "all.csv"
        batch = WriteBatch(ToolExecutor())
        batch.add(ToolCall("off", "configure_layer", {"layer_name": "schools", "properties": {"filter": ""}}))
        batch.add(ToolCall("save", "export_layer", {"layer_name": "schools", "path": str(path)}))
        back = {"layer_name": "schools", "properties": {"filter": '"places" > 200'}}
        batch.add(ToolCall("back", "configure_layer", back))
        results = self._applied(batch)
        self.assertTrue(all(result.ok for result in results), [result.payload for result in results])
        exported = results[1]
        self.assertEqual(exported.payload["feature_count"], 5)
        self.assertTrue(get_tool_by_name("export_layer").confirm_applied(exported.call.arguments, exported.payload))
        self.assertEqual((layer.subsetString(), layer.featureCount()), ('"places" > 200', 2))

    def test_an_excel_table_reads_back_with_every_record(self):
        self._schools()
        path = str(self.root / "schools.xlsx")
        queued, payload = self._run("export_layer", layer_name="schools", path=path)
        self.assertIn("without the geometry", payload["note"])
        self.assertEqual(payload["feature_count"], 5)
        self.assertTrue(get_tool_by_name("export_layer").confirm_applied(queued.arguments, payload))

    def test_the_map_is_saved_as_a_picture_and_never_over_a_file(self):
        from qgis.gui import QgsMapCanvas

        canvas = QgsMapCanvas()
        self.addCleanup(canvas.deleteLater)
        canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        canvas.resize(400, 300)
        canvas.setLayers([self.layer])
        canvas.zoomToFullExtent()
        path = str(self.root / "map.png")
        dense = canvas.mapSettings()
        dense.setDevicePixelRatio(2)
        screen = SimpleNamespace(mapSettings=lambda: dense)
        with patch("qgis.utils.iface", SimpleNamespace(mapCanvas=lambda: screen)):
            queued, payload = self._run("save_map_image", path=path, width=800)
            self.assertIn("already exists", self._refusal("save_map_image", path=path))
        self.assertEqual(payload["width"], 800)
        self.assertAlmostEqual(payload["height"], 600, delta=5)
        self.assertEqual(QImage(path).width(), 800)
        self.assertTrue(get_tool_by_name("save_map_image").confirm_applied(queued.arguments, payload))

    def test_every_blend_mode_is_one_qgis_has(self):
        tool = get_tool_by_name("set_blend_mode")
        for mode in tool.params_schema[1]["enum"]:
            queued, payload = self._run("set_blend_mode", layer_name="points", mode=mode)
            self.assertTrue(tool.confirm_applied(queued.arguments, payload), mode)
        self.assertEqual(self.layer.blendMode(), QPainter.CompositionMode.CompositionMode_Exclusion)
        described = get_tool_by_name("describe_style").execute({"layer_name": "points"})
        self.assertEqual(described["blend_mode"], "subtract")

    def test_rules_draw_their_own_features_and_the_rest(self):
        layer = self._schools()
        rules = [
            {"filter": '"places" > 300', "label": "large", "properties": {"color": "red", "size": 6}},
            {
                "filter": '"places" >= 100 AND "places" <= 300',
                "properties": {"color": "yellow"},
                "closer_than": "1:25 000",
            },
            {"filter": "else", "label": "rest", "properties": {"color": "gray", "size": 2}},
        ]
        _, payload = self._run("set_rules", layer_name="schools", rules=rules)
        self.assertEqual(payload["features_per_rule"], [1, 3, 1])
        self.assertNotIn("not_drawn", payload)
        described = get_tool_by_name("describe_style").execute({"layer_name": "schools"})["renderer"]
        self.assertEqual(described["type"], "RuleRenderer")
        self.assertEqual([rule["label"] for rule in described["rules"]][::2], ["large", "rest"])
        self.assertEqual(described["rules"][0]["symbol"]["size"], 6)
        self.assertEqual(described["rules"][1]["closer_than"], 25000)
        made = layer.renderer().rootRule().children()
        self.assertEqual([rule.isElse() for rule in made], [False, False, True])
        _, payload = self._run("set_rules", layer_name="schools", rules=rules[:1])
        self.assertEqual((payload["features_per_rule"], payload["not_drawn"]), ([1], 4))

    def test_rules_that_would_draw_something_else_are_refused(self):
        self._schools()
        large = {"filter": '"places" > 300', "properties": {"color": "red"}}
        for rules, hint in (
            ([large, {"properties": {"color": "gray"}}], "ELSE"),
            ([{"filter": '"capacity" > 300'}], "capacity"),
            ([{**large, "color": "red"}], "properties"),
            ([{**large, "closer_than": 5000, "farther_than": 25000}], "leave no scale"),
            ([{"filter": "ELSE"}, {"filter": "ELSE"}], "Only one"),
            ([], "rules is a list"),
        ):
            self.assertIn(hint, self._refusal("set_rules", layer_name="schools", rules=rules))

    def test_the_symbol_grows_with_a_field(self):
        layer = self._schools()
        layer.startEditing()
        layer.changeAttributeValue(next(layer.getFeatures()).id(), layer.fields().indexOf("places"), None)
        layer.commitChanges()
        properties = {"color": "red", "size": 3, "size_field": "Places", "size_min": 2, "size_max": 12}
        _, payload = self._run("set_symbol", layer_name="schools", properties=properties)
        self.assertEqual(payload["applied"], ["color", "size_field", "size_max", "size_min"])
        self.assertEqual(payload["not_drawn"], 1)
        symbol = layer.renderer().symbol()
        context = build_context(layer)
        sizes = []
        for feature in layer.getFeatures('"places" IS NOT NULL'):
            context.setFeature(feature)
            sizes.append(round(symbol.dataDefinedSize().valueAsDouble(context)[0], 1))
        self.assertEqual((sizes[0], sizes[-1]), (2, 12))
        described = get_tool_by_name("describe_style").execute({"layer_name": "schools"})
        self.assertIn("places", described["renderer"]["symbol"]["size_from"])
        # The legend draws the symbol without a feature.
        self.assertEqual(symbol.dataDefinedSize().valueAsDouble(QgsExpressionContext())[0], 7)
        for given, hint in (({"size_min": 2}, "size_field"), ({"size_field": "name"}, "not numeric")):
            self.assertIn(hint, self._refusal("set_symbol", layer_name="schools", properties=given))
        roads = QgsVectorLayer(self._numbered("streets", 3, kind="LineString"), "streets", "ogr")
        self.project.addMapLayer(roads)
        self._run("set_symbol", layer_name="streets", properties={"size_field": "places"})
        self.assertTrue(roads.renderer().symbol().dataDefinedWidth().isActive())

    def test_close_points_draw_as_clusters_and_come_back(self):
        layer = self._schools()
        self._run("set_symbol", layer_name="schools", properties={"color": "#ff0000"})
        _, payload = self._run("set_clusters", layer_name="schools", radius=10, color="yellow")
        self.assertEqual((payload["radius_mm"], payload["lone_points"]), (10, "singleSymbol"))
        circle = layer.renderer().clusterSymbol()
        self.assertEqual([circle.symbolLayer(index).color().name() for index in (0, 1)], ["#ffff00", "#000000"])
        described = get_tool_by_name("describe_style").execute({"layer_name": "schools"})["renderer"]
        self.assertEqual(described["lone_points"]["symbol"]["color"], "#ff0000")
        self._run("set_clusters", layer_name="schools", radius=5)
        self.assertEqual(layer.renderer().embeddedRenderer().type(), "singleSymbol")
        self._run("set_clusters", layer_name="schools", enabled=False)
        self.assertEqual(layer.renderer().symbol().color().name(), "#ff0000")
        self.assertIn("not clustered", self._refusal("set_clusters", layer_name="schools", enabled=False))

    def test_a_layer_and_its_labels_show_only_from_a_scale(self):
        layer = self._schools()
        tool = get_tool_by_name("configure_layer")
        queued, payload = self._run("configure_layer", layer_name="schools", properties={"closer_than": "1:25000"})
        self.assertEqual((layer.isInScaleRange(24000), layer.isInScaleRange(26000)), (True, False))
        self.assertTrue(tool.confirm_applied(queued.arguments, payload))
        described = get_tool_by_name("describe_layer").execute({"layer_name": "schools"})
        self.assertEqual(described["drawn_at_scales"], {"closer_than": 25000})
        refusal = self._refusal("configure_layer", layer_name="schools", properties={"farther_than": 50000})
        self.assertIn("leave no scale", refusal)
        self._run("configure_layer", layer_name="schools", properties={"closer_than": 0})
        self.assertFalse(layer.hasScaleBasedVisibility())
        self._run("set_labels", layer_name="schools", properties={"field": "name", "closer_than": 25000})
        settings = layer.labeling().settings()
        self.assertEqual((settings.scaleVisibility, settings.minimumScale), (True, 25000))
        self._run("set_labels", layer_name="schools", properties={"bold": True})
        labels = get_tool_by_name("describe_style").execute({"layer_name": "schools"})["labeling"]
        self.assertEqual(labels["closer_than"], 25000)

    def test_a_style_goes_to_a_file_and_to_another_layer(self):
        self._schools()
        self._run("set_symbol", layer_name="schools", properties={"color": "#ff0000"})
        self._run("set_labels", layer_name="schools", properties={"field": "name"})
        path = str(self.root / "schools.qml")
        queued, payload = self._run("save_style", layer_name="schools", path=path)
        tool = get_tool_by_name("save_style")
        self.assertTrue(tool.confirm_applied(queued.arguments, payload))
        self.assertIn("overwrite", self._refusal("save_style", layer_name="schools", path=path))
        self.assertEqual(tool.safety_for({"path": path, "overwrite": True}), "destructive")
        copies = []
        for name, source in (("from file", {"path": path}), ("from layer", {"from_layer": "schools"})):
            copy = QgsVectorLayer(self._numbered(name, 3), name, "ogr")
            self.project.addMapLayer(copy)
            self._run("apply_style", layer_name=name, **source)
            copies.append((copy.name(), copy.renderer().symbol().color().name(), copy.labelsEnabled()))
        self.assertEqual(copies, [("from file", "#ff0000", True), ("from layer", "#ff0000", True)])

    def test_a_style_that_does_not_fit_is_refused(self):
        self._schools()
        streets = QgsVectorLayer(self._numbered("streets", 3, kind="LineString"), "streets", "ogr")
        other = QgsVectorLayer("Point?crs=EPSG:3857&field=kind:string", "other", "memory")
        self.project.addMapLayers([streets, other])
        self._run("set_graduated", layer_name="schools", field="places")
        junk = self.root / "junk.qml"
        junk.write_text("not a style", encoding="utf-8")
        for name, source, hint in (
            ("streets", {"from_layer": "schools"}, "geometry"),
            ("other", {"from_layer": "schools"}, "places"),
            ("schools", {"path": str(junk)}, "not a QGIS style"),
            ("schools", {"path": str(self.root / "none.qml")}, "no file"),
            ("schools", {}, "either"),
        ):
            self.assertIn(hint, self._refusal("apply_style", layer_name=name, **source))


class _Interface:
    def __init__(self):
        self.window = QMainWindow()
        self.actions = []

    def mainWindow(self):
        return self.window

    def addPluginToMenu(self, title, action):
        self.actions.append(action)

    def removePluginMenu(self, title, action):
        self.actions.remove(action)

    def addToolBarIcon(self, action):
        pass

    def removeToolBarIcon(self, action):
        pass

    def addDockWidget(self, area, dock):
        self.window.addDockWidget(area, dock)

    def removeDockWidget(self, dock):
        self.window.removeDockWidget(dock)


class SnippetHintsTest(unittest.TestCase):
    def test_pyqgis_errors_name_what_would_have_worked(self) -> None:
        layer = "QgsVectorLayer('Point?crs=EPSG:4326', 'a', 'memory')"
        for code, expected in (
            (
                f"{layer}.setBlendMode(Qgis.BlendMode.Multiply)",
                "setBlendMode(self, blendMode: QPainter.CompositionMode)",
            ),
            (f"{layer}.setBlendMod(1)", "Similar names: setBlendMode"),
            (f"a = {layer}\na.setBlendMode(QgsBlendMode.Multiply)", "Signature: setBlendMode(self, blendMode: QP"),
            ("QgsPointXY('a')", "QgsPointXY(x: float, y: float)"),
            ("QgsMapCanvas()", "It is in qgis.gui."),
            ("project.mapLayer('a').name()", "project.mapLayersByName(name)[0]"),
        ):
            with self.subTest(code):
                self.assertIn(expected, run_snippet(code)["error"])

    def test_the_map_extent_comes_in_degrees_too(self) -> None:
        project = QgsProject.instance()
        self.addCleanup(project.clear)
        project.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        view = QgsRectangle(4162651.486156, 7486598.221145, 4205558.76924, 7530848.181114)
        with patch.object(canvas_extent, "canvas_extent", return_value=view):
            west, south, east, north = canvas_extent.GetCanvasExtentTool().execute({})["bbox_wgs84"].split(",")
        for edge, expected in ((west, 37.394), (south, 55.637), (east, 37.779), (north, 55.860)):
            self.assertAlmostEqual(float(edge), expected, 2)


class PluginLifecycleTest(unittest.TestCase):
    def test_feed_popups_and_settings_work_under_real_qt(self):
        from ai_agent.ui.settings_dialog import SettingsDialog

        iface = _Interface()
        plugin = QgisAiAgentPlugin(iface)
        try:
            plugin.initGui()
            plugin.run()
            dock = plugin.dock_widget
            dock.add_user_message("Colour the <b>rivers</b>")
            dock.add_thinking_chunk("Checking the layer first.")
            dock.add_tool_message("Reading the project.")
            dock.add_stream_chunk("Half an ")
            dock.add_stream_chunk("answer")
            QCoreApplication.processEvents()
            self.assertEqual(dock.keep_stream(), "Half an answer")
            dock.conversation.add_assistant_message("**Done**: two steps.")
            dock.add_plan_message(["Colour rivers · reversible"])
            dock.add_system_message("Run stopped.")
            QCoreApplication.processEvents()

            composer = dock.composer
            composer.set_skill_source(lambda: [("osm", "OpenStreetMap", "builtin"), ("style", "Style", "builtin")])
            composer.set_layer_source(lambda: [("Main roads", "line", "layer"), ("rivers", "line", "layer")])
            composer._edit.clear()
            composer._edit.insertPlainText("/o")
            QCoreApplication.processEvents()
            self.assertFalse(composer._popup.isHidden())
            self.assertEqual(composer._popup.current_name(), "osm")
            composer._on_complete()
            self.assertEqual(composer._edit.toPlainText(), "/osm ")

            composer._edit.clear()
            composer._edit.insertPlainText("paint @ma")
            QCoreApplication.processEvents()
            self.assertFalse(composer._popup.isHidden())
            composer._on_complete()
            self.assertEqual(composer._edit.toPlainText(), 'paint @"Main roads" ')
            self.assertTrue(composer._popup.isHidden())

            dialog = SettingsDialog(dock)
            QCoreApplication.processEvents()
            dialog.reject()
            dialog.deleteLater()
            QCoreApplication.processEvents()
        finally:
            plugin.unload()
            iface.window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_plugin_builds_real_widgets_and_unloads(self):
        iface = _Interface()
        plugin = QgisAiAgentPlugin(iface)
        try:
            plugin.initGui()
            self.assertEqual(len(iface.actions), 1)
            plugin.run()
            self.assertIsNotNone(plugin.dock_widget)
            self.assertIsNotNone(plugin._orchestrator)
            QgsProject.instance().clear()
            QCoreApplication.processEvents()
            plugin.unload()
            self.assertEqual(iface.actions, [])
            self.assertIsNone(plugin._orchestrator)
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.assertEqual(iface.window.findChildren(AgentDockWidget), [])
            plugin.unload()
        finally:
            if plugin._orchestrator is not None:
                plugin.unload()
            iface.window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
