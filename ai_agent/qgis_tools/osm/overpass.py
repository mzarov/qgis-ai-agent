import re
from typing import Any

from qgis.core import QgsSettings

from ai_agent.config.connectors import disabled_connectors

DEFAULT_ENDPOINT = "https://overpass-api.de/api/interpreter"
FALLBACK_ENDPOINTS = (
    "https://maps.vk.com/osm/tools/overpass/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
SETTINGS_KEY = "ai_agent/overpass_url"
CONNECTOR = "openstreetmap"
TURNED_OFF = (
    "The OpenStreetMap connector is turned off in Settings → Connectors, so Overpass is not contacted. "
    "Tell the user; they can turn it on there, or work with data already in the project."
)
QUERY_TIMEOUT_SEC = 90
ELEMENTS = ("node", "way", "relation")
AREA_NAME_KEYS = ("name", "name:en", "int_name")
PLACE_SEPARATOR = ","
OUTER_BINDING = "(area.outer)"
RECURSE_DOWN = "(._;>;);"
AREA_BINDING = "(area.searchArea)"
# "cafe|restaurant" and "cafe, restaurant" mean either value; an exact match of that text finds nothing.
VALUE_SEPARATORS = re.compile(r"\s*[|,]\s*")
PLAIN_VALUE = re.compile(r"[a-z0-9_:-]+")
GEOMETRY_ELEMENTS = {
    "points": ("node",),
    "lines": ("way",),
    "polygons": ("way", "relation"),
    "all": ELEMENTS,
}


def require_connector() -> None:
    if CONNECTOR in disabled_connectors():
        raise ValueError(TURNED_OFF)


def endpoint() -> str:
    try:
        stored = QgsSettings().value(SETTINGS_KEY, DEFAULT_ENDPOINT, type=str)
    except Exception:
        stored = ""
    return (stored or DEFAULT_ENDPOINT).strip()


def endpoints() -> tuple[str, ...]:
    # The mirrors stand in for the public server only: a server the user set is the one they chose.
    chosen = endpoint()
    return (chosen, *FALLBACK_ENDPOINTS) if chosen == DEFAULT_ENDPOINT else (chosen,)


def build_query(
    key: str = "",
    value: str = "",
    area: str = "",
    bbox: tuple[float, float, float, float] | None = None,
    geometry: str = "all",
    selectors: list[str] | None = None,
    area_id: int = 0,
) -> str:
    statements = selectors or _from_tag(key, value, geometry)
    if area_id:
        return _wrapped(statements, _area_id_header(area_id), AREA_BINDING)
    if area:
        return _wrapped(statements, _area_header(area), AREA_BINDING)
    if bbox is None:
        raise ValueError("No search territory was given: either area or bbox is required.")
    return _wrapped(statements, _bbox_header(bbox), "")


def _from_tag(key: str, value: str, geometry: str) -> list[str]:
    selector = _selector(key, value)
    return [f"{element}{selector}" for element in GEOMETRY_ELEMENTS.get(geometry, ELEMENTS)]


def _wrapped(statements: list[str], header: str, binding: str) -> str:
    body = "\n".join(f"  {statement}{binding};" for statement in statements)
    return f"{header}(\n{body}\n);\n{RECURSE_DOWN}\nout body;"


def _area_header(area: str) -> str:
    head = f"[out:xml][timeout:{QUERY_TIMEOUT_SEC}];\n"
    parts = [part.strip() for part in area.split(PLACE_SEPARATOR) if part.strip()]
    if len(parts) < 2:
        return f"{head}(\n{_named_areas(area)}\n)->.searchArea;\n"
    # "Berlin, Germany" is no area's name: it is read as the first part inside the last one.
    inside = _named_areas(parts[0], OUTER_BINDING)
    return f"{head}(\n{_named_areas(parts[-1])}\n)->.outer;\n(\n{_named_areas(area)}\n{inside}\n)->.searchArea;\n"


def _named_areas(name: str, binding: str = "") -> str:
    clean = _escaped(name)
    return "\n".join(f'  area["{key}"="{clean}"]{binding};' for key in AREA_NAME_KEYS)


def _area_id_header(area_id: int) -> str:
    return f"[out:xml][timeout:{QUERY_TIMEOUT_SEC}];\narea(id:{int(area_id)})->.searchArea;\n"


def _bbox_header(bbox: tuple[float, float, float, float]) -> str:
    west, south, east, north = bbox
    return f"[out:xml][timeout:{QUERY_TIMEOUT_SEC}][bbox:{south:.6f},{west:.6f},{north:.6f},{east:.6f}];\n"


def _selector(key: str, value: str) -> str:
    clean_key = _escaped(key)
    if not clean_key:
        raise ValueError("No OSM key was given, for example amenity or highway.")
    if not value:
        return f'["{clean_key}"]'
    several = [part for part in VALUE_SEPARATORS.split(_escaped(value)) if part]
    if len(several) > 1 and all(PLAIN_VALUE.fullmatch(part) for part in several):
        return f'["{clean_key}"~"^({"|".join(several)})$"]'
    return f'["{clean_key}"="{_escaped(value)}"]'


def _escaped(text: Any) -> str:
    return str(text or "").strip().replace("\\", "").replace('"', "")
