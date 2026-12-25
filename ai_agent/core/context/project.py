from contextlib import suppress
from typing import Any

from qgis.core import QgsProject, QgsUnitTypes

from ai_agent.qgis_tools.common.layer_meta import subset_filter
from ai_agent.qgis_tools.common.layers import (
    active_layer_name,
    crs_authid,
    feature_count_if_cheap,
    field_type_name,
    geometry_type_name,
    layer_kind,
    project_metric_crs,
)

MAX_LISTED = 12
NO_LAYERS = "Layers: none."
NO_ELLIPSOID = "NONE"
MEASURED = "Measurements: ellipsoid {0}; $length in {1}, $area in {2}, even on layers in degrees."
UNMEASURED = "Measurements: no ellipsoid; $length and $area are in layer CRS units (degrees on a geographic layer)."
METRIC_FALLBACK = " For metres, transform the geometry to {0} first; EPSG:3857 inflates sizes."
MAX_CONTEXT_FIELDS = 15
MAX_FILTER_CHARS = 120
FILTERED = "every other feature is hidden by the layer's filter {0}"


def get_project_context() -> str:
    project = QgsProject.instance()
    lines = []
    crs = project_crs(project)
    if crs:
        lines.append(f"Project CRS: {crs}.")
    active = active_layer_name()
    if active:
        lines.append(f"Active layer: {active}.")
    layers = list(project.mapLayers().values())
    if layers:
        measurement = measurement_line(project)
        if measurement:
            lines.append(measurement)
    # Only the listed layers are described: a count or a field list of the rest is paid for on every turn.
    listed = ", ".join(context_line(layer) for layer in layers[:MAX_LISTED])
    hidden = len(layers) - MAX_LISTED
    lines.append(f"Layers: {listed}{f' and {hidden} more' if hidden > 0 else ''}." if layers else NO_LAYERS)
    return "\n".join(lines)


def measurement_line(project: Any) -> str:
    try:
        ellipsoid = str(project.ellipsoid() or "").strip()
        if not ellipsoid or ellipsoid.upper() == NO_ELLIPSOID:
            metric = project_metric_crs(project)
            return UNMEASURED + (METRIC_FALLBACK.format(metric) if metric else "")
        distance = QgsUnitTypes.encodeUnit(project.distanceUnits())
        area = QgsUnitTypes.encodeUnit(project.areaUnits())
    except Exception:
        return ""
    return MEASURED.format(ellipsoid, distance, area)


def project_crs(project: Any) -> str:
    with suppress(Exception):
        authid = project.crs().authid()
        return authid.strip() if isinstance(authid, str) else ""
    return ""


def context_line(layer: Any) -> str:
    line = describe_layer_line(layer)
    shown = subset_filter(layer)
    if len(shown) > MAX_FILTER_CHARS:
        shown = shown[:MAX_FILTER_CHARS] + "…"
    fields = field_list(layer)
    extra = [FILTERED.format(shown)] if shown else []
    extra += [f"fields: {fields}"] if fields else []
    return "; ".join([line[:-1], *extra]) + ")"


def field_list(layer: Any) -> str:
    if layer_kind(layer) == "raster":
        return ""
    try:
        fields = list(layer.fields())
    except Exception:
        return ""
    shown = ", ".join(f"{field.name()}:{field_type_name(field)}" for field in fields[:MAX_CONTEXT_FIELDS])
    hidden = len(fields) - MAX_CONTEXT_FIELDS
    return f"{shown} and {hidden} more" if hidden > 0 else shown


def describe_layer_line(layer: Any) -> str:
    name = (layer.name() or "Unnamed").strip()
    kind = layer_kind(layer)
    facts = ["raster" if kind == "raster" else (geometry_type_name(layer) or "vector")]
    crs = crs_authid(layer)
    if crs:
        facts.append(crs)
    if kind != "raster":
        count = feature_count_if_cheap(layer)
        if count is not None:
            facts.append(f"{count} feature" if count == 1 else f"{count} features")
        selected = selected_count(layer)
        if selected:
            facts.append(f"{selected} selected")
    return f"{name} ({', '.join(facts)})"


def selected_count(layer: Any) -> int:
    with suppress(Exception):
        return int(layer.selectedFeatureCount())
    return 0


LAYER_ORIGIN = "layer"


def layer_choices() -> list[tuple[str, str, str]]:
    choices = []
    with suppress(Exception):
        for layer in QgsProject.instance().mapLayers().values():
            name = (layer.name() or "").strip()
            if name:
                line = describe_layer_line(layer)
                choices.append((name, line[len(name) :].strip(" ()"), LAYER_ORIGIN))
    return sorted(choices, key=lambda item: item[0].casefold())
