import os
import re
from collections.abc import Collection
from contextlib import suppress
from typing import Any

from qgis.core import (
    QgsApplication,
    QgsMapLayer,
    QgsProcessingParameterDefinition,
    QgsProject,
)

from ai_agent.qgis_tools.common.layers import feature_count_if_cheap, find_layer_by_name

DESTINATION_TYPES = {
    "filedestination",
    "folderdestination",
    "pointclouddestination",
    "rasterdestination",
    "sink",
    "vectordestination",
    "vectortiledestination",
}
LAYER_DESTINATION_TYPES = {"pointclouddestination", "rasterdestination", "sink", "vectordestination"}
LAYER_PARAMETER_TYPES = {
    "annotation",
    "layer",
    "maplayer",
    "mesh",
    "multilayer",
    "multiplelayers",
    "pointcloud",
    "raster",
    "source",
    "vector",
}
LAYER_LIST_TYPES = {"multilayer", "multiplelayers"}
PREFERRED_PROVIDER = "native:"
MAX_NEAR_IDS = 5
OUTPUT_NAME_TAKEN = (
    "A layer named '{0}' is already in the project: a later step that names it would get the old layer. "
    "Give output_name another name."
)
TEMPORARY_OUTPUT = "TEMPORARY_OUTPUT"
SOURCE_MARKS = ("/", "\\", ":", "|", "?", "=")
CRS_TYPE = "crs"
EPSG_PREFIX = "EPSG:"
MIN_ENUM_WORD = 3
MAX_LISTED_OPTIONS = 40
WORD_PATTERN = re.compile(r"\w+")
EXPRESSION_TYPE = "expression"
# A fields mapping and an aggregates list carry one expression per item, under these keys.
ITEM_EXPRESSION_KEYS = {"fields_mapping": "expression", "aggregates": "input"}
PRIMARY_OUTPUT_KEY = "OUTPUT"
EMPTY_OUTPUT_WARNING = (
    "The output layer '{name}' has no features. The step ran, but check the input filter, "
    "the extent, the CRS or the distance units before building on it."
)


def get_registry() -> Any:
    registry = QgsApplication.processingRegistry()
    if registry is None:
        raise RuntimeError("The Processing registry is not available. Check that the Processing plugin is enabled.")
    return registry


def build_search_index() -> list[tuple[Any, dict[str, str]]]:
    # Built per search (a few ms): a refreshed provider deletes the algorithm objects a cache would keep.
    return [(algorithm, _haystack(algorithm)) for algorithm in get_registry().algorithms()]


def _haystack(algorithm) -> dict[str, str]:
    try:
        tags = " ".join(algorithm.tags())
    except Exception:
        tags = ""
    identifier = (algorithm.id() or "").lower()
    return {
        "name": (algorithm.displayName() or "").lower(),
        "id": identifier,
        "bare": identifier.split(":")[-1],
        "tags": tags.lower(),
        "group": (algorithm.group() or "").lower(),
    }


def find_algorithm(algorithm_id: str) -> Any:
    wanted = (algorithm_id or "").strip()
    if not wanted:
        raise ValueError("No algorithm identifier was given.")
    algorithm = get_registry().algorithmById(wanted)
    if algorithm is not None:
        return algorithm
    same_id, same_name = _named_alike(wanted.lower())
    native = [found for found in same_name if found.id().startswith(PREFERRED_PROVIDER)]
    alike = same_id or native or same_name
    if len(alike) == 1:
        return alike[0]
    near = f" Algorithms with that name: {', '.join(found.id() for found in alike[:MAX_NEAR_IDS])}." if alike else ""
    raise ValueError(f"Algorithm not found: {wanted}.{near} Look the exact identifier up with search_processing.")


def _named_alike(lowered: str) -> tuple[list[Any], list[Any]]:
    # "native:Buffer", a bare "buffer", or the name under a provider that is not installed.
    same_id, same_name = [], []
    for algorithm in get_registry().algorithms():
        identifier = (algorithm.id() or "").lower()
        if identifier == lowered:
            same_id.append(algorithm)
        elif identifier.split(":")[-1] == lowered.split(":")[-1]:
            same_name.append(algorithm)
    return same_id, same_name


