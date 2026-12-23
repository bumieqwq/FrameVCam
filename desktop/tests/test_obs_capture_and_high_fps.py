"""Unit tests for v0.7.0: high-FPS per-resolution capabilities, ObsStreamServer (/cropped.mjpg, /raw.ts, /cropped.ts, /view), and opt-in CleanFeedWindow."""

from __future__ import annotations

import os
import threading
import time
import urllib.request

import numpy as np
from PySide6.QtWidgets import QApplication

from vcam_desktop.config import AppConfig
from vcam_desktop.net.obs_stream_server import ObsStreamServer, RawH264TsMuxer
from vcam_desktop.protocol import DeviceCapabilities, HelloMessage
from vcam_desktop.ui.clean_feed_window import CleanFeedWindow
from vcam_desktop.ui.main_window import MainWindow

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _app() -> QApplication:
    inst = QApplication.instance()
    return inst if isinstance(inst, QApplication) else QApplication([])


def test_per_resolution_high_fps_capabilities_roundtrip_and_ui_sync():
    _app()
    caps = DeviceCapabilities(
        resolutions=[(1280, 720), (1920, 1080), (3840, 2160)],
        fps=[24, 30, 60, 120, 240],
        fps_by_resolution={
            "1280x720": [24, 30, 60, 120, 240],
            "1920x1080": [24, 30, 60, 120],
            "3840x2160": [24, 30, 60],
        },
        bitrates_kbps=[2000, 4000, 6000, 10000, 16000, 20000, 30000, 40000],
    )
    msg = HelloMessage(
        device="Flagship Pro",
        width=1280,
        height=720,
        fps=240,
        bitrate_kbps=20000,
        capabilities=caps,
    )
    parsed = HelloMessage.from_bytes(msg.to_bytes())
    assert parsed.capabilities is not None
    assert parsed.capabilities.fps_for_resolution(1280, 720) == [24, 30, 60, 120, 240]
    assert parsed.capabilities.fps_for_resolution(3840, 2160) == [24, 30, 60]

    win = MainWindow(config=AppConfig(port=0))
    win._on_hello(parsed)
    fps_items_720 = [win._remote_fps_combo.itemData(i) for i in range(win._remote_fps_combo.count())]
    assert 240 in fps_items_720 and 120 in fps_items_720

    # Switch resolution to 4K -> FPS options dynamically narrow to [24, 30, 60] and clamp current FPS to 60
    win._select_combo_value(win._remote_res_combo, (3840, 2160))
    fps_items_4k = [win._remote_fps_combo.itemData(i) for i in range(win._remote_fps_combo.count())]
    assert fps_items_4k == [24, 30, 60]
    assert win._remote_fps_combo.currentData() == 60

    # Verify Clean Feed window is opt-in (NOT auto-opened)
    assert win._clean_feed_win is None
    win.close()


def test_raw_h264_mpegts_muxer_produces_valid_188_byte_packets():
    muxer = RawH264TsMuxer()
    sps_pps = b"\x00\x00\x00\x01\x67\x42\x00\x1f\x00\x00\x00\x01\x68\xce\x3c\x80"
    idr = b"\x00\x00\x00\x01\x65" + b"\xAB" * 500
    ts = muxer.mux_access_unit(idr, is_keyframe=True, sps_pps=sps_pps)
    assert len(ts) > 0 and len(ts) % 188 == 0
    # Every 188-byte TS packet starts with 0x47 sync byte
    for off in range(0, len(ts), 188):
        assert ts[off] == 0x47


def test_obs_stream_server_mjpeg_view_and_raw_ts_loopback():
    frame = np.zeros((180, 320, 3), dtype=np.uint8)
    frame[:, :, 1] = 200  # green test frame

    srv = ObsStreamServer(get_cropped_frame=lambda: frame, get_target_fps=lambda: 30)
    port = srv.start(0)
    try:
        # 1. /view HTML wrapper for OBS Browser Source
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/view", timeout=2.0) as resp:
            html = resp.read()
            assert resp.status == 200
            assert b"/cropped.mjpg" in html

        # 2. /cropped.mjpg MJPEG stream
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/cropped.mjpg", timeout=2.0) as resp:
            chunk = resp.read(2048)
            assert b"--vcamframe" in chunk
            assert b"image/jpeg" in chunk
            assert b"\xff\xd8" in chunk  # JPEG SOI marker

        # 3. /raw.ts zero-reencode pass-through stream
        def feeder() -> None:
            sps = b"\x00\x00\x00\x01\x67\x42\x00\x1f"
            idr = b"\x00\x00\x00\x01\x65" + b"\xCD" * 400
            srv.push_raw_config(sps)
            for _ in range(10):
                srv.push_raw_frame(idr, is_keyframe=True)
                time.sleep(0.03)

        t = threading.Thread(target=feeder, daemon=True)
        t.start()
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/raw.ts", timeout=2.0) as resp:
            ts_data = resp.read(188 * 3)
            assert len(ts_data) == 188 * 3
            assert ts_data[0] == 0x47 and ts_data[188] == 0x47 and ts_data[376] == 0x47
        t.join(timeout=1.0)
    finally:
        srv.stop()


def test_clean_feed_window_render_and_close_signal():
    _app()
    closed = []
    win = CleanFeedWindow(width=640, height=360)
    win.window_closed.connect(lambda: closed.append(True))
    win.set_frame(np.full((360, 640, 3), 128, dtype=np.uint8))
    win.grab()
    win.close()
    assert closed == [True]
