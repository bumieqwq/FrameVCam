#!/usr/bin/env python3
"""Generate unified cross-platform FrameVCam brand icon assets from the master SVG.

Single source of truth:
  packaging/linux/icons/io.github.bumieqwq.FrameVCam.svg

Generated outputs:
  - desktop/src/vcam_desktop/assets/icons/app_icon.svg
  - desktop/src/vcam_desktop/assets/icons/app_icon.png       (256x256 RGBA)
  - desktop/src/vcam_desktop/assets/icons/app_icon_1024.png  (1024x1024 RGBA, macOS iconutil source)
  - desktop/src/vcam_desktop/assets/icons/app_icon.ico       (Windows multi-size 16..256 ICO)
  - packaging/linux/icons/io.github.bumieqwq.FrameVCam.png   (256x256 RGBA)
"""

from __future__ import annotations

import io
import os
from pathlib import Path
import shutil
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QBuffer, QIODevice, QRectF, Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

REPO_ROOT = Path(__file__).resolve().parent.parent
MASTER_SVG = REPO_ROOT / "packaging" / "linux" / "icons" / "io.github.bumieqwq.FrameVCam.svg"
LINUX_PNG = REPO_ROOT / "packaging" / "linux" / "icons" / "io.github.bumieqwq.FrameVCam.png"
README_LOGO_PNG = REPO_ROOT / "assets" / "logo.png"
DESKTOP_ICONS_DIR = REPO_ROOT / "desktop" / "src" / "vcam_desktop" / "assets" / "icons"


def render_svg_to_pil(svg_path: Path, size: int) -> Image.Image:
    renderer = QSvgRenderer(str(svg_path))
    if not renderer.isValid():
        raise RuntimeError(f"Invalid SVG master icon: {svg_path}")
    img = QImage(size, size, QImage.Format.Format_RGBA8888)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    renderer.render(painter, QRectF(0, 0, size, size))
    painter.end()

    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    pil_img = Image.open(io.BytesIO(bytes(buf.data()))).convert("RGBA")
    return pil_img


def main() -> int:
    if not MASTER_SVG.is_file():
        raise FileNotFoundError(f"Master brand SVG missing: {MASTER_SVG}")

    app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])
    _ = app

    DESKTOP_ICONS_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy2(MASTER_SVG, DESKTOP_ICONS_DIR / "app_icon.svg")

    img_256 = render_svg_to_pil(MASTER_SVG, 256)
    img_256.save(DESKTOP_ICONS_DIR / "app_icon.png", format="PNG", optimize=True)
    img_256.save(LINUX_PNG, format="PNG", optimize=True)
    README_LOGO_PNG.parent.mkdir(parents=True, exist_ok=True)
    img_256.save(README_LOGO_PNG, format="PNG", optimize=True)

    img_1024 = render_svg_to_pil(MASTER_SVG, 1024)
    img_1024.save(DESKTOP_ICONS_DIR / "app_icon_1024.png", format="PNG", optimize=True)

    # Render each ICO layer natively from the SVG so small 16/24/32 sizes stay razor-sharp.
    ico_sizes = [16, 24, 32, 48, 64, 128, 256]
    layers = [render_svg_to_pil(MASTER_SVG, s) for s in ico_sizes]
    ico_path = DESKTOP_ICONS_DIR / "app_icon.ico"
    layers[-1].save(
        ico_path,
        format="ICO",
        append_images=layers[:-1],
        sizes=[(s, s) for s in ico_sizes],
    )

    for out in (
        DESKTOP_ICONS_DIR / "app_icon.svg",
        DESKTOP_ICONS_DIR / "app_icon.png",
        DESKTOP_ICONS_DIR / "app_icon_1024.png",
        ico_path,
        LINUX_PNG,
        README_LOGO_PNG,
    ):
        print(f"[brand-icon] wrote {out.relative_to(REPO_ROOT)} ({out.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
