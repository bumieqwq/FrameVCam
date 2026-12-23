"""Unit tests for v0.6.0 features: standby test pattern, custom resolutions, crop sync, and extended protocol."""

from __future__ import annotations

import os

import numpy as np
from PySide6.QtWidgets import QApplication

from vcam_desktop.config import AppConfig
from vcam_desktop.media.pipeline import CropRect
from vcam_desktop.media.standby_pattern import render_standby_frame
from vcam_desktop.protocol import ControlCommand, HelloMessage, StatusMessage
from vcam_desktop.ui.main_window import MainWindow, _align_even_res

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _app() -> QApplication:
    inst = QApplication.instance()
    return inst if isinstance(inst, QApplication) else QApplication([])


def test_standby_test_card_shapes_and_animation():
    for w, h in ((1280, 720), (720, 1280), (1080, 1080), (640, 480)):
        f1 = render_standby_frame(w, h, phase_sec=0.1)
        f2 = render_standby_frame(w, h, phase_sec=0.8)
        assert f1.shape == (h, w, 3)
        assert f1.dtype == np.uint8
        assert f1.flags["C_CONTIGUOUS"]
        assert not np.array_equal(f1, f2), "Standby card scan bar should animate over time"


def test_v06_protocol_fields_roundtrip():
    h = HelloMessage(
        device="Android Phone",
        width=1920,
        height=1080,
        fps=60,
        bitrate_kbps=10000,
        transport_mode="auto",
        active_transport="udp",
        bitrate_mode="auto",
        active_bitrate_kbps=6400,
        camera_state="preempted",
    )
    h2 = HelloMessage.from_bytes(h.to_bytes())
    assert h2.transport_mode == "auto"
    assert h2.active_transport == "udp"
    assert h2.bitrate_mode == "auto"
    assert h2.active_bitrate_kbps == 6400
    assert h2.camera_state == "preempted"

    st = StatusMessage(
        fps=29.5,
        target_fps=30,
        bitrate_kbps=6000,
        rtt_ms=11,
        loss_pct=0.2,
        camera_state="preempted",
        transport_mode="udp",
        active_transport="udp",
        bitrate_mode="auto",
        active_bitrate_kbps=4200,
    )
    st2 = StatusMessage.from_bytes(st.to_bytes())
    assert st2.camera_state == "preempted"
    assert st2.active_transport == "udp"
    assert st2.active_bitrate_kbps == 4200

    assert b"set_transport_mode" in ControlCommand.set_transport_mode("udp").to_bytes()
    assert b"set_bitrate_mode" in ControlCommand.set_bitrate_mode("auto", 8000).to_bytes()
    assert b"udp_ready" in ControlCommand.udp_ready(9000, 1234).to_bytes()
    assert b"reacquire_camera" in ControlCommand.reacquire_camera().to_bytes()


def test_custom_resolution_and_crop_sync_and_dual_tabs():
    _app()
    assert _align_even_res(853) == 852
    assert _align_even_res(100) == 160
    assert _align_even_res(4000) == 3840

    win = MainWindow(config=AppConfig(port=0, aspect_mode="match_output"))
    assert win._side_tabs.count() == 2

    # Feed a 1920x1080 frame and crop half-width x half-height -> 960x540
    win._canvas.set_frame(np.zeros((1080, 1920, 3), dtype=np.uint8))
    win._canvas.set_crop_rect(CropRect(0.25, 0.25, 0.5, 0.5), emit_signal=True)
    win._sync_crop_size_to_output()
    assert (win._cfg.out_width, win._cfg.out_height) == (960, 540)

    # Test match_output aspect lock when switching to vertical 720x1280
    win._select_aspect_mode("match_output")
    win._commit_output_resolution(720, 1280)
    px = win._canvas.get_crop_pixel_size()
    assert px is not None
    assert abs((px[0] / px[1]) - (720.0 / 1280.0)) < 0.03

    win.close()
