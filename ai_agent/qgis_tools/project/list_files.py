import os
from typing import Any

from qgis.core import QgsProviderRegistry, QgsWkbTypes

from ai_agent.i18n import tr, tr_n
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_READ, BaseTool
from ai_agent.qgis_tools.common.paths import project_home
from ai_agent.qgis_tools.project.add_layer import RASTER, RASTER_SUFFIXES, VECTOR

TABLE = "table"
PROJECT = "project"
VECTOR_SUFFIXES = (
    ".shp",
    ".gpkg",
    ".geojson",
    ".json",
    ".kml",
    ".kmz",
    ".gpx",
    ".gml",
    ".tab",
    ".mif",
    ".dxf",
    ".fgb",
    ".parquet",
    ".sqlite",
    ".gdb",
)
TABLE_SUFFIXES = (".csv", ".tsv", ".txt", ".xlsx", ".xls", ".ods", ".dbf")
PROJECT_SUFFIXES = (".qgz", ".qgs")
KINDS = {
    **dict.fromkeys(VECTOR_SUFFIXES, VECTOR),
    **dict.fromkeys(RASTER_SUFFIXES, RASTER),
    **dict.fromkeys(TABLE_SUFFIXES, TABLE),
    **dict.fromkeys(PROJECT_SUFFIXES, PROJECT),
}
# These hold several layers in one file.
CONTAINER_SUFFIXES = (".gpkg", ".gdb", ".sqlite", ".kml", ".kmz", ".gpx", ".xlsx", ".xls", ".ods")
FOLDER_FORMATS = (".gdb",)
FILE_PROVIDERS = ("ogr", "gdal")
MAX_FILES = 60
MAX_FOLDERS = 30
MAX_OPENED = 15
MAX_LAYERS = 40
TOO_BROAD = "'{0}' holds the user's whole home folder. Ask the user which folder the data is in."
NETWORK_SHARE = (
    "'{0}' is on a network share, which this tool opens only beside the project. Ask the user for the full file path."
)


class ListFilesTool(BaseTool):
    name = "list_files"
    description = (
        "Look on disk without loading anything. A folder: its map data, tables and QGIS projects, with the layers "
        "inside each GeoPackage. One file: its layers with the source and kind for add_layer. "
        "Not recursive; files of other kinds are only counted."
    )
    skill = "project"
    safety = SAFETY_READ
    egress = EGRESS_METADATA
    external_effect = False
    network_access = False
    constraints = ["Only a folder or file the user named, or the project's own folder"]
    examples = ["Load the data from /data/city", "What layers are inside city.gpkg?"]
    params_schema = [
        {
            "name": "path",
            "type": "string",
            "description": "Folder or file. The project's folder when omitted.",
            "required": False,
        },
    ]

    def summarize_call(self, params: dict[str, Any]) -> str:
        path = str(params.get("path") or "").strip()
        return tr("Looking at the files in {0}.").format(path) if path else tr("Looking at the project's folder.")

    def summarize_result(self, params: dict[str, Any], payload: dict[str, Any]) -> str:
        if "layers" in payload:
            return tr_n("%n layer(s)", len(payload["layers"]))
        return tr_n("%n file(s)", len(payload.get("files") or []) + int(payload.get("files_omitted") or 0))

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        path = _wanted_path(str(params.get("path") or "").strip())
        if not os.path.exists(path):
            raise ValueError(f"There is nothing at '{path}' on disk. Check the path.")
        if os.path.isdir(path) and _suffix(path) not in FOLDER_FORMATS:
            return _folder(path)
        return _file(path)


def _wanted_path(raw: str) -> str:
    home = project_home()
    if not raw and not home:
        raise ValueError("The project is not saved, so it has no folder. Give the path the user named.")
    path = os.path.normpath(os.path.join(home or os.path.expanduser("~"), os.path.expanduser(raw)))
    if _foreign_share(path, home):
        raise ValueError(NETWORK_SHARE.format(path))
    if _contains(path, os.path.expanduser("~")):
        raise ValueError(TOO_BROAD.format(path))
    return path


