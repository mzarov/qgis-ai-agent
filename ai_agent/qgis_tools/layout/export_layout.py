import os
from typing import Any

from qgis.core import QgsLayoutExporter

from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_METADATA, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.common.paths import (
    check_overwrites,
    numbered_output_paths,
    output_path,
    outputs_safety,
)
from ai_agent.qgis_tools.layout.atlas import atlas_pages, has_atlas, page_count, show_page
from ai_agent.qgis_tools.layout.pages import find_layout

PDF = ".pdf"
PNG = ".png"
SUPPORTED = (PDF, PNG)
EXPORT_FAILED = "QGIS could not export the layout to {path} (code {code})."


class ExportLayoutTool(BaseTool):
    name = "export_layout"
    description = (
        "Export a print layout to a file on disk: PDF or PNG, chosen by the "
        "path extension. An atlas gives one PDF with all pages, or a PNG per page. "
        "This is how the finished map leaves QGIS."
    )
    skill = "layout"
    safety = SAFETY_WRITE
    egress = EGRESS_METADATA
    network_access = False
    external_effect = True
    constraints = [
        "The layout must exist",
        "The target folder must exist; the extension must be .pdf or .png",
        "An existing target is never replaced unless overwrite=true",
    ]
    examples = ["Save the layout as /maps/city.pdf", "Export the sheet to PNG"]
    params_schema = [
        {
            "name": "layout_name",
            "type": "string",
            "description": "Layout name exactly as in list_layouts",
            "required": True,
        },
        {
            "name": "path",
            "type": "string",
            "description": "Target file path ending in .pdf or .png",
            "required": True,
        },
        {
            "name": "overwrite",
            "type": "boolean",
            "description": "Replace an existing target file. Requires an additional destructive confirmation.",
            "required": False,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        layout = find_layout(params.get("layout_name") or "")
        path = _checked_path(params.get("path") or "")
        outputs = _layout_output_paths(path, layout)
        check_overwrites(outputs, bool(params.get("overwrite")))
        prepared = dict(params)
        prepared["path"] = path
        prepared["_output_paths"] = outputs
        return prepared

    def safety_for(self, params: dict[str, Any]) -> str:
        outputs = params.get("_output_paths") or [str(params.get("path") or "")]
        return outputs_safety(outputs, bool(params.get("overwrite")))

    def summarize_call(self, params: dict[str, Any]) -> str:
        name = (params.get("layout_name") or "").strip()
        path = (params.get("path") or "").strip()
        if params.get("overwrite"):
            return tr("Overwriting {0} with layout '{1}'.").format(path, name)
        return tr("Exporting layout '{0}' to {1}.").format(name, path)

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        layout = find_layout(params.get("layout_name") or "")
        path = _checked_path(params.get("path") or "")
        check_overwrites(_layout_output_paths(path, layout), bool(params.get("overwrite")))
        if has_atlas(layout):
            return _export_atlas(layout, path)
        exporter = QgsLayoutExporter(layout)
        if path.lower().endswith(PDF):
            code = exporter.exportToPdf(path, QgsLayoutExporter.PdfExportSettings())
        else:
            code = exporter.exportToImage(path, QgsLayoutExporter.ImageExportSettings())
        if code != QgsLayoutExporter.ExportResult.Success:
            raise ValueError(EXPORT_FAILED.format(path=path, code=code))
        return {"layout": layout.name(), "path": path}


def _export_atlas(layout: Any, path: str) -> dict[str, Any]:
    pages = page_count(layout)
    if path.lower().endswith(PDF):
        code, problem = QgsLayoutExporter.exportToPdf(layout.atlas(), path, QgsLayoutExporter.PdfExportSettings())
        if code != QgsLayoutExporter.ExportResult.Success:
            raise ValueError(f"{EXPORT_FAILED.format(path=path, code=code)} {problem}")
        return {"layout": layout.name(), "path": path, "pages": pages}
    targets = _layout_output_paths(path, layout)
    with atlas_pages(layout) as atlas:
        for page, target in enumerate(targets, start=1):
            show_page(layout, atlas, page)
            code = QgsLayoutExporter(layout).exportToImage(target, QgsLayoutExporter.ImageExportSettings())
            if code != QgsLayoutExporter.ExportResult.Success:
                raise ValueError(EXPORT_FAILED.format(path=target, code=code))
    return {"layout": layout.name(), "path": path, "pages": pages, "files": targets}


def _checked_path(raw: str) -> str:
    path = output_path(raw)
    if not path.lower().endswith(SUPPORTED):
        raise ValueError(f"The path must end in {' or '.join(SUPPORTED)}, got '{path}'.")
    folder = os.path.dirname(path)
    if not os.path.isdir(folder):
        raise ValueError(f"The folder '{folder}' does not exist — create it or pick another path.")
    return path


def _layout_output_paths(path: str, layout: Any) -> list[str]:
    if path.lower().endswith(PDF):
        return [path]
    try:
        sheets = int(layout.pageCollection().pageCount())
    except Exception:
        sheets = 1
    if has_atlas(layout):
        if sheets > 1:
            raise ValueError("An atlas with several sheets per feature goes to PDF, not to PNG.")
        sheets = page_count(layout)
    return numbered_output_paths(path, sheets)
