import os
import re
from contextlib import suppress
from typing import Any

from qgis.core import QgsDataSourceUri, QgsProviderRegistry

from ai_agent.qgis_tools.common.paths import check_overwrite, output_path

TEMPORARY_OUTPUT = "TEMPORARY_OUTPUT"
MEMORY_PREFIX = "memory:"
# native:alignrasters names its outputs inside the LAYERS items, not in a destination parameter.
ITEM_OUTPUT_KEY = "outputFile"
GDAL_VIRTUAL = "/vsi"
OGR_PROVIDER = "ogr"
# Processing writes "key://uri", or "key:uri" with a key of three or more characters, through that provider.
PROVIDER_URI = re.compile(r"(\w+?)://(.+)|(.{3,}?):(.*)", re.DOTALL)
TABLE_TAKEN_ERROR = (
    "Table '{table}' already exists in '{database}'. Refusing to replace it unless overwrite_outputs=true "
    "is explicitly approved. Write to another table, or ask the user before replacing it."
)
UNLISTED_ERROR = (
    "Could not list the tables of '{database}', so writing table '{table}' into it might replace one. "
    "Write to a new file, or ask the user before setting overwrite_outputs=true."
)


def destination_values(parameters: dict[str, Any], destination_names: list[str] | None = None) -> list[str]:
    selected = {str(name) for name in destination_names or []}
    values = []
    for name, value in parameters.items():
        key = str(name)
        upper = key.upper()
        named = key in selected or "OUTPUT" in upper or "DESTINATION" in upper
        for candidate in [value] if named else _item_outputs(value):
            if not isinstance(candidate, str):
                continue
            destination = candidate.strip()
            if not destination or destination.upper() == TEMPORARY_OUTPUT or destination.startswith(MEMORY_PREFIX):
                continue
            values.append(destination)
    return values


def _item_outputs(value: Any) -> list[Any]:
    if not isinstance(value, (list, tuple)):
        return []
    return [item.get(ITEM_OUTPUT_KEY) for item in value if isinstance(item, dict)]


def check_destinations(parameters: dict[str, Any], overwrite: bool, destination_names: list[str] | None = None) -> None:
    for value in destination_values(parameters, destination_names):
        provider, uri = provider_destination(value)
        if not provider:
            check_overwrite(value, overwrite)
        elif provider == OGR_PROVIDER:
            _check_ogr_table(uri, overwrite)


def database_destinations(parameters: dict[str, Any], destination_names: list[str] | None = None) -> list[str]:
    return [
        value
        for value in destination_values(parameters, destination_names)
        if provider_destination(value)[0] not in ("", OGR_PROVIDER)
    ]


def provider_destination(value: str) -> tuple[str, str]:
    match = PROVIDER_URI.fullmatch(value)
    if match is None:
        return "", value
    if match.group(1):
        return match.group(1).lower(), match.group(2)
    return match.group(3).lower(), match.group(4)


def _check_ogr_table(uri: str, overwrite: bool) -> None:
    source = QgsDataSourceUri(uri)
    database, table = str(source.database() or ""), str(source.table() or "")
    if not database:
        check_overwrite(uri, overwrite)
        return
    if overwrite or not os.path.lexists(database):
        return
    if not table:
        check_overwrite(database, overwrite)
        return
    tables = _table_names(database)
    if tables is None:
        raise ValueError(UNLISTED_ERROR.format(database=database, table=table))
    if table.casefold() in tables:
        raise ValueError(TABLE_TAKEN_ERROR.format(database=database, table=table))


def _table_names(database: str) -> set[str] | None:
    try:
        details = QgsProviderRegistry.instance().querySublayers(database)
    except Exception:
        return None
    names = {str(detail.name()).casefold() for detail in details if detail.name()}
    return names or None


def name_layer_outputs(
    parameters: dict[str, Any], layer_destinations: list[str], output_name: str
) -> tuple[dict[str, Any], str]:
    # A model names the result in OUTPUT ("memory:Roads UTM", "Roads UTM"): QGIS reads neither as the layer's name.
    named = dict(parameters)
    chosen = (output_name or "").strip()
    for name in layer_destinations:
        value = named.get(name)
        text = value.strip() if isinstance(value, str) else ""
        if text.startswith(MEMORY_PREFIX):
            chosen = chosen or text[len(MEMORY_PREFIX) :].strip()
        elif _is_bare_name(text):
            named[name] = TEMPORARY_OUTPUT
            chosen = chosen or text
    return named, chosen


def with_full_paths(parameters: dict[str, Any], destination_names: list[str]) -> dict[str, Any]:
    full = dict(parameters)
    for name in destination_names:
        value = full.get(name)
        if isinstance(value, str) and _is_file_path(value.strip()):
            full[name] = output_path(value)
    return full


def make_output_folders(parameters: dict[str, Any], destination_names: list[str]) -> None:
    # QGIS creates no folder for a new file: a vector output fails, a raster one reports success and writes nothing.
    for name in destination_names:
        value = parameters.get(name)
        path = value.split("|", 1)[0].strip() if isinstance(value, str) else ""
        on_disk = _is_file_path(path) and os.path.isabs(path) and not path.startswith(GDAL_VIRTUAL)
        if on_disk and os.path.splitext(path)[1]:
            # A folder that cannot be made is left to QGIS, which names the path it could not write.
            with suppress(OSError):
                os.makedirs(os.path.dirname(path), exist_ok=True)


def _is_file_path(text: str) -> bool:
    special = not text or text.upper() == TEMPORARY_OUTPUT or text.startswith(MEMORY_PREFIX)
    return not special and not provider_destination(text)[0]


def _is_bare_name(text: str) -> bool:
    plain = _is_file_path(text) and not os.path.isabs(text) and not os.path.splitext(text)[1]
    return plain and os.sep not in text and "/" not in text
