from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from ai_agent.qgis_tools.layout.items import ITEM_MAP, item_handle, item_kind, layout_items

MAX_PAGES = 200
PAGE_NEEDED = "This layout is an atlas of {pages} pages: page is a number from 1 to {pages}, got {page}."


def has_atlas(layout: Any) -> bool:
    try:
        atlas = layout.atlas()
        return atlas.enabled() is True and atlas.coverageLayer() is not None
    except Exception:
        return False


def page_count(layout: Any) -> int:
    return int(layout.atlas().updateFeatures())


def describe_atlas(layout: Any) -> dict[str, Any]:
    if not has_atlas(layout):
        return {}
    atlas = layout.atlas()
    driven = [item_handle(item) for item in layout_items(layout) if item_kind(item) == ITEM_MAP and item.atlasDriven()]
    return {
        "atlas": {
            "layer": atlas.coverageLayer().name(),
            "pages": page_count(layout),
            "page_name": atlas.pageNameExpression(),
            "maps": driven,
        }
    }


def show_page(layout: Any, atlas: Any, page: int) -> None:
    pages = page_count(layout)
    if not 1 <= page <= pages or not atlas.seekTo(page - 1):
        raise ValueError(PAGE_NEEDED.format(pages=pages, page=page))


@contextmanager
def atlas_pages(layout: Any) -> Iterator[Any]:
    atlas = layout.atlas()
    if not atlas.beginRender():
        raise ValueError(f"The atlas of layout '{layout.name()}' has no pages: its layer holds no matching features.")
    try:
        yield atlas
    finally:
        atlas.endRender()
