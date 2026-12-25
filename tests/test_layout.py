import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from qgis.core import QgsVectorLayer

from ai_agent.qgis_tools.common import extents as extents_module
from ai_agent.qgis_tools.common import paths as paths_module
from ai_agent.qgis_tools.layout import add_layout_item as add_module
from ai_agent.qgis_tools.layout import configure_layout_item as configure_module
from ai_agent.qgis_tools.layout import export_layout as export_module
from ai_agent.qgis_tools.layout import items, pages
from ai_agent.qgis_tools.layout import map_view as map_view_module
from ai_agent.qgis_tools.layout.add_layout_item import AddLayoutItemTool
from ai_agent.qgis_tools.layout.configure_layout_item import ConfigureLayoutItemTool
from ai_agent.qgis_tools.layout.describe import describe_item
from ai_agent.qgis_tools.layout.export_layout import ExportLayoutTool, _checked_path
from ai_agent.qgis_tools.layout.items import north_arrow_path


class PageSizeTest(unittest.TestCase):
    def test_portrait_and_landscape_swap_the_sides(self):
        self.assertEqual(pages.page_size_mm("a4", "portrait"), (210.0, 297.0))
        self.assertEqual(pages.page_size_mm("a4", "landscape"), (297.0, 210.0))

    def test_defaults_are_a4_landscape(self):
        self.assertEqual(pages.page_size_mm("", ""), (297.0, 210.0))

    def test_unknown_page_lists_the_presets(self):
        with self.assertRaises(ValueError) as caught:
            pages.page_size_mm("b5", "")
        self.assertIn("a4", str(caught.exception))

    def test_unknown_orientation_is_refused(self):
        with self.assertRaises(ValueError):
            pages.page_size_mm("a4", "diagonal")


class Rect:
    def __init__(self, x, y, w, h):
        self._values = (x, y, w, h)

    def x(self):
        return self._values[0]

    def y(self):
        return self._values[1]

    def width(self):
        return self._values[2]

    def height(self):
        return self._values[3]

    def units(self):
        return pages.MM


class ItemMixin:
    def __init__(self, item_id, rect=(0, 0, 10, 10)):
        self._id = item_id
        self._rect = Rect(*rect)
        self._moved = None
        self._text = "old"

    def id(self):
        return self._id

    def setId(self, item_id):
        self._id = item_id

    def positionWithUnits(self):
        return self._rect

    def sizeWithUnits(self):
        return Rect(0, 0, self._rect.width(), self._rect.height())

    def layout(self):
        return None

    def text(self):
        return self._text

    def setText(self, text):
        self._text = text

    def attemptMove(self, point):
        self._moved = point

    def attemptResize(self, size):
        pass


def _fake_class(kind_class):
    return type("Fake", (ItemMixin, kind_class), {})


class FakeLayout:
    def __init__(self, layout_items=(), page=(297.0, 210.0)):
        self._items = list(layout_items)
        self._page = page

    def name(self):
        return "Лист"

    def items(self):
        return list(self._items)

    def addLayoutItem(self, item):
        self._items.append(item)

    def removeLayoutItem(self, item):
        self._items.remove(item)

    def pageCollection(self):
        page = self._page

        class Size:
            def width(self):
                return page[0]

            def height(self):
                return page[1]

            def units(self):
                return pages.MM

        class Page:
            def pageSize(self):
                return Size()

        class Collection:
            def page(self, index):
                return Page()

        return Collection()


def _map_item(item_id="map-1"):
    from qgis.core import QgsLayoutItemMap

    return _fake_class(QgsLayoutItemMap)(item_id)


def _label_item(item_id="title"):
    from qgis.core import QgsLayoutItemLabel

    return _fake_class(QgsLayoutItemLabel)(item_id, rect=(10, 8, 100, 12))


