"""Gate 2 unit tests: Default high-performance Rust engine, manual hot-switch, and 3-tier auto-fallback."""

from __future__ import annotations

from fractions import Fraction
import time

import av
import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from vcam_desktop.config import AppConfig
from vcam_desktop.media.decoder import ManagedDecoder, create_decoder
from vcam_desktop.media.frame_hub import DecodeWorker, FrameHub
from vcam_desktop.ui.main_window import MainWindow


def _encode_sample_h264(count: int = 8) -> tuple[bytes, list[tuple[bytes, bool]]]:
    enc = av.CodecContext.create("libx264", "w")
    enc.width, enc.height = 320, 240
    enc.pix_fmt = "yuv420p"
    enc.time_base = Fraction(1, 30)
    enc.gop_size = 4
    enc.options = {"preset": "ultrafast", "tune": "zerolatency", "x264-params": "repeat-headers=1:annexb=1:bframes=0"}
    enc.open()
    cfg = bytes(enc.extradata or b"")
    pkts: list[tuple[bytes, bool]] = []
    for i in range(count):
        arr = np.full((240, 320, 3), ((40 + i * 25) % 250, 120, 180), dtype=np.uint8)
        vf = av.VideoFrame.from_ndarray(arr, format="rgb24").reformat(format="yuv420p")
        vf.pts = i
        for p in enc.encode(vf):
            b = bytes(p)
            if b:
                pkts.append((b, bool(p.is_keyframe)))
    return cfg, pkts


def test_default_decoder_selects_high_performance_rust_and_supports_hot_switch() -> None:
    dec = create_decoder()
    assert isinstance(dec, ManagedDecoder)
    assert dec.active_engine == "rust_native"
    assert "native-" in dec.active_backend

    cfg, pkts = _encode_sample_h264(8)
    dec.configure(cfg, 320, 240)
    out_rust = [f for b, _ in pkts if (f := dec.decode_video_frame(b)) is not None]
    assert len(out_rust) >= 4

    # Manual switch to Rust SW
    actual_sw, reason_sw = dec.set_engine("rust_sw")
    assert actual_sw == "rust_sw" and reason_sw is None
    assert "native-sw:" in dec.active_backend
    out_sw = [f for b, _ in pkts if (f := dec.decode_video_frame(b)) is not None]
    assert len(out_sw) >= 4

    # Manual switch to PyAV compatibility mode
    actual_compat, reason_compat = dec.set_engine("compat_pyav")
    assert actual_compat == "compat_pyav" and reason_compat is None
    out_compat = [f for b, _ in pkts if (f := dec.decode_video_frame(b)) is not None]
    assert len(out_compat) >= 4
    dec.close()


def test_cascading_fallback_on_init_failure_and_runtime_keyframe_streak(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Init-time automatic cascade: when VCAM_DISABLE_RUST=1, rust_native cascades transparently to compat_pyav
    monkeypatch.setenv("VCAM_DISABLE_RUST", "1")
    dec_disabled = ManagedDecoder(engine="rust_native", codec_name="h264")
    assert dec_disabled.active_engine == "compat_pyav"
    assert dec_disabled.last_fallback_reason is not None
    dec_disabled.close()
    monkeypatch.delenv("VCAM_DISABLE_RUST")

    # 2. Runtime DecodeWorker cascade: 3 failing keyframes downgrade rust_native -> rust_sw -> compat_pyav
    dec = ManagedDecoder(engine="rust_native", codec_name="h264")
    hub = FrameHub()
    fallbacks: list[tuple[str, str, str]] = []
    codec_streaks: list[tuple[str, int]] = []
    worker = DecodeWorker(
        decoder=dec,
        frame_hub=hub,
        on_decode_error_streak=lambda c, s: codec_streaks.append((c, s)),
        on_engine_fallback=lambda a, b, r: fallbacks.append((a, b, r)),
    )
    worker.start()
    try:
        # Inject syntactically matching H.264 IDR prefix with corrupt payload (cannot decode -> triggers cascade)
        corrupt_h264_idr = b"\x00\x00\x00\x01\x65" + b"\xff" * 64
        for _ in range(9):
            worker.submit_frame(corrupt_h264_idr, 0, True)
            time.sleep(0.03)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (
            dec.active_engine != "compat_pyav" or not any(b == "compat_pyav" for _, b, _ in fallbacks)
        ):
            time.sleep(0.02)
        assert dec.active_engine == "compat_pyav"
        assert len(fallbacks) >= 1
        assert fallbacks[-1][1] == "compat_pyav"
    finally:
        worker.stop()
        dec.close()


def test_main_window_engine_switcher_ui_and_live_label() -> None:
    app = QApplication.instance() or QApplication([])
    _ = app
    win = MainWindow(config=AppConfig(port=0, decoder_engine="rust_native"))
    try:
        assert win._engine_combo.count() == 3
        assert win._engine_combo.currentData() == "rust_native"
        assert "Rust" in win._decoder_backend_lbl.text()

        # Switch via UI combo to compat_pyav
        idx = win._engine_combo.findData("compat_pyav")
        assert idx >= 0
        win._engine_combo.setCurrentIndex(idx)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and win._decoder.active_engine != "compat_pyav":
            time.sleep(0.02)
        assert win._decoder.active_engine == "compat_pyav"
        assert win._cfg.decoder_engine == "compat_pyav"
    finally:
        win.close()
