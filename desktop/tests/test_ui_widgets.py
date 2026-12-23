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


def test_match_output_maximizes_full_crop_and_no_shrink_ratchet(qapp: QApplication) -> None:
    canvas = CropCanvas()
    canvas.resize(640, 400)
    canvas.set_output_target_size(1280, 720)
    canvas.set_frame(np.zeros((1080, 1920, 3), dtype=np.uint8))

    # 1. Previously shrunken crop must expand to 100% full frame when selecting match_output
    canvas.set_crop_rect(CropRect(0.25, 0.25, 0.4, 0.4), emit_signal=False)
    canvas.set_aspect_mode("match_output", adjust_now=True)
    assert canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    assert canvas.get_crop_pixel_size() == (1920, 1080)

    # 2. Repeatedly switching aspect ratios must NEVER ratchet-shrink the crop box
    for _ in range(5):
        canvas.set_aspect_mode("9:16", adjust_now=True)
        assert abs(canvas.crop_rect.h - 1.0) < 1e-6
        canvas.set_aspect_mode("1:1", adjust_now=True)
        assert abs(canvas.crop_rect.h - 1.0) < 1e-6
        canvas.set_aspect_mode("16:9", adjust_now=True)
        assert canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
        canvas.set_aspect_mode("match_output", adjust_now=True)
        assert canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)

    # 3. Switching output resolution 1280x720 -> 720x1280 -> 1280x720 in match_output maximizes every time
    canvas.set_output_target_size(720, 1280)
    assert abs(canvas.crop_rect.h - 1.0) < 1e-6
    assert abs((canvas.crop_rect.x + canvas.crop_rect.w * 0.5) - 0.5) < 1e-6
    canvas.set_output_target_size(1280, 720)
    assert canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)

    # 4. Selecting match_output BEFORE any frame arrives must auto-maximize on first real frame
    canvas2 = CropCanvas()
    canvas2.set_crop_rect(CropRect(0.2, 0.2, 0.3, 0.3), emit_signal=False)
    canvas2.set_aspect_mode("match_output", adjust_now=True)
    canvas2.set_output_target_size(720, 1280)
    canvas2.set_frame(np.zeros((1280, 720, 3), dtype=np.uint8), is_source_frame=True)
    assert canvas2.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)

    # 5. Source frame orientation flip (landscape -> portrait) in match_output auto-recalculates full crop
    canvas2.set_frame(np.zeros((720, 1280, 3), dtype=np.uint8), is_source_frame=True)
    assert abs(canvas2.crop_rect.h - 1.0) < 1e-6
    assert canvas2.crop_rect.w < 0.5  # centered 9:16 strip inside 16:9 landscape
    canvas2.set_frame(np.zeros((1280, 720, 3), dtype=np.uint8), is_source_frame=True)
    assert canvas2.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)

    # 6. Output-preview / standby non-source frames and sync_crop_size must NOT clobber hand-drawn crop
    hand_crop = CropRect(0.25, 0.25, 0.5, 0.5)
    canvas2.set_crop_rect(hand_crop, emit_signal=False)
    canvas2.set_frame(np.zeros((720, 1280, 3), dtype=np.uint8), is_source_frame=False)
    assert canvas2.crop_rect == hand_crop

    win = MainWindow(config=AppConfig(port=0, aspect_mode="match_output", out_width=1280, out_height=720))
    win._canvas.set_frame(np.zeros((1080, 1920, 3), dtype=np.uint8), is_source_frame=True)
    win._canvas.set_crop_rect(hand_crop, emit_signal=True)
    win._sync_crop_size_to_output()
    assert (win._cfg.out_width, win._cfg.out_height) == (960, 540)
    assert win._canvas.crop_rect == hand_crop
    # Clicking "跟随输出" chip afterwards restores full 100% selection
    win._aspect_chips["match_output"].click()
    assert win._canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    win.close()