class ItemsTest(unittest.TestCase):
    def test_an_item_and_a_page_read_their_frame_in_millimetres(self):
        described = describe_item(_label_item())
        self.assertEqual([described[key] for key in ("x", "y", "width", "height")], [10, 8, 100, 12])
        self.assertEqual(pages.current_page_mm(FakeLayout(page=(215.94, 279.41))), (215.9, 279.4))

    def test_auto_id_counts_past_taken_names(self):
        layout = FakeLayout([_map_item("map-1")])
        self.assertEqual(items.unique_item_id(layout, "map", ""), "map-2")

    def test_duplicate_explicit_id_is_refused(self):
        layout = FakeLayout([_map_item("map-1")])
        with self.assertRaises(ValueError):
            items.unique_item_id(layout, "map", "map-1")

    def test_missing_item_lists_the_known_ids(self):
        layout = FakeLayout([_map_item("map-1")])
        with self.assertRaises(ValueError) as caught:
            items.find_item(layout, "legend-1")
        self.assertIn("map-1", str(caught.exception))

    def test_items_made_in_the_designer_are_addressed_by_their_uuid(self):
        first, second = _label_item(""), _label_item("")
        first.uuid, second.uuid = (lambda: "{uuid-1}"), (lambda: "{uuid-2}")
        layout = FakeLayout([first, second])
        self.assertEqual(describe_item(second)["id"], "{uuid-2}")
        self.assertIs(items.find_item(layout, "{uuid-2}"), second)
        with self.assertRaisesRegex(ValueError, "item_id is empty.*uuid-1"):
            items.find_item(layout, "")

    def test_out_of_page_frame_is_refused_with_the_page_size(self):
        layout = FakeLayout()
        with self.assertRaises(ValueError) as caught:
            items.check_bounds(layout, 250.0, 10.0, 100.0, 50.0)
        self.assertIn("297", str(caught.exception))

    def test_linked_map_requires_a_map(self):
        with self.assertRaises(ValueError) as caught:
            items.linked_map(FakeLayout(), {})
        self.assertIn("add a map item first", str(caught.exception))


class AddItemTest(unittest.TestCase):
    def setUp(self):
        self.tool = AddLayoutItemTool()
        self.saved = add_module.find_layout
        add_module.find_layout = lambda name: FakeLayout()

    def tearDown(self):
        add_module.find_layout = self.saved

    def test_label_without_text_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            self.tool.prepare({"layout_name": "Лист", "item_type": "label", "x": 10, "y": 10})
        self.assertIn("properties.text", str(caught.exception))

    def test_unknown_type_lists_the_available(self):
        with self.assertRaises(ValueError) as caught:
            self.tool.prepare({"layout_name": "Лист", "item_type": "compass", "x": 0, "y": 0})
        self.assertIn("map", str(caught.exception))

    def test_missing_coordinates_are_a_clear_error(self):
        with self.assertRaises(ValueError) as caught:
            self.tool.prepare({"layout_name": "Лист", "item_type": "map"})
        self.assertIn("millimetres", str(caught.exception))

    def test_defaults_fill_the_size(self):
        prepared = self.tool.prepare({"layout_name": "Лист", "item_type": "map", "x": 10, "y": 20})
        self.assertEqual(prepared["width"], items.DEFAULT_SIZES_MM["map"][0])

    def test_two_unnamed_labels_queued_together_both_apply(self):
        layout = FakeLayout()
        add_module.find_layout = lambda name: layout
        label = {"layout_name": "Лист", "item_type": "label", "x": 10}
        texts = ((8, "A"), (30, "B"))
        queued = [self.tool.prepare({**label, "y": y, "properties": {"text": text}}) for y, text in texts]
        with patch.dict(add_module.TYPE_CLASSES, {"label": type(_label_item())}):
            applied = [self.tool.execute(params)["id"] for params in queued]
        self.assertEqual(applied, ["label-1", "label-2"])
        with self.assertRaisesRegex(ValueError, "'label-1' already exists"):
            self.tool.prepare({**label, "y": 50, "id": "label-1", "properties": {"text": "C"}})

    def test_bad_scale_bar_style_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            self.tool.prepare(
                {
                    "layout_name": "Лист",
                    "item_type": "scale_bar",
                    "x": 10,
                    "y": 10,
                    "properties": {"style": "fancy"},
                }
            )
        self.assertIn("single_box", str(caught.exception))

    def test_summary_never_raises(self):
        self.assertTrue(self.tool.summarize_call({}).strip())


