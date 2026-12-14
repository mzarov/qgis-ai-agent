from typing import Any

from qgis.core import Qgis, QgsProject

PAGE_SIZES_MM = {
    "a5": (148.0, 210.0),
    "a4": (210.0, 297.0),
    "a3": (297.0, 420.0),
    "a2": (420.0, 594.0),
    "letter": (215.9, 279.4),
}
PORTRAIT = "portrait"
LANDSCAPE = "landscape"
ORIENTATIONS = (PORTRAIT, LANDSCAPE)
DEFAULT_PAGE = "a4"
DEFAULT_ORIENTATION = LANDSCAPE
MM = Qgis.LayoutUnit.Millimeters
MM_DECIMALS = 1


def layout_manager() -> Any:
    return QgsProject.instance().layoutManager()


def find_layout(name: str) -> Any:
    wanted = (name or "").strip()
    layout = layout_manager().layoutByName(wanted) if wanted else None
    if layout is None:
        layouts = list(layout_manager().printLayouts())
        same = [item for item in layouts if str(item.name()).strip().lower() == wanted.lower()]
        if len(same) == 1:
            return same[0]
        hint = ", ".join(f"'{item.name()}'" for item in layouts) or "the project has no layouts"
        raise ValueError(
            f"Layout not found: '{wanted}'. Available: {hint}. "
            "A layout created in this run exists only once applied: call apply_now first."
        )
    return layout


def layout_names() -> list[str]:
    try:
        return [item.name() for item in layout_manager().printLayouts()]
    except Exception:
        return []


def page_size_mm(page: str, orientation: str) -> tuple[float, float]:
    wanted = (page or DEFAULT_PAGE).strip().lower()
    if wanted not in PAGE_SIZES_MM:
        raise ValueError(f"Unknown page size '{page}'. Available: {', '.join(sorted(PAGE_SIZES_MM))}.")
    direction = (orientation or DEFAULT_ORIENTATION).strip().lower()
    if direction not in ORIENTATIONS:
        raise ValueError(f"Unknown orientation '{orientation}'. Available: {', '.join(ORIENTATIONS)}.")
    width, height = PAGE_SIZES_MM[wanted]
    if direction == LANDSCAPE:
        return height, width
    return width, height


def current_page_mm(layout: Any) -> tuple[float, float]:
    try:
        size = in_mm(layout, layout.pageCollection().page(0).pageSize())
        return round(float(size.width()), MM_DECIMALS), round(float(size.height()), MM_DECIMALS)
    except Exception:
        return PAGE_SIZES_MM[DEFAULT_PAGE]


def in_mm(layout: Any, measured: Any) -> Any:
    # A size or a position keeps the unit it was made in: a Letter page from the QGIS UI is in inches.
    if measured.units() == MM:
        return measured
    return layout.renderContext().measurementConverter().convert(measured, MM)
