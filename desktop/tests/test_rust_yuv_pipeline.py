"""Gate 2 & Gate 3 unit tests for zero-4K-RGB Rust YUV pipeline and NVDEC silicon hwscale."""

from __future__ import annotations

from fractions import Fraction
import os
import threading
import time

import av
import numpy as np
import pytest

from vcam_desktop.config import AppConfig
from vcam_desktop.media import (
    CropRect,
    DecodeWorker,
    FrameHub,
    HwScaleSpec,
    ManagedDecoder,
    NativeRustDecoder,
    TransformConfig,
    compute_nvdec_hw_scale_spec,
)
from vcam_desktop.rust_bridge import rust_enabled

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _encode_quadrant_annexb(codec_name: str, width: int, height: int, num_frames: int = 8) -> tuple[bytes, list[bytes]]:
    """Encode a 4-quadrant color test stream (TL=red, TR=green, BL=blue, BR=yellow) into Annex-B."""
    img = np.zeros((height, width, 3), dtype=np.uint8)
    hh, hw = height // 2, width // 2
    img[:hh, :hw] = (230, 30, 30)      # TL: red
    img[:hh, hw:] = (30, 210, 40)      # TR: green
    img[hh:, :hw] = (30, 60, 230)      # BL: blue
    img[hh:, hw:] = (230, 210, 30)     # BR: yellow

    enc_name = "libx265" if codec_name == "hevc" else "libx264"
    enc = av.CodecContext.create(enc_name, "w")
    enc.width = width
    enc.height = height
    enc.pix_fmt = "yuv420p"
    enc.time_base = Fraction(1, 30)
    enc.gop_size = 4
    if codec_name == "hevc":
        enc.options = {"preset": "ultrafast", "tune": "zerolatency", "x265-params": "log-level=error:repeat-headers=1"}
    else:
        enc.options = {"preset": "ultrafast", "tune": "zerolatency", "x264-params": "repeat-headers=1"}
    enc.open()

    packets: list[bytes] = []
    for i in range(num_frames):
        vf = av.VideoFrame.from_ndarray(img, format="rgb24").reformat(format="yuv420p")
        vf.pts = i
        for pkt in enc.encode(vf):
            b = bytes(pkt)
            if b:
                packets.append(b)
    for pkt in enc.encode(None):
        b = bytes(pkt)
        if b:
            packets.append(b)
    return (packets[0] if packets else b""), packets


@pytest.mark.skipif(not rust_enabled(), reason="Rust vcam_core extension disabled or unavailable")
def test_rust_decoded_frame_zero_4k_rgb_pipeline() -> None:
    """NativeRustDecoder.decode_video_frame -> FrameHub must transform directly from YUV without RGB24 materialization."""
    _cfg, pkts = _encode_quadrant_annexb("h264", 1280, 720, num_frames=8)
    dec = NativeRustDecoder(prefer_hw=True, codec_name="h264")
    frame = None
    for p in pkts:
        frame = dec.decode_video_frame(p)
        if frame is not None:
            break
    assert frame is not None
    assert not isinstance(frame, np.ndarray), "decode_video_frame must return RustDecodedFrame, not eager RGB24"
    assert frame.width == 1280 and frame.height == 720
    assert frame.format in ("nv12", "yuv420p")

    hub = FrameHub()
    hub.publish(rgb_frame=None, av_frame=frame, stream_rotation=0)

    # Top-left quadrant crop across rotations & all output formats
    for rot in (0, 90, 180, 270):
        cfg = TransformConfig(
            crop=CropRect(0.0, 0.0, 0.5, 0.5),
            rotation_deg=rot,
            mirror_h=False,
            fit_mode="stretch",
            out_width=640,
            out_height=360,
        )
        _, rgb = hub.get_output_rgb(cfg)
        assert rgb is not None and rgb.shape == (360, 640, 3)

        _, nv12 = hub.get_output_for_vcam(cfg, "nv12")
        assert nv12 is not None and nv12.size == 640 * 360 * 3 // 2

        _, uyvy = hub.get_output_for_vcam(cfg, "uyvy")
        assert uyvy is not None and uyvy.size == 640 * 360 * 2

    # Verify top-left crop at rot=0 is solid red (zero color bleed)
    tl_cfg = TransformConfig(
        crop=CropRect(0.0, 0.0, 0.5, 0.5),
        rotation_deg=0,
        mirror_h=False,
        fit_mode="stretch",
        out_width=320,
        out_height=180,
    )
    _, tl_rgb = hub.get_output_rgb(tl_cfg)
    assert tl_rgb is not None
    mean_r, mean_g, mean_b = tl_rgb[:, :, 0].mean(), tl_rgb[:, :, 1].mean(), tl_rgb[:, :, 2].mean()
    assert mean_r > 180 and mean_g < 75 and mean_b < 75, f"unexpected TL quadrant RGB: {(mean_r, mean_g, mean_b)}"

    # Edit view oriented preview must also bypass full RGB24 materialization
    _, pv = hub.get_oriented_preview(local_rotation_deg=90, mirror_h=True, max_edge=640)
    assert pv is not None and pv.shape == (640, 360, 3)

    # Critical invariant: LatestFrameBuffer._frame was NEVER eagerly materialized!
    assert hub._buf._frame is None


