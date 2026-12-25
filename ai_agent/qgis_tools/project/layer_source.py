import os
from typing import Any

from qgis.core import QgsExpression, QgsProviderRegistry, QgsVectorLayer

from ai_agent.qgis_tools.common.editing import OPEN_EDITS
from ai_agent.qgis_tools.common.expressions import compile_expression
from ai_agent.qgis_tools.common.layers import enum_name
from ai_agent.qgis_tools.common.paths import same_path
from ai_agent.qgis_tools.common.values import suggest_fields

MEMORY = "memory"
FILE_PROVIDERS = ("ogr", "gdal", "delimitedtext")


def checked_filter(layer: Any, text: str) -> str:
    if not isinstance(layer, QgsVectorLayer) or not layer.dataProvider().supportsSubsetString():
        raise ValueError(f"Layer '{layer.name()}' cannot be filtered: only vector layers with a table behind them can.")
    if layer.isEditable():
        raise ValueError(OPEN_EDITS.format(name=layer.name()))
    if not text:
        return ""
    compile_expression(text, "filter", layer)
    stored = [field.name() for field in layer.dataProvider().fields()]
    known = {name.lower() for name in stored}
    # SQLite reads an unknown quoted name as a text value, and the filter then silently keeps every record.
    missing = [name for name in QgsExpression(text).referencedColumns() if name.lower() not in known]
    if missing:
        raise ValueError(f"The filter needs fields stored in the source. {suggest_fields(missing, stored)}")
    if layer.providerType() != MEMORY:
        probe = opened(layer, layer.source())
        if _refused(probe, text):
            raise ValueError(_not_understood(layer, text))
        if probe.featureCount() == 0:
            raise ValueError(f"No feature of layer '{layer.name()}' matches {text}, so the layer would go empty.")
    return text


def apply_filter(layer: Any, text: str) -> None:
    before = layer.subsetString()
    if _refused(layer, text):
        layer.setSubsetString(before)
        raise ValueError(_not_understood(layer, text))


def counts(layer: Any) -> dict[str, int]:
    shown = {"feature_count": int(layer.featureCount())}
    if layer.subsetString() and layer.providerType() != MEMORY:
        whole = opened(layer, layer.source())
        whole.setSubsetString("")
        shown["feature_count_without_filter"] = int(whole.featureCount())
    return shown


def checked_source(layer: Any, raw: str) -> str:
    registry = QgsProviderRegistry.instance()
    provider = layer.providerType()
    if provider not in FILE_PROVIDERS:
        raise ValueError(
            f"Layer '{layer.name()}' comes from '{provider}', not from a file, so it has no path to change."
        )
    given = {} if os.path.exists(os.path.expanduser(raw)) else registry.decodeUri(provider, raw)
    path = os.path.expanduser(str(given.get("path") or raw))
    if not os.path.exists(path):
        raise ValueError(f"There is no file '{path}' on disk. list_files shows what its folder holds.")
    parts = {**registry.decodeUri(provider, layer.source()), "path": path}
    if given.get("layerName"):
        parts["layerName"] = given["layerName"]
    source = registry.encodeUri(provider, parts)
    if not isinstance(layer, QgsVectorLayer):
        return source
    found = opened(layer, source)
    if not found.isValid():
        source = path
        found = opened(layer, source)
        if not found.isValid() or len(found.dataProvider().subLayers()) > 1:
            raise ValueError(
                f"'{path}' has no layer '{parts.get('layerName') or ''}'. "
                "Take the source of the right one from list_files."
            )
    if layer.isValid() and found.geometryType() != layer.geometryType():
        kinds = [enum_name(item.geometryType()).lower() for item in (found, layer)]
        raise ValueError(
            f"'{path}' holds {kinds[0]} features and layer '{layer.name()}' draws {kinds[1]}: add it as a new layer."
        )
    return source


def opened(layer: Any, source: str) -> Any:
    if not isinstance(layer, QgsVectorLayer):
        return layer
    return QgsVectorLayer(source, layer.name(), layer.providerType())


def apply_source(layer: Any, source: str) -> list[str]:
    vector = isinstance(layer, QgsVectorLayer)
    before = [field.name() for field in layer.dataProvider().fields()] if vector and layer.isValid() else []
    layer.setDataSource(source, layer.name(), layer.providerType())
    if not layer.isValid():
        raise ValueError(f"QGIS could not open '{source}' for layer '{layer.name()}'.")
    after = {field.name() for field in layer.fields()} if vector else set()
    return [name for name in before if name not in after]


def reads_from(layer: Any, source: str) -> bool:
    registry, provider = QgsProviderRegistry.instance(), layer.providerType()
    paths = [str(registry.decodeUri(provider, uri).get("path") or "") for uri in (layer.source(), source)]
    return bool(layer.isValid()) and same_path(*paths)


def _refused(layer: Any, text: str) -> bool:
    # OGR says yes to broken SQL and only then fails to count the features.
    return not layer.setSubsetString(text) or int(layer.featureCount()) < 0


def _not_understood(layer: Any, text: str) -> str:
    return (
        f"The source of layer '{layer.name()}' did not understand the filter {text}. "
        "It takes plain comparisons of its own fields: =, <, >, LIKE, IN, IS NULL, AND, OR."
    )