class ConfigureItemTest(unittest.TestCase):
    def setUp(self):
        self.tool = ConfigureLayoutItemTool()
        self.layout = FakeLayout([_label_item("title")])
        self.saved_layout = configure_module.find_layout
        configure_module.find_layout = lambda name: self.layout

    def tearDown(self):
        configure_module.find_layout = self.saved_layout

    def test_nothing_to_change_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            self.tool.prepare({"layout_name": "Лист", "item_id": "title"})
        self.assertIn("Nothing to change", str(caught.exception))

    def test_partial_move_keeps_the_other_coordinates(self):
        prepared = self.tool.prepare({"layout_name": "Лист", "item_id": "title", "x": 20})
        self.assertEqual(prepared["item_id"], "title")

    def test_text_change_lands_on_the_label(self):
        result = self.tool.execute(
            {"layout_name": "Лист", "item_id": "title", "properties": {"text": "Новый заголовок"}}
        )
        self.assertEqual(result["item"]["text"], "Новый заголовок")

    def test_font_size_alone_is_not_applied_to_a_map(self):
        self.layout = FakeLayout([_map_item("map-1")])
        with self.assertRaisesRegex(ValueError, "font_size do not apply to a map"):
            self.tool.prepare({"layout_name": "Лист", "item_id": "map-1", "properties": {"font_size": 20}})

    def test_properties_of_another_kind_are_refused(self):
        with self.assertRaisesRegex(ValueError, "title do not apply to a label"):
            self.tool.prepare({"layout_name": "Лист", "item_id": "title", "properties": {"title": "Legend"}})
        with self.assertRaisesRegex(ValueError, "positive"):
            self.tool.prepare({"layout_name": "Лист", "item_id": "title", "properties": {"font_size": "big"}})

    def test_legend_layers_are_a_list_of_names(self):
        for wrong in ("districts", []):
            with self.assertRaisesRegex(ValueError, "list of layer names"):
                items.legend_layers({"layers": wrong})
        self.assertEqual(items.legend_layers({"title": "Legend"}), [])

    def test_a_failing_property_leaves_the_item_where_it_was(self):
        item = self.layout.items()[0]
        with (
            patch.object(configure_module, "apply_label_text", side_effect=RuntimeError("font failure")),
            self.assertRaisesRegex(RuntimeError, "font failure"),
        ):
            self.tool.execute(
                {"layout_name": "Лист", "item_id": "title", "x": 30, "properties": {"text": "New", "font_size": 12}}
            )
        self.assertIsNone(item._moved)


class NorthArrowPathTest(unittest.TestCase):
    def test_the_folder_that_holds_the_arrow_wins(self):
        with tempfile.TemporaryDirectory() as profile, tempfile.TemporaryDirectory() as bundled:
            arrow = os.path.join(bundled, "arrows", "NorthArrow_02.svg")
            os.makedirs(os.path.dirname(arrow))
            open(arrow, "w").close()
            with patch("ai_agent.qgis_tools.layout.items.QgsApplication.svgPaths", return_value=[profile, bundled]):
                self.assertEqual(north_arrow_path("simple"), arrow)


class NamedLayout:
    def __init__(self, name):
        self._name = name

    def name(self):
        return self._name


class LayoutManager:
    def __init__(self, names):
        self.layouts = [NamedLayout(name) for name in names]

    def layoutByName(self, name):
        return next((layout for layout in self.layouts if layout.name() == name), None)

    def printLayouts(self):
        return list(self.layouts)


class FindLayoutTest(unittest.TestCase):
    def _find(self, names, wanted):
        with patch.object(pages, "layout_manager", lambda: LayoutManager(names)):
            return pages.find_layout(wanted)

    def test_a_name_in_another_letter_case_finds_its_layout(self):
        self.assertEqual(self._find(["City Map", "Overview"], "city map").name(), "City Map")
        self.assertEqual(self._find(["Map", "map"], "map").name(), "map")

    def test_an_ambiguous_or_missing_name_lists_the_layouts(self):
        with self.assertRaisesRegex(ValueError, "Layout not found: 'MAP'. Available: 'Map', 'map'"):
            self._find(["Map", "map"], "MAP")
        with self.assertRaisesRegex(ValueError, "the project has no layouts.*apply_now first"):
            self._find([], "Poster")