def algorithm_brief(algorithm) -> dict[str, Any]:
    return {
        "id": algorithm.id(),
        "name": algorithm.displayName(),
        "group": algorithm.group(),
        "summary": (algorithm.shortDescription() or "").strip(),
    }


def is_optional(parameter: QgsProcessingParameterDefinition) -> bool:
    try:
        return bool(parameter.flags() & QgsProcessingParameterDefinition.Flag.FlagOptional)
    except Exception:
        return False


def parameter_options(parameter) -> list[str]:
    try:
        options = parameter.options()
    except AttributeError:
        return []
    return [str(option) for option in options] if options else []


def describe_parameter(parameter: QgsProcessingParameterDefinition) -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": parameter.name(),
        "description": parameter.description(),
        "type": parameter.type(),
        "optional": is_optional(parameter),
    }
    default = _default_value(parameter)
    if default is not None:
        info["default"] = default
    options = parameter_options(parameter)
    if options and uses_static_strings(parameter):
        info["options"] = options
        info["value_hint"] = "Pass the option text itself, not its number."
    elif options:
        info["options"] = [{"value": index, "label": label} for index, label in enumerate(options)]
        info["value_hint"] = "Pass the number from the value field, not the text from label."
    return info


def uses_static_strings(parameter: Any) -> bool:
    try:
        return parameter.usesStaticStrings() is True
    except AttributeError:
        return False


def _default_value(parameter) -> Any:
    try:
        default = parameter.defaultValue()
    except Exception:
        return None
    return default if isinstance(default, (str, int, float, bool)) else None


def coerce_parameters(algorithm, arguments: dict[str, Any]) -> dict[str, Any]:
    result = dict(arguments)
    for parameter in algorithm.parameterDefinitions():
        name = parameter.name()
        param_type = str(parameter.type()).lower()
        if param_type == "enum" and name in result:
            result[name] = coerce_enum(parameter, result[name])
        elif param_type in LAYER_PARAMETER_TYPES and name in result:
            result[name] = _coerce_layer_reference(_one_layer(result[name], param_type))
        elif param_type == CRS_TYPE and name in result:
            result[name] = _coerce_crs(result[name])
        elif param_type in DESTINATION_TYPES and name not in result and _made_when_omitted(parameter, param_type):
            result[name] = TEMPORARY_OUTPUT
    return result


def _coerce_crs(value: Any) -> Any:
    code = str(value).strip()
    numeric = not isinstance(value, bool) and isinstance(value, (int, str)) and code.isdigit()
    return f"{EPSG_PREFIX}{code}" if numeric else value


def _one_layer(value: Any, param_type: str) -> Any:
    single = isinstance(value, (list, tuple)) and len(value) == 1 and param_type not in LAYER_LIST_TYPES
    return value[0] if single else value


def _made_when_omitted(parameter: Any, param_type: str) -> bool:
    if not is_optional(parameter):
        return True
    # A join's OUTPUT is optional: left out, the run would succeed and make nothing. QGIS's own dialog makes these.
    try:
        return param_type in LAYER_DESTINATION_TYPES and parameter.createByDefault() is True
    except AttributeError:
        return False


def check_parameter_names(algorithm: Any, arguments: dict[str, Any]) -> None:
    known = [parameter.name() for parameter in algorithm.parameterDefinitions()]
    unknown = [str(name) for name in arguments if name not in known]
    if unknown:
        # Processing ignores a name it does not know and runs with the default instead.
        raise ValueError(
            f"{algorithm.id()} has no parameter {', '.join(repr(name) for name in unknown)}. "
            f"Its parameters are: {', '.join(known)}. Names are case sensitive."
        )


def _acceptable(parameter: Any, value: Any) -> bool:
    # Without a context QGIS checks the value's shape only: a layer made by an earlier step still passes.
    try:
        return parameter.checkValueIsAcceptable(value) is not False
    except Exception:
        return True


