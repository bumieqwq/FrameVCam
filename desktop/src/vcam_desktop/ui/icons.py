"""Material Symbols SVG icon loader with dynamic tinting and HiDPI caching."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import sys

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer


def _resolve_icons_dir() -> Path:
    base = Path(__file__).resolve().parent.parent / "assets" / "icons"
    if base.is_dir():
        return base
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(meipass) / "vcam_desktop" / "assets" / "icons"
        if candidate.is_dir():
            return candidate
    return base


ICONS_DIR = _resolve_icons_dir()


@lru_cache(maxsize=256)
def load_pixmap(name: str, color: str = "#E2E8F0", size: int = 20) -> QPixmap:
    svg_path = ICONS_DIR / f"{name}.svg"
    if not svg_path.exists():
        raise FileNotFoundError(f"Material Symbols SVG not found: {svg_path}")

    # Render at 2x for crisp Retina / Windows HiDPI display
    scale = 2
    px_size = size * scale
    pixmap = QPixmap(px_size, px_size)
    pixmap.fill(Qt.GlobalColor.transparent)

    renderer = QSvgRenderer(str(svg_path))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    renderer.render(painter, QRectF(0, 0, px_size, px_size))
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(pixmap.rect(), QColor(color))
    painter.end()

    pixmap.setDevicePixelRatio(scale)
    return pixmap


def load_icon(name: str, color: str = "#E2E8F0", size: int = 20) -> QIcon:
    return QIcon(load_pixmap(name, color=color, size=size))


def icon_size(size: int = 18) -> QSize:
    return QSize(size, size)