class ExportPathTest(unittest.TestCase):
    def test_wrong_extension_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            _checked_path(os.path.join(tempfile.gettempdir(), "map.svg"))
        self.assertIn(".pdf", str(caught.exception))

    def test_missing_folder_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            _checked_path("/no/such/folder/map.pdf")
        self.assertIn("does not exist", str(caught.exception))

    def test_valid_pdf_path_passes(self):
        path = os.path.join(tempfile.gettempdir(), "map.pdf")
        self.assertEqual(_checked_path(path), path)

    def test_a_bare_file_name_lands_beside_the_project(self):
        with tempfile.TemporaryDirectory() as folder:
            project = type("Project", (), {"homePath": lambda self: folder})()
            holder = type("ProjectHolder", (), {"instance": staticmethod(lambda: project)})
            with patch.object(paths_module, "QgsProject", holder):
                self.assertEqual(_checked_path("map.pdf"), os.path.join(folder, "map.pdf"))
                with self.assertRaisesRegex(ValueError, "does not exist"):
                    _checked_path("missing/map.pdf")

    def test_an_unsaved_project_exports_to_the_home_folder(self):
        home = os.path.expanduser("~")
        self.assertEqual(_checked_path("map.png"), os.path.join(home, "map.png"))
        self.assertEqual(_checked_path("~/map.pdf"), os.path.join(home, "map.pdf"))

    def test_summary_never_raises(self):
        saved = export_module.find_layout
        export_module.find_layout = lambda name: FakeLayout()
        try:
            self.assertTrue(ExportLayoutTool().summarize_call({}).strip())
        finally:
            export_module.find_layout = saved


class MapCreationTest(unittest.TestCase):
    def setUp(self):
        self.layout = FakeLayout()
        self.item = Mock()
        self.item.id.return_value = "map-1"
        self.extent = object()
        self.tool = AddLayoutItemTool()
        self.params = {"layout_name": "Sheet", "item_type": "map", "x": 10, "y": 10}
        for target, value in (
            ("find_layout", lambda _: self.layout),
            ("map_view", lambda _: (self.extent, None)),
        ):
            replacement = patch.object(add_module, target, value)
            replacement.start()
            self.addCleanup(replacement.stop)
        replacement = patch.dict(add_module.TYPE_CLASSES, {"map": lambda _: self.item})
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_map_is_sized_before_zoom_and_added_once(self):
        events = []
        self.item.zoomToExtent.side_effect = lambda extent: events.append("zoom")
        with patch.object(add_module, "place", side_effect=lambda *args: events.append("place")):
            self.tool.execute(self.params)
        self.assertEqual(events, ["place", "zoom"])
        self.assertEqual(self.layout.items(), [self.item])

    def test_invalid_extent_fails_before_adding_any_item(self):
        with patch.object(add_module, "map_view", side_effect=ValueError("no spatial features")):
            for operation in (self.tool.prepare, self.tool.execute):
                with self.subTest(operation=operation.__name__), self.assertRaises(ValueError):
                    operation(self.params)
        self.assertEqual(self.layout.items(), [])
        self.item.setId.assert_not_called()

    def test_placement_failure_removes_the_new_item(self):
        with (
            patch.object(add_module, "place", side_effect=RuntimeError("placement failed")),
            self.assertRaisesRegex(RuntimeError, "placement failed"),
        ):
            self.tool.execute(self.params)
        self.assertEqual(self.layout.items(), [])

    def test_zoom_failure_removes_the_new_item(self):
        self.item.zoomToExtent.side_effect = RuntimeError("zoom failed")
        self.item.setExtent.side_effect = RuntimeError("extent failed")
        with self.assertRaisesRegex(RuntimeError, "extent failed"):
            self.tool.execute(self.params)
        self.assertEqual(self.layout.items(), [])

    def test_zoom_uses_fallback_when_supported_by_the_item(self):
        self.item.zoomToExtent.side_effect = RuntimeError("zoom failed")
        self.tool.execute(self.params)
        self.item.setExtent.assert_called_once_with(self.extent)
        self.assertEqual(self.layout.items(), [self.item])

    def test_page_bounds_are_rechecked_before_execution(self):
        with self.assertRaisesRegex(ValueError, "sticks out"):
            self.tool.execute({**self.params, "x": 1000})
        self.assertEqual(self.layout.items(), [])

    def test_map_uses_the_crs_of_its_resolved_extent(self):
        crs = object()
        with patch.object(add_module, "map_view", return_value=(self.extent, crs)):
            self.tool.execute(self.params)
        self.item.setCrs.assert_called_once_with(crs)