@pytest.mark.skipif(not rust_enabled(), reason="Rust vcam_core extension disabled or unavailable")
def test_dual_thread_decode_and_transform_overlap() -> None:
    """DecodeWorker (decode thread) and consumer thread (Rayon YUV transform) overlap cleanly without deadlocks."""
    _cfg, pkts = _encode_quadrant_annexb("h264", 1280, 720, num_frames=16)
    dec = ManagedDecoder(engine="rust_native", codec_name="h264")
    hub = FrameHub()
    decoded_count = 0
    done_evt = threading.Event()

    def on_decoded(_seq: int) -> None:
        nonlocal decoded_count
        decoded_count += 1
        if decoded_count >= 8:
            done_evt.set()

    worker = DecodeWorker(dec, hub, on_frame_decoded=on_decoded)
    worker.start()

    consumer_frames = 0
    consumer_errors: list[Exception] = []
    stop_consumer = threading.Event()

    def consumer_loop() -> None:
        nonlocal consumer_frames
        cfg = TransformConfig(
            crop=CropRect(0.1, 0.1, 0.8, 0.8),
            rotation_deg=90,
            mirror_h=True,
            fit_mode="letterbox",
            out_width=640,
            out_height=360,
        )
        while not stop_consumer.is_set():
            try:
                _, nv12 = hub.get_output_for_vcam(cfg, "nv12")
                if nv12 is not None:
                    assert nv12.size == 640 * 360 * 3 // 2
                    consumer_frames += 1
                time.sleep(0.002)
            except Exception as exc:
                consumer_errors.append(exc)
                break

    t = threading.Thread(target=consumer_loop, daemon=True)
    t.start()
    try:
        for i, p in enumerate(pkts):
            worker.submit_frame(p, rotation_deg=0, is_keyframe=(i % 4 == 0))
            time.sleep(0.005)
        assert done_evt.wait(timeout=5.0), f"expected >=8 decoded frames, got {decoded_count}"
        time.sleep(0.05)
    finally:
        stop_consumer.set()
        t.join(timeout=2.0)
        worker.stop()
        dec.close()

    assert not consumer_errors, f"consumer errors: {consumer_errors}"
    assert consumer_frames > 0
    assert hub._buf._frame is None


def test_compute_nvdec_hw_scale_spec_math_and_guards() -> None:
    """Pure math & safety gates for NVDEC silicon crop+resize fast path."""
    full_cfg = TransformConfig(crop=CropRect(0.0, 0.0, 1.0, 1.0), out_width=1280, out_height=720)
    partial_cfg = TransformConfig(crop=CropRect(0.1, 0.1, 0.8, 0.8), out_width=1280, out_height=720)

    # 1. Disabled or unsupported -> None
    assert compute_nvdec_hw_scale_spec(3840, 2160, full_cfg, nvdec_hw_scale_pref="off") is None
    assert compute_nvdec_hw_scale_spec(3840, 2160, full_cfg, supports_hw_scale=False) is None

    # 2. Source <= Output (no downscale benefit) -> None
    assert compute_nvdec_hw_scale_spec(1280, 720, full_cfg) is None
    assert compute_nvdec_hw_scale_spec(640, 480, full_cfg) is None

    # 3. Edit View guard: partial crop must return None so full uncropped canvas stays visible
    assert compute_nvdec_hw_scale_spec(3840, 2160, partial_cfg, in_edit_view=True) is None
    # Full-frame downscale IS allowed in Edit View (full FOV preserved!)
    spec_full = compute_nvdec_hw_scale_spec(3840, 2160, full_cfg, in_edit_view=True)
    assert spec_full == HwScaleSpec(0, 0, 0, 0, 1280, 720)
    assert not spec_full.has_crop

    # 4. Output Preview + 4K partial crop -> exact even-aligned silicon crop + resize
    spec_crop = compute_nvdec_hw_scale_spec(3840, 2160, partial_cfg, in_edit_view=False)
    assert spec_crop is not None
    assert spec_crop.has_crop
    assert spec_crop.crop_top == 216 and spec_crop.crop_bottom == 216
    assert spec_crop.crop_left == 384 and spec_crop.crop_right == 384
    assert spec_crop.out_w == 1280 and spec_crop.out_h == 720
    assert all(v % 2 == 0 for v in (spec_crop.crop_top, spec_crop.crop_bottom, spec_crop.crop_left, spec_crop.crop_right))

    # 5. Rotation 90 deg: CUVID pre-rotation output swaps width/height!
    rot90_cfg = TransformConfig(
        crop=CropRect(0.0, 0.0, 1.0, 1.0),
        rotation_deg=90,
        fit_mode="stretch",
        out_width=1280,
        out_height=720,
    )
    spec_rot = compute_nvdec_hw_scale_spec(3840, 2160, rot90_cfg, in_edit_view=False)
    assert spec_rot is not None
    assert spec_rot.out_w == 720 and spec_rot.out_h == 1280


