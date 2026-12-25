from typing import Any

from qgis.core import QgsMapRendererParallelJob

FALLBACK_RATIO = 0.75


def require_canvas() -> Any:
    try:
        from qgis.utils import iface

        canvas = iface.mapCanvas()
    except Exception:
        canvas = None
    if canvas is None:
        raise ValueError("The map is not available: the plugin is running without a QGIS window.")
    return canvas


def height_for(settings: Any, width: int) -> int:
    try:
        size = settings.outputSize()
        ratio = float(size.height()) / float(size.width())
    except Exception:
        ratio = FALLBACK_RATIO
    if not 0.1 <= ratio <= 10.0:
        ratio = FALLBACK_RATIO
    return max(1, int(width * ratio))


def rendered(settings: Any) -> Any:
    job = QgsMapRendererParallelJob(settings)
    job.start()
    job.waitForFinished()
    return job.renderedImage()