def check_parameter_values(algorithm: Any, prepared: dict[str, Any]) -> None:
    for parameter in algorithm.parameterDefinitions():
        name = parameter.name()
        value = prepared.get(name)
        if _acceptable(parameter, value):
            continue
        if value is None:
            raise ValueError(
                f"{algorithm.id()} needs a value for {name} ({parameter.type()}). "
                "describe_processing shows what it takes."
            )
        raise ValueError(
            f"{algorithm.id()} does not accept {name}={value!r}: "
            + (_options_hint(parameter) or f"it takes a value of type {parameter.type()}.")
            + " describe_processing shows what it takes."
        )


def _options_hint(parameter: Any) -> str:
    options = parameter_options(parameter)[:MAX_LISTED_OPTIONS]
    if not options:
        return ""
    if uses_static_strings(parameter):
        return f"it takes one of {', '.join(repr(option) for option in options)}."
    listed = ", ".join(f"{index} = {option}" for index, option in enumerate(options))
    return f"it takes the number of one of these options: {listed}."


def expression_texts(algorithm: Any, arguments: dict[str, Any]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for parameter in algorithm.parameterDefinitions():
        name = parameter.name()
        kind = str(parameter.type()).lower()
        value = arguments.get(name)
        if kind == EXPRESSION_TYPE and isinstance(value, str):
            found.append((name, value))
        elif kind in ITEM_EXPRESSION_KEYS and isinstance(value, list):
            key = ITEM_EXPRESSION_KEYS[kind]
            found.extend(
                (name, item[key]) for item in value if isinstance(item, dict) and isinstance(item.get(key), str)
            )
    return found


def destination_parameter_names(algorithm: Any) -> list[str]:
    return [parameter.name() for parameter in algorithm.parameterDefinitions() if _is_destination(parameter)]


def layer_destination_names(algorithm: Any) -> list[str]:
    return [
        parameter.name()
        for parameter in algorithm.parameterDefinitions()
        if str(parameter.type()).lower() in LAYER_DESTINATION_TYPES
    ]


def _is_destination(parameter: Any) -> bool:
    with suppress(Exception):
        if parameter.isDestination():
            return True
    return str(parameter.type()).lower() in DESTINATION_TYPES


def _coerce_layer_reference(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [_coerce_layer_reference(item) for item in value]
    if isinstance(value, QgsMapLayer):
        return value.id()
    if not isinstance(value, str) or not value.strip():
        return value
    text = value.strip()
    layer = QgsProject.instance().mapLayer(text)
    if layer is not None:
        return layer.id()
    try:
        layer = find_layer_by_name(text)
    except ValueError as failure:
        if "ambiguous" in str(failure).lower():
            raise
        return value
    return layer.id()


def coerce_enum(parameter: Any, value: Any) -> Any:
    options = parameter_options(parameter)
    if not options:
        return value
    coerce = _static_enum_value if uses_static_strings(parameter) else _coerce_enum_value
    if isinstance(value, list):
        return [coerce(options, item) for item in value]
    return coerce(options, value)


def _static_enum_value(options: list[str], value: Any) -> Any:
    # QGIS takes these enums by their text only: an index is turned back into it.
    index = _coerce_enum_value(options, value)
    if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(options):
        return options[index]
    return value


def _coerce_enum_value(options: list[str], value: Any) -> Any:
    if isinstance(value, (bool, int)):
        return value
    text = str(value).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    lowered = text.lower()
    for index, option in enumerate(options):
        if option.lower() == lowered:
            return index
    close = [index for index, option in enumerate(options) if _reads_as(lowered, option.lower())]
    return close[0] if len(close) == 1 else value


def _reads_as(text: str, option: str) -> bool:
    # "hexagon" for "Hexagon (Polygon)", "intersects" for "intersect": only a single such option is taken.
    if len(text) < MIN_ENUM_WORD:
        return False
    longer = len(option) >= MIN_ENUM_WORD and text.startswith(option)
    return option.startswith(text) or longer or text in WORD_PATTERN.findall(option)


def resolve_layer(value: Any) -> QgsMapLayer | None:
    if isinstance(value, QgsMapLayer):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    by_id = QgsProject.instance().mapLayer(value.strip())
    if by_id is not None:
        return by_id
    try:
        return find_layer_by_name(value)
    except ValueError:
        return None


def check_layers_exist(algorithm: Any, prepared: dict[str, Any]) -> None:
    for parameter in algorithm.parameterDefinitions():
        value = prepared.get(parameter.name())
        if str(parameter.type()).lower() not in LAYER_PARAMETER_TYPES - LAYER_LIST_TYPES:
            continue
        if isinstance(value, str) and _reads_as_layer_name(value) and resolve_layer(value) is None:
            names = ", ".join(repr(layer.name()) for layer in _project_layers())
            raise ValueError(
                f"Layer not found: '{value}' for {parameter.name()}. Layers in the project: {names or 'none'}. "
                "A layer an earlier step makes is found by that step's output_name."
            )


def _reads_as_layer_name(value: str) -> bool:
    # A path, a provider URI or a memory layer definition is left to QGIS to open.
    text = value.strip()
    return bool(text) and not any(mark in text for mark in SOURCE_MARKS) and not os.path.exists(text)


def check_output_name_free(output_name: str) -> None:
    wanted = output_name.strip().lower()
    if wanted and any((layer.name() or "").strip().lower() == wanted for layer in _project_layers()):
        raise ValueError(OUTPUT_NAME_TAKEN.format(output_name.strip()))


def _project_layers() -> list[Any]:
    return list(QgsProject.instance().mapLayers().values())


def project_layer_ids() -> set[str]:
    return set(QgsProject.instance().mapLayers())


def output_layer(value: Any, layers_before: Collection[str] = ()) -> QgsMapLayer | None:
    layer = resolve_layer(value)
    if layer is not None or not isinstance(value, str) or not value.strip():
        return layer
    path = _file_path(value)
    for layer_id, candidate in QgsProject.instance().mapLayers().items():
        if layer_id not in layers_before and _file_path(candidate.source()) == path:
            return candidate
    return None


def _file_path(source: str) -> str:
    return os.path.normcase(os.path.normpath(source.split("|", 1)[0].strip()))


def loaded_layer_names(layers_before: Collection[str]) -> list[str]:
    layers = QgsProject.instance().mapLayers()
    return [layer.name() for layer_id, layer in layers.items() if layer_id not in layers_before]


def name_result_layer(result: Any, output_name: str, layers_before: Collection[str] = ()) -> str:
    if not isinstance(result, dict):
        return ""
    keys = [PRIMARY_OUTPUT_KEY] + [key for key in result if key != PRIMARY_OUTPUT_KEY]
    for key in keys:
        layer = output_layer(result.get(key), layers_before)
        # An algorithm that returns its input (select, index, zonal statistics) must not rename the user's layer.
        if layer is None or layer.id() in layers_before or QgsProject.instance().mapLayer(layer.id()) is None:
            continue
        name = (output_name or "").strip()
        if name:
            layer.setName(name)
        return str(layer.name())
    return ""


def normalize_output(value: Any) -> Any:
    if isinstance(value, QgsMapLayer):
        return {"layer_name": value.name(), "layer_id": value.id()}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [normalize_output(item) for item in value]
    if isinstance(value, dict):
        return {str(key): normalize_output(item) for key, item in value.items()}
    return str(value)


def empty_output_warnings(result: Any, layers_before: Collection[str] = ()) -> list[str]:
    if not isinstance(result, dict):
        return []
    warnings: list[str] = []
    for value in result.values():
        layer = output_layer(value, layers_before)
        if layer is None:
            continue
        if feature_count_if_cheap(layer) == 0:
            warning = EMPTY_OUTPUT_WARNING.format(name=layer.name())
            if warning not in warnings:
                warnings.append(warning)
    return warnings
