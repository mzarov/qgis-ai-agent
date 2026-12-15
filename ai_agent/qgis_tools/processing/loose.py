import re
from typing import Any

from qgis.core import QgsCoordinateReferenceSystem

from ai_agent.qgis_tools.processing.utils import (
    CRS_TYPE,
    EXTENT_TYPE,
    LAYER_LIST_TYPES,
    LAYER_PARAMETER_TYPES,
    resolve_layer,
)

DISTANCE_TYPE = "distance"
POINT_TYPE = "point"
MATRIX_TYPE = "matrix"
PROJECT_CRS = "ProjectCrs"
METRES_IN = {"m": 1.0, "meter": 1.0, "meters": 1.0, "metre": 1.0, "metres": 1.0, "km": 1000.0}
WITH_UNIT = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*([a-z]+)\s*$", re.IGNORECASE)
LIST_SEPARATOR = ","
LAYER_KEYS = ("layer_name", "layer", "source", "name")
SELECTED_ONLY = "selectedFeaturesOnly"
SELECTED_ONLY_ERROR = (
    "{name} takes a whole layer here, not its selection. Run native:saveselectedfeatures on '{layer}' first "
    "and give its output_name to {name}."
)
EXTENT_KEYS = ("xmin", "xmax", "ymin", "ymax")
CANVAS_WORDS = frozenset({"canvas", "map canvas", "current extent", "current map view", "current view", "map view"})
NO_CANVAS = "The map is not available, so {name} cannot take the current view. Give a layer name or numbers."
BAD_CRS = (
    "{name}='{value}' is not a coordinate reference system QGIS knows. "
    "Give an authority code such as EPSG:32637, or the name of a layer whose CRS is meant."
)


def rename_parameters(algorithm: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    # A model types "input" for INPUT; only a name that matches one parameter and hides no other is renamed.
    known = [parameter.name() for parameter in algorithm.parameterDefinitions()]
    renamed: dict[str, Any] = {}
    for name, value in arguments.items():
        same = [candidate for candidate in known if candidate.lower() == str(name).lower()]
        target = same[0] if name not in known and len(same) == 1 and same[0] not in arguments else name
        renamed[target] = value
    return renamed


def read_loosely(algorithm: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    result = dict(arguments)
    for parameter in algorithm.parameterDefinitions():
        name = parameter.name()
        if result.get(name) is None:
            continue
        kind = str(parameter.type()).lower()
        value = result[name]
        if kind in LAYER_PARAMETER_TYPES and isinstance(value, dict):
            result[name] = _layer_of(value, name)
        elif kind in LAYER_LIST_TYPES and isinstance(value, str) and resolve_layer(value) is None:
            result[name] = _parts(value)
        elif kind == DISTANCE_TYPE and isinstance(value, str):
            result[name] = _without_unit(value)
        elif kind == EXTENT_TYPE:
            result[name] = _extent(value, name)
        elif kind == POINT_TYPE and _is_numbers(value, 2):
            result[name] = LIST_SEPARATOR.join(str(number) for number in value)
        elif kind == MATRIX_TYPE and isinstance(value, list):
            result[name] = [cell for row in value for cell in (row if isinstance(row, list) else [row])]
    return result


def check_crs_values(algorithm: Any, arguments: dict[str, Any]) -> None:
    # Processing runs with a CRS it cannot read and returns the layer unchanged.
    for parameter in algorithm.parameterDefinitions():
        value = arguments.get(parameter.name())
        if str(parameter.type()).lower() != CRS_TYPE or not isinstance(value, str) or not value.strip():
            continue
        if value.strip() == PROJECT_CRS or resolve_layer(value) is not None:
            continue
        crs = QgsCoordinateReferenceSystem()
        crs.createFromUserInput(value.strip())
        if not crs.isValid():
            raise ValueError(BAD_CRS.format(name=parameter.name(), value=value))


def _layer_of(value: dict[str, Any], name: str) -> Any:
    layer = next((value[key] for key in LAYER_KEYS if isinstance(value.get(key), str)), None)
    if layer is None:
        return value
    if value.get(SELECTED_ONLY):
        raise ValueError(SELECTED_ONLY_ERROR.format(name=name, layer=layer))
    return layer


def _parts(text: str) -> list[str]:
    return [part.strip() for part in text.split(LIST_SEPARATOR) if part.strip()]


def _without_unit(text: str) -> Any:
    found = WITH_UNIT.match(text)
    factor = METRES_IN.get(found.group(2).lower()) if found else None
    return float(found.group(1)) * factor if found and factor else text


def _extent(value: Any, name: str) -> Any:
    if isinstance(value, dict) and all(_is_number(value.get(key)) for key in EXTENT_KEYS):
        return LIST_SEPARATOR.join(str(value[key]) for key in EXTENT_KEYS)
    if isinstance(value, str) and value.strip().lower() in CANVAS_WORDS:
        return _canvas(name)
    return value


def _canvas(name: str) -> str:
    try:
        from qgis.utils import iface

        canvas = iface.mapCanvas()
        extent, crs = canvas.extent(), canvas.mapSettings().destinationCrs()
        numbers = (extent.xMinimum(), extent.xMaximum(), extent.yMinimum(), extent.yMaximum())
        return f"{LIST_SEPARATOR.join(str(number) for number in numbers)} [{crs.authid()}]"
    except Exception:
        raise ValueError(NO_CANVAS.format(name=name)) from None


def _is_numbers(value: Any, count: int) -> bool:
    return isinstance(value, list) and len(value) == count and all(_is_number(item) for item in value)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
