import ntpath
import os
import pathlib
import tempfile
import unittest
from unittest import mock

import tests  # noqa: F401
from ai_agent.qgis_tools.base import SAFETY_READ
from ai_agent.qgis_tools.project import add_layer, list_files


class Sublayer:
    def __init__(self, name, uri, provider="ogr"):
        self._name, self._uri, self._provider = name, uri, provider

    def name(self):
        return self._name

    def uri(self):
        return self._uri

    def providerKey(self):
        return self._provider

    def wkbType(self):
        return 3


class ListFilesTest(unittest.TestCase):
    def setUp(self):
        self.tool = list_files.ListFilesTool()
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.folder = os.path.join(self.home, "city")
        os.makedirs(os.path.join(self.folder, "old"))
        os.makedirs(os.path.join(self.folder, "base.gdb"))
        self.inside = {"green.gpkg": ["parks", "benches"], "base.gdb": ["plots"]}
        registry = mock.Mock()
        registry.instance.return_value.querySublayers = self._sublayers
        wkb = mock.Mock()
        wkb.displayString.return_value = "Polygon"
        self.enterContext(mock.patch.object(add_layer, "QgsProviderRegistry", registry))
        for name, value in (
            ("QgsWkbTypes", wkb),
            ("project_home", lambda: self.project),
        ):
            self.enterContext(mock.patch.object(list_files, name, value))
        self.enterContext(mock.patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home}))
        self.project = ""

    def _sublayers(self, path):
        layers = [Sublayer(name, f"{path}|layername={name}") for name in self.inside.get(os.path.basename(path), [])]
        return [*layers, Sublayer("mesh", path, "mdal")]

    def _touch(self, *names):
        for name in names:
            with open(os.path.join(self.folder, name), "w", encoding="utf-8") as handle:
                handle.write("x")

    def test_a_file_of_several_layers_is_not_added_by_its_path_alone(self):
        self._touch("green.gpkg", "one.gpkg")
        self.inside["one.gpkg"] = ["parks", "layer_styles"]
        green, one = (os.path.join(self.folder, name) for name in ("green.gpkg", "one.gpkg"))
        tool = add_layer.AddLayerTool()
        with mock.patch.object(add_layer, "layer_names", return_value=[]):
            named = tool.prepare({"source": green, "name": "Benches"})
            self.assertEqual((named["source"], named["name"]), (f"{green}|layername=benches", "Benches"))
            for params in ({"source": green}, {"source": green, "name": "City"}):
                with self.assertRaisesRegex(ValueError, "holds 2 layers: 'parks', 'benches'"):
                    tool.prepare(params)
            self.assertEqual(tool.prepare({"source": one})["source"], one)

    def test_it_reads_without_a_confirmation(self):
        self.assertEqual(self.tool.safety, SAFETY_READ)

    def test_a_folder_shows_its_data_and_only_counts_the_rest(self):
        self._touch("green.gpkg", "roads.shp", "roads.dbf", "roads.shx", "roads.shp.xml", "codes.dbf")
        self._touch("dem.tif", "people.csv", "town.qgz", "contract.pdf", ".hidden.gpkg")
        result = self.tool.execute({"path": self.folder})
        self.assertEqual(
            [(entry["name"], entry["kind"]) for entry in result["files"]],
            [
                ("base.gdb", "vector"),
                ("codes.dbf", "table"),
                ("dem.tif", "raster"),
                ("green.gpkg", "vector"),
                ("people.csv", "table"),
                ("roads.shp", "vector"),
                ("town.qgz", "project"),
            ],
        )
        self.assertEqual(result["files"][3]["layers"], ["parks", "benches"])
        self.assertEqual((result["subfolders"], result["other_files"]), (["old"], 1))
        self.assertNotIn("contract", str(result))

    def test_a_long_folder_says_what_it_left_out(self):
        self._touch(*(f"sheet{index:03}.tif" for index in range(list_files.MAX_FILES + 4)))
        result = self.tool.execute({"path": self.folder})
        self.assertEqual((len(result["files"]), result["files_omitted"]), (list_files.MAX_FILES, 5))

    def test_a_file_gives_the_source_of_each_layer(self):
        self._touch("green.gpkg", "broken.gpkg", "town.qgz")
        path = os.path.join(self.folder, "green.gpkg")
        layers = self.tool.execute({"path": path})["layers"]
        self.assertEqual(
            [layer["source"] for layer in layers], [f"{path}|layername=parks", f"{path}|layername=benches"]
        )
        for name, reason in (("broken.gpkg", "no layers"), ("town.qgz", "QGIS project"), ("gone.gpkg", "nothing at")):
            with self.subTest(name), self.assertRaisesRegex(ValueError, reason):
                self.tool.execute({"path": os.path.join(self.folder, name)})

    def test_the_whole_home_folder_is_not_listed(self):
        for path in (self.home, "~", os.path.dirname(self.home), pathlib.Path(self.home).anchor, self.home + os.sep):
            with self.subTest(path), self.assertRaisesRegex(ValueError, "whole home folder"):
                self.tool.execute({"path": path})

    def test_a_network_share_is_opened_only_beside_the_project(self):
        self.enterContext(mock.patch.object(list_files.os.path, "splitdrive", ntpath.splitdrive))
        home = r"\\files\gis\city"
        for path, foreign in ((r"\\other\x\data", True), (r"\\FILES\gis\roads", False), (r"D:\data", False)):
            with self.subTest(path):
                self.assertEqual(list_files._foreign_share(path, home), foreign)
        self.enterContext(mock.patch.object(list_files, "_foreign_share", return_value=True))
        with self.assertRaisesRegex(ValueError, "network share"):
            self.tool.execute({"path": self.folder})

    def test_no_path_means_the_project_folder(self):
        with self.assertRaisesRegex(ValueError, "not saved"):
            self.tool.execute({})
        self.project = self.folder
        self.assertEqual(self.tool.execute({})["folder"], os.path.normpath(self.folder))
        self.assertEqual(self.tool.execute({"path": "old"})["folder"], os.path.join(self.folder, "old"))


if __name__ == "__main__":
    unittest.main()