def _foreign_share(path: str, home: str) -> bool:
    # Windows signs in to a share when a file on it is touched, so an unconfirmed read must not pick the server.
    share = os.path.splitdrive(path)[0]
    return share.startswith(("\\\\", "//")) and share.lower() != os.path.splitdrive(home)[0].lower()


def _contains(folder: str, path: str) -> bool:
    outer, inner = (os.path.normcase(os.path.realpath(item)) for item in (folder, path))
    return inner == outer or inner.startswith(outer.rstrip(os.sep) + os.sep)


def _folder(path: str) -> dict[str, Any]:
    try:
        names = sorted((name for name in os.listdir(path) if not name.startswith(".")), key=str.lower)
    except OSError as failure:
        raise ValueError(f"The folder '{path}' cannot be read: {failure.strerror or failure}.") from None
    shapefiles = {_stem(name) for name in names if _suffix(name) == ".shp"}
    data, folders, others = [], [], 0
    for name in names:
        suffix = _suffix(name)
        if os.path.isdir(os.path.join(path, name)) and suffix not in FOLDER_FORMATS:
            folders.append(name)
        elif suffix in KINDS and not (suffix == ".dbf" and _stem(name) in shapefiles):
            data.append(name)
        elif _stem(name.removesuffix(".xml")) not in shapefiles:
            others += 1
    result: dict[str, Any] = {"folder": path, "files": _described_files(path, data[:MAX_FILES])}
    if len(data) > MAX_FILES:
        result["files_omitted"] = len(data) - MAX_FILES
    if folders:
        result["subfolders"] = folders[:MAX_FOLDERS]
    if len(folders) > MAX_FOLDERS:
        result["subfolders_omitted"] = len(folders) - MAX_FOLDERS
    if others:
        result["other_files"] = others
    return result


def _described_files(folder: str, names: list[str]) -> list[dict[str, Any]]:
    described = []
    opened = 0
    for name in names:
        entry: dict[str, Any] = {"name": name, "kind": KINDS[_suffix(name)]}
        if _suffix(name) in CONTAINER_SUFFIXES and opened < MAX_OPENED:
            opened += 1
            layers = _sublayers(os.path.join(folder, name))
            if layers and all(_is_raster(layer) for layer in layers):
                entry["kind"] = RASTER
            entry["layers"] = [layer.name() for layer in layers[:MAX_LAYERS]]
            if len(layers) > MAX_LAYERS:
                entry["layers_omitted"] = len(layers) - MAX_LAYERS
        described.append(entry)
    return described


def _file(path: str) -> dict[str, Any]:
    kind = KINDS.get(_suffix(path))
    if kind == PROJECT:
        raise ValueError(f"'{path}' is a QGIS project, not a data file. The user opens it from the Project menu.")
    layers = _sublayers(path)
    if not layers:
        raise ValueError(f"QGIS found no layers in '{path}': it is empty, damaged or not a data file.")
    result: dict[str, Any] = {"file": path, "layers": [_described_layer(layer) for layer in layers[:MAX_LAYERS]]}
    if len(layers) > MAX_LAYERS:
        result["layers_omitted"] = len(layers) - MAX_LAYERS
    return result


def _described_layer(layer: Any) -> dict[str, Any]:
    if _is_raster(layer):
        return {"name": layer.name(), "kind": RASTER, "source": layer.uri()}
    return {
        "name": layer.name(),
        "kind": VECTOR,
        "geometry": QgsWkbTypes.displayString(layer.wkbType()),
        "source": layer.uri(),
    }


def _is_raster(layer: Any) -> bool:
    return layer.providerKey() == "gdal"


def _sublayers(path: str) -> list[Any]:
    found = QgsProviderRegistry.instance().querySublayers(path)
    return [layer for layer in found if layer.providerKey() in FILE_PROVIDERS]


def _suffix(name: str) -> str:
    return os.path.splitext(name)[1].lower()


def _stem(name: str) -> str:
    return os.path.splitext(name)[0].lower()
