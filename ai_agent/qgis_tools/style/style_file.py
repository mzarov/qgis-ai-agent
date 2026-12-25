import os
from typing import Any

from qgis.core import QgsMapLayer, QgsReadWriteContext, QgsRenderContext, QgsVectorLayer
from qgis.PyQt.QtXml import QDomDocument

from ai_agent.qgis_tools.common.layers import geometry_type_name, layer_kind

SUFFIX = ".qml"
VECTOR_ROOT, RASTER_ROOT = "renderer-v2", "pipe"
ALL_COLUMNS = "#!allattributes!#"
CATEGORY = QgsMapLayer.StyleCategory
# A style can also carry forms and actions, whose Python runs later: only the looks are taken.
APPEARANCE = CATEGORY.Symbology | CATEGORY.Symbology3D | CATEGORY.Labeling | CATEGORY.Rendering | CATEGORY.Diagrams


def style_of_layer(layer: Any) -> QDomDocument:
    document = QDomDocument()
    problem = layer.exportNamedStyle(document, QgsReadWriteContext(), APPEARANCE)
    if problem:
        raise ValueError(f"QGIS could not read the style of layer '{layer.name()}': {problem}")
    return document


def style_of_file(path: str) -> QDomDocument:
    if not os.path.isfile(path):
        raise ValueError(f"There is no file '{path}' on disk. list_files shows what its folder holds.")
    document = QDomDocument()
    with open(path, encoding="utf-8", errors="replace") as handle:
        document.setContent(handle.read())
    root = document.documentElement()
    if root.isNull() or root.tagName() != "qgis":
        raise ValueError(f"'{path}' is not a QGIS style file ({SUFFIX}).")
    return document


def check_fits(layer: Any, document: QDomDocument) -> None:
    root = document.documentElement()
    vector = isinstance(layer, QgsVectorLayer)
    # QGIS takes a raster's style for a vector layer, reports success and changes nothing.
    if root.firstChildElement(VECTOR_ROOT if vector else RASTER_ROOT).isNull():
        raise ValueError(f"The style holds no {layer_kind(layer)} styling, so it does not fit layer '{layer.name()}'.")
    if not vector:
        return
    trial = layer.clone()
    apply_style(trial, document)
    missing = _missing_fields(trial)
    if missing:
        raise ValueError(
            f"The style is built on fields that layer '{layer.name()}' does not have: {', '.join(missing)}. "
            "Its features would not be drawn as meant."
        )


def apply_style(layer: Any, document: QDomDocument) -> None:
    done, problem = layer.importNamedStyle(document, APPEARANCE)
    if not done:
        kind = geometry_type_name(layer) or layer_kind(layer)
        raise ValueError(f"The style does not fit layer '{layer.name()}' ({kind}): {problem}")


def _missing_fields(layer: QgsVectorLayer) -> list[str]:
    renderer = layer.renderer()
    used = set(renderer.usedAttributes(QgsRenderContext())) if renderer is not None else set()
    fields = layer.fields()
    return sorted(name for name in used if name and name != ALL_COLUMNS and fields.lookupField(name) < 0)
