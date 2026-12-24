"""Comprehensive orientation, crop-mirror parity, and virtual-camera backend tests."""

from __future__ import annotations

from fractions import Fraction
import os

import av
import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from vcam_desktop.config import AppConfig
from vcam_desktop.media import (
    CropRect,
    FrameHub,
    HwScaleSpec,
    NativeRustDecoder,
    TransformConfig,
    apply_output_mirror_to_config,
    apply_transform,
    backend_resolution_warning,
    compute_nvdec_hw_scale_spec,
)
from vcam_desktop.rust_bridge import rust_enabled
from vcam_desktop.ui.main_window import MainWindow

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _app() -> QApplication:
    inst = QApplication.instance()
    return inst if isinstance(inst, QApplication) else QApplication([])


def _make_asymmetric_pattern(width: int = 320, height: int = 180) -> np.ndarray:
    """Create a 4-quadrant RGB test image with distinct colors + off-center white dot.

    Quadrants:
      TL = Red (225, 35, 35) + white dot near TL corner
      TR = Green (35, 215, 45)
      BL = Blue (35, 65, 225)
      BR = Yellow (225, 215, 35)
    """
    img = np.zeros((height, width, 3), dtype=np.uint8)
    hh, hw = height // 2, width // 2
    img[:hh, :hw] = (225, 35, 35)
    img[:hh, hw:] = (35, 215, 45)
    img[hh:, :hw] = (35, 65, 225)
    img[hh:, hw:] = (225, 215, 35)
    # Asymmetric bright marker in TL quadrant (x in [10%, 22%], y in [10%, 22%])
    y0, y1 = int(height * 0.10), int(height * 0.22)
    x0, x1 = int(width * 0.10), int(width * 0.22)
    img[y0:y1, x0:x1] = (245, 245, 245)
    return img


def _numpy_reference_transform(
    rgb: np.ndarray,
    cfg: TransformConfig,
    *,
    output_mirror_h: bool = False,
) -> np.ndarray:
    """Pure NumPy/Pillow ground-truth transform for parity testing."""
    from PIL import Image

    oriented = rgb
    rot = cfg.rotation_deg % 360
    if rot == 90:
        oriented = np.rot90(oriented, k=-1)
    elif rot == 180:
        oriented = np.rot90(oriented, k=2)
    elif rot == 270:
        oriented = np.rot90(oriented, k=1)
    if cfg.mirror_h:
        oriented = np.ascontiguousarray(oriented[:, ::-1, :])

    oh, ow = oriented.shape[:2]
    crop = cfg.crop.clamped()
    x0 = int(round(crop.x * ow))
    y0 = int(round(crop.y * oh))
    x1 = max(x0 + 1, min(ow, int(round((crop.x + crop.w) * ow))))
    y1 = max(y0 + 1, min(oh, int(round((crop.y + crop.h) * oh))))
    roi = np.ascontiguousarray(oriented[y0:y1, x0:x1])

    out_w, out_h = cfg.out_width, cfg.out_height
    if cfg.fit_mode == "stretch":
        out = np.asarray(Image.fromarray(roi).resize((out_w, out_h), Image.Resampling.BILINEAR), dtype=np.uint8)
    else:
        rh, rw = roi.shape[:2]
        scale = min(out_w / rw, out_h / rh)
        new_w = max(1, min(out_w, int(round(rw * scale))))
        new_h = max(1, min(out_h, int(round(rh * scale))))
        resized = np.asarray(Image.fromarray(roi).resize((new_w, new_h), Image.Resampling.BILINEAR), dtype=np.uint8)
        out = np.zeros((out_h, out_w, 3), dtype=np.uint8)
        off_x = (out_w - new_w) // 2
        off_y = (out_h - new_h) // 2
        out[off_y : off_y + new_h, off_x : off_x + new_w] = resized

    if output_mirror_h:
        out = np.ascontiguousarray(out[:, ::-1, :])
    return out


