from typing import Any

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_READ, BaseTool
from ai_agent.qgis_tools.layout.atlas import describe_atlas
from ai_agent.qgis_tools.layout.describe import describe_item
from ai_agent.qgis_tools.layout.items import layout_items
from ai_agent.qgis_tools.layout.pages import current_page_mm, find_layout

OVERLAP_NOTE = (
    "Positions and sizes are in millimetres from the top-left page corner. "
    "To judge the visual result, call render_layout if it is in your tool list; "
    "otherwise check margins and overlaps from these numbers."
)


class DescribeLayoutTool(BaseTool):
    name = "describe_layout"
    description = (
        "Show the contents of a print layout: page size and every item with its "
        "id, type, position and size in millimetres, and its atlas. Call it before moving or "
        "changing items."
    )
    skill = "layout"
    safety = SAFETY_READ
    egress = EGRESS_METADATA
    external_effect = False
    network_access = False
    constraints = ["The layout must exist (see list_layouts)"]
    examples = ["What is on the A4 layout?", "Where does the legend sit?"]
    params_schema = [
        {
            "name": "layout_name",
            "type": "string",
            "description": "Layout name exactly as in list_layouts",
            "required": True,
        },
    ]

    def summarize_call(self, params: dict[str, Any]) -> str:
        name = (params.get("layout_name") or "").strip()
        return tr("Reading layout '{0}'.").format(name)

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layout = find_layout(params.get("layout_name") or "")
        width, height = current_page_mm(layout)
        items = [describe_item(item) for item in layout_items(layout)]
        return {
            "name": layout.name(),
            "page_mm": [width, height],
            "items": items,
            "item_count": len(items),
            **describe_atlas(layout),
            "note": OVERLAP_NOTE,
        }