@pytest.mark.skipif(not rust_enabled(), reason="Rust vcam_core extension disabled or unavailable")
def test_nvdec_real_silicon_crop_resize_4k_to_720p() -> None:
    """Real GPU test (when NVIDIA CUVID present): 4K HEVC -> silicon crop+resize 1280x720 -> revert to 4K."""
    dec = NativeRustDecoder(prefer_hw=True, codec_name="hevc")
    if not dec.supports_hw_crop_resize:
        pytest.skip(f"NVIDIA CUVID not active on this host ({dec.active_backend})")

    _cfg, pkts = _encode_quadrant_annexb("hevc", 3840, 2160, num_frames=6)

    # Phase 2: crop top-left red quadrant (1920x1080) and silicon-scale to 1280x720
    assert dec.set_hw_crop_resize(0, 1080, 0, 1920, 1280, 720) is True
    assert dec.is_hw_scale_active is True
    assert dec.active_backend.endswith("+hwscale")

    frame_p2 = None
    for p in pkts:
        frame_p2 = dec.decode_video_frame(p)
        if frame_p2 is not None:
            break
    assert frame_p2 is not None
    assert frame_p2.width == 1280 and frame_p2.height == 720
    assert frame_p2.hw_pre_cropped is True and frame_p2.hw_pre_resized is True

    # Transform must NOT double-crop when hw_pre_cropped=True -> entire output must be solid red
    rgb = frame_p2.transform_rgb24(0.0, 0.0, 0.5, 0.5, 0, False, True, 1280, 720)
    assert rgb.shape == (720, 1280, 3)
    assert rgb[:, :, 0].mean() > 180 and rgb[:, :, 1].mean() < 75 and rgb[:, :, 2].mean() < 75

    # Revert to Phase 1 full-frame 4K
    assert dec.clear_hw_crop_resize() is False
    assert dec.is_hw_scale_active is False
    frame_p1 = None
    for p in pkts:
        frame_p1 = dec.decode_video_frame(p)
        if frame_p1 is not None:
            break
    assert frame_p1 is not None
    assert frame_p1.width == 3840 and frame_p1.height == 2160
    assert frame_p1.hw_pre_cropped is False and frame_p1.hw_pre_resized is False


