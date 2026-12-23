"""Offscreen Qt UI tests for MainWindow, CropCanvas, QrConnectDialog, and Material Symbols icons."""

from __future__ import annotations

import os

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, Qt
from PySide6.QtWidgets import QApplication

from vcam_desktop.config import AppConfig
from vcam_desktop.media.pipeline import CropRect
from vcam_desktop.ui.crop_canvas import CropCanvas
from vcam_desktop.ui.icons import load_icon, load_pixmap
from vcam_desktop.ui.main_window import MainWindow
from vcam_desktop.ui.qr_dialog import QrConnectDialog


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_material_symbols_svg_rendering(qapp: QApplication) -> None:
    pm = load_pixmap("crop", "#38BDF8", 24)
    assert not pm.isNull()
    assert pm.width() == 48  # 2x HiDPI
    icon = load_icon("qr-code-2", "#FFFFFF", 20)
    assert not icon.isNull()


def test_crop_canvas_aspect_and_frame_rendering(qapp: QApplication) -> None:
    canvas = CropCanvas()
    canvas.resize(640, 400)
    frame = np.full((540, 960, 3), (30, 60, 90), dtype=np.uint8)
    canvas.set_frame(frame)
    canvas.set_aspect_mode("1:1", adjust_now=True)

    c = canvas.crop_rect
    x0, y0, x1, y1 = c.to_pixel_box(960, 540)
    assert abs((x1 - x0) / (y1 - y0) - 1.0) < 0.03

    canvas.set_crop_rect(CropRect(0.2, 0.2, 0.4, 0.4))
    canvas.center_crop()
    assert abs(canvas.crop_rect.x - 0.3) < 1e-6
    assert abs(canvas.crop_rect.y - 0.3) < 1e-6
    canvas.repaint()


def test_qr_dialog_and_main_window_lifecycle(qapp: QApplication) -> None:
    from vcam_desktop.net import NetworkInterface

    ifaces = [
        NetworkInterface("WLAN", "192.168.1.10", False),
        NetworkInterface("VMnet8", "198.51.100.1", True),
    ]
    dlg = QrConnectDialog("192.168.1.10", 9000, interfaces=ifaces)
    assert dlg.windowTitle() == "扫码连接手机"
    assert dlg.selected_host == "192.168.1.10"
    dlg._nic_combo.setCurrentIndex(1)
    assert dlg.selected_host == "198.51.100.1"
    dlg.close()

    win = MainWindow(config=AppConfig(port=0))
    win.show()
    qapp.processEvents()
    win.close()