def test_match_input_selects_full_frame_and_locks_source_aspect(qapp: QApplication) -> None:
    canvas = CropCanvas()
    canvas.resize(640, 400)
    # Output is vertical 9:16 while input is horizontal 16:9
    canvas.set_output_target_size(720, 1280)
    canvas.set_frame(np.zeros((1080, 1920, 3), dtype=np.uint8), is_source_frame=True)

    # First switch to match_output -> gets narrow centered vertical crop
    canvas.set_aspect_mode("match_output", adjust_now=True)
    assert canvas.crop_rect.w < 0.5
    assert abs(canvas.crop_rect.h - 1.0) < 1e-6

    # Now switch to match_input -> must immediately select 100% of the 1920x1080 input
    canvas.set_aspect_mode("match_input", adjust_now=True)
    assert canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    assert canvas.get_crop_pixel_size() == (1920, 1080)
    assert abs((canvas._active_aspect_ratio() or 0.0) - (16.0 / 9.0)) < 1e-6

    # Changing output resolutions in match_input must NOT shrink or crop the input selection
    for ow, oh in ((1080, 1080), (640, 480), (720, 1280)):
        canvas.set_output_target_size(ow, oh)
        assert canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)

    # Source orientation flip to portrait 720x1280 keeps 100% full input and updates aspect lock to 9:16
    canvas.set_crop_rect(CropRect(0.1, 0.1, 0.5, 0.5), emit_signal=False)
    canvas.set_frame(np.zeros((1280, 720, 3), dtype=np.uint8), is_source_frame=True)
    assert canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    assert abs((canvas._active_aspect_ratio() or 0.0) - (9.0 / 16.0)) < 1e-6

    # Selecting match_input BEFORE any frame arrives immediately resets to full frame
    canvas2 = CropCanvas()
    canvas2.set_crop_rect(CropRect(0.2, 0.2, 0.3, 0.3), emit_signal=False)
    canvas2.set_aspect_mode("match_input", adjust_now=True)
    assert canvas2.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    canvas2.set_frame(np.zeros((720, 1280, 3), dtype=np.uint8), is_source_frame=True)
    assert canvas2.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)

    # MainWindow chip + combo bidirectional sync AND automatic output resolution sync in match_input
    win = MainWindow(config=AppConfig(port=0, aspect_mode="match_output", out_width=720, out_height=1280))
    win._canvas.set_frame(np.zeros((1080, 1920, 3), dtype=np.uint8), is_source_frame=True)
    win._aspect_chips["match_output"].click()
    assert win._canvas.crop_rect.w < 0.5
    assert (win._cfg.out_width, win._cfg.out_height) == (720, 1280)

    # Clicking "跟随输入" selects 100% full input AND automatically syncs output resolution to 1920x1080
    win._aspect_chips["match_input"].click()
    assert win._cfg.aspect_mode == "match_input"
    assert win._aspect_combo.currentData() == "match_input"
    assert win._aspect_chips["match_input"].isChecked()
    assert not win._aspect_chips["match_output"].isChecked()
    assert win._canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    assert (win._cfg.out_width, win._cfg.out_height) == (1920, 1080)
    assert (win._transform.out_width, win._transform.out_height) == (1920, 1080)

    # Incoming phone frame rotating 90 deg (1920x1080 + stream_rot=90 -> 1080x1920) auto-updates output to 1080x1920
    win._frame_buf.put(np.zeros((1080, 1920, 3), dtype=np.uint8), stream_rotation=90)
    win._on_ui_tick()
    assert (win._cfg.out_width, win._cfg.out_height) == (1080, 1920)
    assert win._canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    win.close()


def test_match_input_syncs_output_fps_from_hello_and_status(qapp: QApplication) -> None:
    from vcam_desktop.protocol import HelloMessage, StatusMessage

    win = MainWindow(
        config=AppConfig(port=0, aspect_mode="match_output", out_width=720, out_height=1280, out_fps=30)
    )
    win._canvas.set_frame(np.zeros((1080, 1920, 3), dtype=np.uint8), is_source_frame=True)

    # In match_output mode, incoming HELLO @ 120fps must NOT overwrite user's output resolution or FPS
    win._on_hello(HelloMessage(device="Android Phone", width=1920, height=1080, fps=120, bitrate_kbps=20000))
    assert (win._cfg.out_width, win._cfg.out_height, win._cfg.out_fps) == (720, 1280, 30)

    # Switching to match_input immediately syncs crop=full, resolution=1920x1080, and output FPS=120
    win._aspect_chips["match_input"].click()
    assert win._canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    assert (win._cfg.out_width, win._cfg.out_height) == (1920, 1080)
    assert win._cfg.out_fps == 120
    assert win._fps_combo.currentData() == 120

    # Phone switches FPS to 240 then 60 via STATUS -> Desktop output FPS follows automatically
    win._on_status(StatusMessage(fps=239.5, target_fps=240, width=1280, height=720, bitrate_kbps=20000))
    assert win._cfg.out_fps == 240
    assert win._fps_combo.currentData() == 240

    win._on_status(StatusMessage(fps=60.0, target_fps=60, width=1920, height=1080, bitrate_kbps=16000))
    assert win._cfg.out_fps == 60
    assert win._fps_combo.currentData() == 60

    # Switching back to match_output stops phone FPS from overwriting Desktop output FPS
    win._aspect_chips["match_output"].click()
    win._on_status(StatusMessage(fps=24.0, target_fps=24, width=1920, height=1080, bitrate_kbps=6000))
    assert win._cfg.out_fps == 60
    assert win._fps_combo.currentData() == 60
    win.close()