def test_mainwindow_nvdec_debounce_and_edit_view_revert() -> None:
    """MainWindow must debounce NVDEC hwscale activation by 1.2s and immediately revert on Edit View."""
    from PySide6.QtWidgets import QApplication
    from vcam_desktop.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    cfg = AppConfig(out_width=1280, out_height=720, nvdec_hw_scale="auto", aspect_mode="free")
    win = MainWindow(config=cfg)
    try:
        # Simulate CUVID-capable decoder and 4K stream source
        win._decoder.supports_hw_crop_resize = True
        win._stream_source_size = (3840, 2160)
        win._canvas.set_frame(
            np.zeros((1080, 1920, 3), dtype=np.uint8),
            is_source_frame=True,
            logical_source_size=(3840, 2160),
        )

        # Partial crop in Edit View -> logical pixel size uses true 4K, NOT capped 1080p preview!
        win._canvas.set_crop_rect(CropRect(0.25, 0.25, 0.5, 0.5), emit_signal=True)
        assert win._canvas.get_crop_pixel_size() == (1920, 1080)
        assert win._active_hw_scale_spec is None
        assert not win._hw_scale_debounce_timer.isActive()

        # Switch to Output Preview -> starts 1.2s debounce (not synchronous)
        win._set_view_mode(True)
        assert win._hw_scale_debounce_timer.isActive()
        assert win._active_hw_scale_spec is None

        # Fire debounce slot -> activates silicon crop+resize spec
        submitted: list[HwScaleSpec | None] = []
        orig_submit = win._decode_worker.submit_hw_scale
        win._decode_worker.submit_hw_scale = lambda s: (submitted.append(s), orig_submit(s))
        win._apply_nvdec_hw_scale_if_eligible()
        assert win._active_hw_scale_spec is not None
        assert win._active_hw_scale_spec.has_crop
        assert submitted[-1] == win._active_hw_scale_spec

        # Switch back to Edit View -> MUST immediately clear hwscale!
        win._set_view_mode(False)
        assert win._active_hw_scale_spec is None
        assert not win._hw_scale_debounce_timer.isActive()
        assert submitted[-1] is None
    finally:
        win.close()
        app.processEvents()


@pytest.mark.skipif(not rust_enabled(), reason="Rust vcam_core extension disabled or unavailable")
def test_native_rust_h264_cuvid_resolution_upsize_1080p_to_2k_to_4k_preserves_hw() -> None:
    """Issue #5 regression: H.264 CUVID upward resolution transitions (1080p -> 2K -> 4K) must stay 100% HW."""
    dec = NativeRustDecoder(prefer_hw=True, codec_name="h264")
    if not dec.supports_hw_crop_resize:
        pytest.skip(f"NVIDIA CUVID not active on this host ({dec.active_backend})")

    _cfg_1080, pkts_1080 = _encode_quadrant_annexb("h264", 1920, 1080, num_frames=6)
    _cfg_2k, pkts_2k = _encode_quadrant_annexb("h264", 2560, 1440, num_frames=6)
    cfg_4k, pkts_4k = _encode_quadrant_annexb("h264", 3840, 2160, num_frames=6)

    # 1. Start at 1080p H.264 on CUVID
    f1080 = None
    for p in pkts_1080:
        f1080 = dec.decode_video_frame(p)
        if f1080 is not None:
            break
    assert f1080 is not None and (f1080.width, f1080.height) == (1920, 1080)
    assert dec.is_hwaccel is True and "h264_cuvid" in dec.active_backend

    # 2. Mid-stream upsize 1080p -> 2K WITHOUT reset() (exercises CUVID rc=-22/-542398533 self-heal!)
    f2k = None
    for p in pkts_2k:
        f2k = dec.decode_video_frame(p)
        if f2k is not None and (f2k.width, f2k.height) == (2560, 1440):
            break
    assert f2k is not None and (f2k.width, f2k.height) == (2560, 1440)
    assert dec.is_hwaccel is True and "h264_cuvid" in dec.active_backend

    # 3. Upsize 2K -> 4K via configure() + packets -> MUST stay h264_cuvid!
    dec.configure(cfg_4k, 3840, 2160)
    f4k = None
    for p in pkts_4k:
        f4k = dec.decode_video_frame(p)
        if f4k is not None and (f4k.width, f4k.height) == (3840, 2160):
            break
    assert f4k is not None and (f4k.width, f4k.height) == (3840, 2160)
    assert dec.is_hwaccel is True and "h264_cuvid" in dec.active_backend

    # 4. Activate Phase 2 NVDEC silicon crop+resize at 4K -> must output 720x404!
    assert dec.set_hw_crop_resize(216, 324, 384, 576, 720, 404) is True
    assert dec.is_hw_scale_active is True
    f4k_p2 = None
    for p in pkts_4k:
        f4k_p2 = dec.decode_video_frame(p)
        if f4k_p2 is not None:
            break
    assert f4k_p2 is not None and (f4k_p2.width, f4k_p2.height) == (720, 404)
    assert f4k_p2.hw_pre_cropped is True and f4k_p2.hw_pre_resized is True

    # 5. reset() cleanly restores full-frame 4K HW CUVID
    dec.reset()
    assert dec.is_hwaccel is True and dec.is_hw_scale_active is False
    f4k_reset = None
    for p in pkts_4k:
        f4k_reset = dec.decode_video_frame(p)
        if f4k_reset is not None:
            break
    assert f4k_reset is not None and (f4k_reset.width, f4k_reset.height) == (3840, 2160)

