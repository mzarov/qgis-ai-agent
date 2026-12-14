import re
from typing import Any

from qgis.PyQt.QtGui import QColor

# Qt reads eight hex digits as #AARRGGBB; CSS, and the people writing colours, mean #RRGGBBAA.
HEX_WITH_ALPHA = re.compile(r"#[0-9a-fA-F]{8}")
CSS_RGB = re.compile(r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*(?:,\s*(\d*\.?\d+)\s*)?\)", re.IGNORECASE)
OPAQUE = 255


def parse_color(value: Any, label: str = "Colour") -> QColor:
    text = str(value or "").strip()
    css = CSS_RGB.fullmatch(text)
    if css:
        red, green, blue = (int(part) for part in css.groups()[:3])
        # CSS alpha is a share of one; a value above it is the 0–255 QGIS shows.
        alpha = float(css.group(4) or OPAQUE)
        color = QColor(red, green, blue, round(alpha * OPAQUE) if alpha <= 1 else int(alpha))
    elif HEX_WITH_ALPHA.fullmatch(text):
        color = QColor(text[:7])
        color.setAlpha(int(text[7:], 16))
    else:
        color = QColor(text)
    if not color.isValid():
        raise ValueError(
            f"{label} '{value}' was not recognised. Use a hex value such as #1f78b4 "
            "or an English colour name such as steelblue."
        )
    return color
