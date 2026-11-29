"""Lightweight inline-SVG icon helpers backed by PySide6.QtSvg."""
from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

_SVG_PATHS: dict[str, str] = {
    "prev_page": (
        '<path d="M15 18l-6-6 6-6" fill="none" stroke="{color}" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "next_page": (
        '<path d="M9 18l6-6-6-6" fill="none" stroke="{color}" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "zoom_out": (
        '<path d="M5 12h14" fill="none" stroke="{color}" '
        'stroke-width="2" stroke-linecap="round"/>'
    ),
    "zoom_in": (
        '<path d="M12 5v14M5 12h14" fill="none" stroke="{color}" '
        'stroke-width="2" stroke-linecap="round"/>'
    ),
    "fit_width": (
        '<path d="M4 12h16M8 8l-4 4 4 4M16 8l4 4-4 4" fill="none" stroke="{color}" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "fit_page": (
        '<path d="M8 4H5a1 1 0 0 0-1 1v3M16 4h3a1 1 0 0 1 1 1v3M8 20H5a1 1 0 0 1-1-1v-3M16 20h3a1 1 0 0 0 1-1v-3" '
        'fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
        '<rect x="7" y="7" width="10" height="10" rx="1.5" fill="none" stroke="{color}" stroke-width="1.5"/>'
    ),
    "external": (
        '<path d="M14 4h6v6M10 14L20 4M19 13v5a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h5" '
        'fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "close": (
        '<path d="M6 6l12 12M18 6L6 18" fill="none" stroke="{color}" '
        'stroke-width="2" stroke-linecap="round"/>'
    ),
    "registry": (
        '<rect x="3.5" y="4" width="17" height="16" rx="2.2" fill="none" stroke="{color}" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M3.5 9h17M8 13.5h8M8 17h5" fill="none" stroke="{color}" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "documents": (
        '<path d="M3.5 7a2 2 0 0 1 2-2H10l2 2h6.5a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2V7z" '
        'fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "notes": (
        '<path d="M5 4h14v10.5L14.5 19H5V4z" fill="none" stroke="{color}" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M14.5 19v-4.5H19M8.5 9h7M8.5 13h4" fill="none" stroke="{color}" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "history": (
        '<path d="M3.5 12a8.5 8.5 0 1 0 2.7-6.2L3.5 8.5" fill="none" stroke="{color}" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M3.5 4v4.5H8M12 8v4l2.8 1.8" fill="none" stroke="{color}" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "shahmatka": (
        '<rect x="4" y="4" width="6.5" height="6.5" rx="1.6" fill="none" stroke="{color}" stroke-width="1.8"/>'
        '<rect x="13.5" y="4" width="6.5" height="6.5" rx="1.6" fill="none" stroke="{color}" stroke-width="1.8"/>'
        '<rect x="4" y="13.5" width="6.5" height="6.5" rx="1.6" fill="none" stroke="{color}" stroke-width="1.8"/>'
        '<rect x="13.5" y="13.5" width="6.5" height="6.5" rx="1.6" fill="none" stroke="{color}" stroke-width="1.8"/>'
    ),
    "settings": (
        '<path d="M4 7h4M12.5 7H20M4 12h9.5M18 12h2M4 17h5.5M14 17h6" fill="none" stroke="{color}" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
        '<circle cx="10.2" cy="7" r="2" fill="none" stroke="{color}" stroke-width="1.8"/>'
        '<circle cx="15.8" cy="12" r="2" fill="none" stroke="{color}" stroke-width="1.8"/>'
        '<circle cx="11.8" cy="17" r="2" fill="none" stroke="{color}" stroke-width="1.8"/>'
    ),
    "pin": (
        '<path d="M9 4h6l-1 5 3 3v1.5H7V12l3-3-1-5zM12 13.5V20" fill="none" '
        'stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "filter": (
        '<path d="M4 6h16l-6.2 7.2v4.6l-3.6 1.7v-6.3L4 6z" fill="none" stroke="{color}" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
}


def build_svg_markup(name: str, color: str = "#334155") -> str:
    body = _SVG_PATHS.get(name)
    if body is None:
        raise KeyError(f"Unknown SVG icon: {name}")
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        f"{body.format(color=color)}"
        "</svg>"
    )


def render_svg_pixmap(svg_markup: str, size: int = 16) -> QPixmap:
    side = max(1, int(size))
    pixel_side = side * 2
    pixmap = QPixmap(pixel_side, pixel_side)
    pixmap.fill(Qt.GlobalColor.transparent)
    renderer = QSvgRenderer(QByteArray(svg_markup.encode("utf-8")))
    if not renderer.isValid():
        pixmap.setDevicePixelRatio(2.0)
        return pixmap
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    renderer.render(painter, QRectF(0, 0, pixel_side, pixel_side))
    painter.end()
    pixmap.setDevicePixelRatio(2.0)
    return pixmap


@lru_cache(maxsize=64)
def svg_icon(name: str, color: str = "#334155", size: int = 16) -> QIcon:
    return QIcon(render_svg_pixmap(build_svg_markup(name, color=color), size=size))