class Bounds:
    def __init__(self, xmin, ymin, xmax, ymax):
        self.values = xmin, ymin, xmax, ymax

    def xMinimum(self):
        return self.values[0]

    def yMinimum(self):
        return self.values[1]

    def xMaximum(self):
        return self.values[2]

    def yMaximum(self):
        return self.values[3]

    def width(self):
        return self.xMaximum() - self.xMinimum()

    def height(self):
        return self.yMaximum() - self.yMinimum()

    def isEmpty(self):
        return self.width() <= 0 or self.height() <= 0


class ExtentLayer(QgsVectorLayer):
    def __init__(self, extent, crs, features):
        self.bounds = extent
        self.coordinate_system = crs
        self.features = features
        self.spatial = True

    def extent(self):
        return self.bounds

    def crs(self):
        return self.coordinate_system

    def isSpatial(self):
        return self.spatial

    def featureCount(self):
        return len(self.features)

    def getFeatures(self):
        return iter(self.features)


class MapExtentTest(unittest.TestCase):
    def setUp(self):
        self.crs = Mock()
        self.crs.isValid.return_value = True
        self.crs.isGeographic.return_value = False
        feature = Mock()
        feature.hasGeometry.return_value = True
        feature.geometry.return_value.isEmpty.return_value = False
        self.layer = ExtentLayer(Bounds(0, 0, 100, 0), self.crs, [feature])
        self.project = Mock()
        self.project.crs.return_value = self.crs
        holder = Mock()
        holder.instance.return_value = self.project
        for target, value in (
            ("find_layer_by_name", lambda _: self.layer),
            ("QgsProject", holder),
            ("QgsRectangle", Bounds),
        ):
            replacement = patch.object(map_view_module, target, value)
            replacement.start()
            self.addCleanup(replacement.stop)
        padded = patch.object(extents_module, "QgsRectangle", Bounds)
        padded.start()
        self.addCleanup(padded.stop)

    def test_horizontal_features_receive_nonzero_height(self):
        extent, crs = map_view_module.map_view({"extent": "points"})
        self.assertGreater(extent.height(), 0)
        self.assertEqual((extent.xMinimum(), extent.xMaximum()), (0, 100))
        self.assertLess(extent.yMinimum(), 0)
        self.assertGreater(extent.yMaximum(), 0)
        self.assertIs(crs, self.crs)

    def test_single_point_at_origin_receives_a_valid_extent(self):
        self.layer.bounds = Bounds(0, 0, 0, 0)
        extent, _ = map_view_module.map_view({"extent": "point"})
        self.assertFalse(extent.isEmpty())
        self.assertEqual(extent.xMinimum(), -extent.xMaximum())
        self.assertEqual(extent.yMinimum(), -extent.yMaximum())

    def test_empty_nonspatial_and_geometryless_layers_still_fail(self):
        for invalid in ("empty", "nonspatial", "geometryless"):
            with self.subTest(invalid=invalid):
                feature = Mock()
                feature.hasGeometry.return_value = False
                self.layer.features = [] if invalid == "empty" else [feature]
                self.layer.spatial = invalid != "nonspatial"
                with self.assertRaisesRegex(ValueError, "no spatial features"):
                    map_view_module.map_view({"extent": "points"})

    def test_a_filter_needs_a_layer_to_pick_from(self):
        for properties in ({"filter": "\"name\" = 'A'"}, {"extent": "canvas", "filter": "1"}):
            with self.assertRaisesRegex(ValueError, "filter needs extent"):
                map_view_module.map_view(properties)

    def test_source_extent_is_transformed_to_the_project_crs(self):
        target = Mock()
        target.isValid.return_value = True
        self.project.crs.return_value = target
        transformed = Bounds(1000, 2000, 3000, 4000)
        transform = Mock()
        transform.transformBoundingBox.return_value = transformed
        with patch.object(map_view_module, "QgsCoordinateTransform", return_value=transform) as factory:
            extent, crs = map_view_module.map_view({"extent": "points"})
        factory.assert_called_once_with(self.crs, target, self.project)
        self.assertFalse(transform.transformBoundingBox.call_args.args[0].isEmpty())
        self.assertIs(extent, transformed)
        self.assertIs(crs, target)

    def test_source_crs_is_used_if_the_project_has_none(self):
        target = Mock()
        target.isValid.return_value = False
        self.project.crs.return_value = target
        _, crs = map_view_module.map_view({"extent": "points"})
        self.assertIs(crs, self.crs)


if __name__ == "__main__":
    unittest.main()
