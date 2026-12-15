from typing import Any

from ai_agent.qgis_tools.osm.extent import canvas_bbox, parse_bbox
from ai_agent.qgis_tools.osm.load import SUBLAYERS
from ai_agent.qgis_tools.osm.selectors import SHAPE_HINT, normalize

CANVAS = "canvas"
CANVAS_WORDS = frozenset({CANVAS, "map canvas", "current extent", "current map view", "current view", "map view"})
GEOMETRY_WORDS = {"point": "points", "line": "lines", "polygon": "polygons", "multipolygons": "polygons"}
NOT_ENGLISH = "OSM keys are English, and '{key}' is not: amenity, highway, building. Translate the tag, not the place."
DEFAULT_GEOMETRY = "all"
DEFAULT_SELECTOR_NAME = "OSM selection"
QUOTES = "\"'"
TAG_SEPARATOR = "="
# Overpass has no wildcard value: the bare key already means any value.
ANY_VALUE = "*"


def selectors(params: dict[str, Any]) -> list[str]:
    raw = params.get("selectors")
    if not raw:
        return []
    if params.get("key"):
        raise ValueError("Give one of the two: key with value, or selectors — not both at once.")
    return normalize(raw)


def tag(params: dict[str, Any]) -> tuple[str, str]:
    key, value = (str(params.get(name) or "").strip().strip(QUOTES).strip() for name in ("key", "value"))
    if TAG_SEPARATOR in key:
        key, _, written = (part.strip().strip(QUOTES) for part in key.partition(TAG_SEPARATOR))
        value = value or written
    return key.lower() if key.isalpha() else key, "" if value == ANY_VALUE else value


def required_key(params: dict[str, Any]) -> str:
    key = tag(params)[0]
    if not key:
        raise ValueError(
            "Neither key nor selectors was given. The simple case is a key such as amenity "
            f"or highway. Anything harder goes through selectors. {SHAPE_HINT} "
            "A whole Overpass QL query goes to run_overpass."
        )
    if not key.isascii():
        raise ValueError(NOT_ENGLISH.format(key=key))
    return key


def geometry(params: dict[str, Any]) -> str:
    wanted = (params.get("geometry") or DEFAULT_GEOMETRY).strip().lower()
    wanted = GEOMETRY_WORDS.get(wanted, wanted)
    if wanted not in SUBLAYERS:
        raise ValueError(f"Unknown geometry '{params.get('geometry')}'. Available: {', '.join(sorted(SUBLAYERS))}.")
    return wanted


def territory(params: dict[str, Any]) -> tuple[str, tuple[float, float, float, float] | None]:
    area = (params.get("area") or "").strip()
    raw_bbox = (params.get("bbox") or "").strip()
    if area.lower() in CANVAS_WORDS and not raw_bbox:
        area, raw_bbox = "", CANVAS
    if area and raw_bbox:
        raise ValueError("Give one of the two: area or bbox — not both at once.")
    if area:
        return area, None
    if raw_bbox.lower() in CANVAS_WORDS:
        return "", canvas_bbox()
    if raw_bbox:
        return "", parse_bbox(raw_bbox)
    raise ValueError(
        "No territory was given. Pass area with a place name, or bbox — "
        f'a rectangle in degrees, or "{CANVAS}" for the current map view.'
    )


def wanted_name(params: dict[str, Any]) -> str:
    given = (params.get("name") or "").strip()
    if given:
        return given
    if params.get("selectors"):
        return DEFAULT_SELECTOR_NAME
    key, value = tag(params)
    return f"{key}={value}" if value else key or "osm"


def as_text(bbox: tuple[float, float, float, float]) -> str:
    return ",".join(f"{number:.6f}" for number in bbox)