def _nv12_to_rgb(nv12: np.ndarray, width: int, height: int) -> np.ndarray:
    flat = np.ascontiguousarray(nv12, dtype=np.uint8).reshape(-1)
    vf = av.VideoFrame(width, height, "nv12")
    y_len = width * height
    vf.planes[0].update(memoryview(flat)[:y_len])
    vf.planes[1].update(memoryview(flat)[y_len : y_len + y_len // 2])
    return vf.to_ndarray(format="rgb24")


def _uyvy_to_rgb(uyvy: np.ndarray, width: int, height: int) -> np.ndarray:
    flat = np.ascontiguousarray(uyvy, dtype=np.uint8).reshape(-1)
    vf = av.VideoFrame(width, height, "uyvy422")
    vf.planes[0].update(memoryview(flat)[: width * height * 2])
    return vf.to_ndarray(format="rgb24")


def _encode_h264_pattern(img: np.ndarray, num_frames: int = 8) -> list[bytes]:
    h, w = img.shape[:2]
    enc = av.CodecContext.create("libx264", "w")
    enc.width = w
    enc.height = h
    enc.pix_fmt = "yuv420p"
    enc.time_base = Fraction(1, 30)
    enc.gop_size = 4
    enc.options = {"preset": "ultrafast", "tune": "zerolatency", "x264-params": "repeat-headers=1"}
    enc.open()
    pkts: list[bytes] = []
    for i in range(num_frames):
        vf = av.VideoFrame.from_ndarray(img, format="rgb24").reformat(format="yuv420p")
        vf.pts = i
        for pkt in enc.encode(vf):
            b = bytes(pkt)
            if b:
                pkts.append(b)
    for pkt in enc.encode(None):
        b = bytes(pkt)
        if b:
            pkts.append(b)
    return pkts


def _mean_abs_error(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.mean(np.abs(a.astype(np.int16) - b.astype(np.int16))))


def test_apply_output_mirror_to_config_exact_identity_all_orientations() -> None:
    """apply_output_mirror_to_config(cfg, True) must match post-crop horizontal flip across all transforms."""
    src = _make_asymmetric_pattern(320, 180)
    crops = [
        CropRect(0.0, 0.0, 1.0, 1.0),
        CropRect(0.10, 0.15, 0.55, 0.45),
    ]
    for rot in (0, 90, 180, 270):
        for mirror_h in (False, True):
            for fit_mode in ("stretch", "letterbox"):
                for crop in crops:
                    cfg = TransformConfig(
                        crop=crop,
                        rotation_deg=rot,
                        mirror_h=mirror_h,
                        fit_mode=fit_mode,
                        out_width=160,
                        out_height=120,
                    )
                    # False is strict no-op (zero accidental mirror)
                    assert apply_output_mirror_to_config(cfg, False) == cfg

                    normal = apply_transform(src, cfg)
                    ref_normal = _numpy_reference_transform(src, cfg, output_mirror_h=False)
                    assert _mean_abs_error(normal, ref_normal) < 4.5, (
                        f"Normal orientation mismatch rot={rot} mirror={mirror_h} fit={fit_mode} crop={crop}"
                    )

                    mirrored_cfg = apply_output_mirror_to_config(cfg, True)
                    mirrored = apply_transform(src, mirrored_cfg)
                    ref_mirrored = _numpy_reference_transform(src, cfg, output_mirror_h=True)
                    assert _mean_abs_error(mirrored, ref_mirrored) < 4.5, (
                        f"Output mirror mismatch rot={rot} mirror={mirror_h} fit={fit_mode} crop={crop}"
                    )
                    # Direct symmetry check: mirrored must equal fliplr(normal)
                    assert _mean_abs_error(mirrored, np.fliplr(normal)) < 4.5


def test_orientation_parity_pyav_and_rust_yuv_all_vcam_formats() -> None:
    """Verify rgb, nv12, and uyvy vcam outputs match NumPy ground truth with zero accidental flip."""
    src = _make_asymmetric_pattern(320, 180)
    pkts = _encode_h264_pattern(src, num_frames=8)

    # 1. PyAV VideoFrame path
    av_dec = av.CodecContext.create("h264", "r")
    av_frame = None
    for p in pkts:
        for f in av_dec.decode(av.Packet(p)):
            av_frame = f
            break
        if av_frame is not None:
            break
    assert av_frame is not None

    frames_to_check: list[tuple[str, object]] = [("pyav", av_frame)]

    # 2. RustDecodedFrame zero-4K-RGB YUV path (when Rust core is enabled)
    if rust_enabled():
        rdec = NativeRustDecoder(prefer_hw=True, codec_name="h264")
        rframe = None
        for p in pkts:
            rframe = rdec.decode_video_frame(p)
            if rframe is not None:
                break
        assert rframe is not None
        frames_to_check.append(("rust_yuv", rframe))

    crop = CropRect(0.05, 0.10, 0.65, 0.55)
    for label, decoded_frame in frames_to_check:
        hub = FrameHub()
        hub.publish(rgb_frame=None, av_frame=decoded_frame, stream_rotation=0)

        for rot in (0, 90, 180, 270):
            for mirror_h in (False, True):
                for out_mirror in (False, True):
                    base_cfg = TransformConfig(
                        crop=crop,
                        rotation_deg=rot,
                        mirror_h=mirror_h,
                        fit_mode="stretch",
                        out_width=160,
                        out_height=120,
                    )
                    eff_cfg = apply_output_mirror_to_config(base_cfg, out_mirror)
                    ref = _numpy_reference_transform(src, base_cfg, output_mirror_h=out_mirror)

                    _, rgb = hub.get_output_rgb(eff_cfg)
                    assert rgb is not None
                    # YUV420p encode/decode introduces small chroma edge error; wrong flip/rotation gives MAE > 60
                    assert _mean_abs_error(rgb, ref) < 16.0, (
                        f"{label} RGB mismatch rot={rot} m={mirror_h} out_m={out_mirror}"
                    )

                    _, nv12 = hub.get_output_for_vcam(eff_cfg, "nv12")
                    assert nv12 is not None
                    nv12_rgb = _nv12_to_rgb(nv12, 160, 120)
                    assert _mean_abs_error(nv12_rgb, ref) < 18.0, (
                        f"{label} NV12 mismatch rot={rot} m={mirror_h} out_m={out_mirror}"
                    )

                    _, uyvy = hub.get_output_for_vcam(eff_cfg, "uyvy")
                    assert uyvy is not None
                    uyvy_rgb = _uyvy_to_rgb(uyvy, 160, 120)
                    assert _mean_abs_error(uyvy_rgb, ref) < 18.0, (
                        f"{label} UYVY mismatch rot={rot} m={mirror_h} out_m={out_mirror}"
                    )


@pytest.mark.skipif(not rust_enabled(), reason="Rust vcam_core extension disabled or unavailable")
def test_nvdec_hw_pre_cropped_vcam_mirror_parity() -> None:
    """When NVDEC silicon crop+resize is active (hw_pre_cropped=True), vcam_mirror_h must mirror cleanly."""
    src = _make_asymmetric_pattern(640, 360)
    pkts = _encode_h264_pattern(src, num_frames=12)

    dec = NativeRustDecoder(prefer_hw=True, codec_name="h264")
    if "cuvid" not in dec.active_backend:
        pytest.skip("CUVID hardware decoder not active on this host")

    crop = CropRect(0.10, 0.10, 0.60, 0.60)
    base_cfg = TransformConfig(
        crop=crop,
        rotation_deg=0,
        mirror_h=False,
        fit_mode="stretch",
        out_width=320,
        out_height=180,
    )
    spec = compute_nvdec_hw_scale_spec(
        640,
        360,
        base_cfg,
        stream_rotation=0,
        in_edit_view=False,
        nvdec_hw_scale_pref="auto",
        supports_hw_scale=True,
    )
    assert isinstance(spec, HwScaleSpec)
    if not dec.set_hw_crop_resize(
        spec.crop_top,
        spec.crop_bottom,
        spec.crop_left,
        spec.crop_right,
        spec.out_w,
        spec.out_h,
    ):
        pytest.skip("CUVID silicon hwscale unsupported on this driver")

    frame = None
    for p in pkts:
        frame = dec.decode_video_frame(p)
        if frame is not None:
            break
    assert frame is not None
    assert getattr(frame, "hw_pre_cropped", False) is True

    hub = FrameHub()
    hub.publish(rgb_frame=None, av_frame=frame, stream_rotation=0)

    _, normal = hub.get_output_rgb(base_cfg)
    _, mirrored = hub.get_output_rgb(apply_output_mirror_to_config(base_cfg, True))
    assert normal is not None and mirrored is not None
    assert _mean_abs_error(mirrored, np.fliplr(normal)) < 6.0


def test_main_window_vcam_mirror_toggle_isolated_and_persisted() -> None:
    """Enabling vcam_mirror_h must not mutate mirror_h (preview/OBS/CleanFeed stay unmirrored)."""
    _app()
    cfg = AppConfig(port=0)
    assert cfg.vcam_mirror_h is False
    assert cfg.mirror_h is False

    win = MainWindow(config=cfg)
    try:
        assert win._vcam_mirror_check.isChecked() is False
        win._vcam_mirror_check.setChecked(True)
        assert win._cfg.vcam_mirror_h is True
        assert win._cfg.mirror_h is False

        # Base transform config (used by preview / CleanFeed / OBS) remains unmirrored
        base_tcfg = win._transform
        assert base_tcfg.mirror_h is False

        # VCam-only transform applies output mirror without altering base config
        vcam_tcfg = apply_output_mirror_to_config(base_tcfg, win._cfg.vcam_mirror_h)
        assert vcam_tcfg.mirror_h is True
        assert base_tcfg.mirror_h is False
    finally:
        win.close()


def test_backend_resolution_warning_flags_unitycapture_above_1080p() -> None:
    assert backend_resolution_warning("unitycapture", 1920, 1080) is None
    assert backend_resolution_warning("unitycapture", 1280, 720) is None
    warn_2k = backend_resolution_warning("unitycapture", 2560, 1440)
    assert warn_2k is not None and "1920x1080" in warn_2k
    warn_portrait = backend_resolution_warning("unitycapture", 720, 1280)
    assert warn_portrait is not None and "1920x1080" in warn_portrait
    assert backend_resolution_warning("obs", 3840, 2160) is None
    assert backend_resolution_warning("obs", 1080, 1920) is None
