"""Unit tests for ROI cropping, aspect locking, rotation, mirroring, and letterbox output."""

from __future__ import annotations

import numpy as np

from vcam_desktop.media.pipeline import (
    CropRect,
    LatestFrameBuffer,
    TransformConfig,
    apply_transform,
    compute_crop_pixel_size,
)


def _quadrant_image(width: int = 400, height: int = 200) -> np.ndarray:
    """Create a 4-color quadrant test image: TL=Red, TR=Green, BL=Blue, BR=White."""
    img = np.zeros((height, width, 3), dtype=np.uint8)
    img[: height // 2, : width // 2] = (255, 0, 0)
    img[: height // 2, width // 2 :] = (0, 255, 0)
    img[height // 2 :, : width // 2] = (0, 0, 255)
    img[height // 2 :, width // 2 :] = (255, 255, 255)
    return img


def test_crop_top_left_quadrant() -> None:
    src = _quadrant_image(400, 200)
    cfg = TransformConfig(
        crop=CropRect(0.0, 0.0, 0.5, 0.5),
        fit_mode="stretch",
        out_width=160,
        out_height=90,
    )
    out = apply_transform(src, cfg)
    assert out.shape == (90, 160, 3)
    # Entire output should be red
    assert np.all(out[:, :, 0] == 255)
    assert np.all(out[:, :, 1] == 0)
    assert np.all(out[:, :, 2] == 0)


def test_mirror_horizontal_swaps_left_and_right() -> None:
    src = _quadrant_image(400, 200)
    cfg = TransformConfig(
        crop=CropRect(0.0, 0.0, 0.5, 0.5),
        mirror_h=True,
        fit_mode="stretch",
        out_width=100,
        out_height=100,
    )
    out = apply_transform(src, cfg)
    # After horizontal mirror, top-left becomes original top-right (Green)
    assert tuple(out[50, 50]) == (0, 255, 0)


def test_rotate_90_clockwise_and_pixel_size() -> None:
    src = _quadrant_image(400, 200)
    # Rotating 400x200 by 90 deg CW produces 200x400 where original BL (Blue) moves to TL
    w, h = compute_crop_pixel_size(400, 200, CropRect(0.0, 0.0, 1.0, 1.0), rotation_deg=90)
    assert (w, h) == (200, 400)

    cfg = TransformConfig(
        crop=CropRect(0.0, 0.0, 0.5, 0.5),
        rotation_deg=90,
        fit_mode="stretch",
        out_width=64,
        out_height=64,
    )
    out = apply_transform(src, cfg)
    assert tuple(out[32, 32]) == (0, 0, 255)


def test_letterbox_preserves_aspect_with_black_bars() -> None:
    # Tall 100x200 red strip output into 320x180 (16:9) letterbox -> black bars on left/right
    src = np.full((200, 100, 3), (220, 40, 40), dtype=np.uint8)
    cfg = TransformConfig(
        crop=CropRect(0.0, 0.0, 1.0, 1.0),
        fit_mode="letterbox",
        out_width=320,
        out_height=180,
    )
    out = apply_transform(src, cfg)
    assert out.shape == (180, 320, 3)
    # Left & right edges are black bars
    assert tuple(out[90, 0]) == (0, 0, 0)
    assert tuple(out[90, 319]) == (0, 0, 0)
    # Center is red content
    assert tuple(out[90, 160]) == (220, 40, 40)


def test_aspect_fit_and_latest_frame_buffer() -> None:
    fitted = CropRect(0.1, 0.1, 0.8, 0.8).fitted_to_aspect(16 / 9, img_w=1000, img_h=1000)
    x0, y0, x1, y1 = fitted.to_pixel_box(1000, 1000)
    actual_ratio = (x1 - x0) / (y1 - y0)
    assert abs(actual_ratio - 16 / 9) < 0.03

    buf = LatestFrameBuffer()
    seq0, f0, _ = buf.get()
    assert seq0 == 0 and f0 is None
    arr = np.zeros((10, 10, 3), dtype=np.uint8)
    buf.put(arr, stream_rotation=90)
    seq1, f1, rot1 = buf.get()
    assert seq1 == 1 and f1 is arr and rot1 == 90


def test_max_fitted_to_aspect_full_and_cross_orientation() -> None:
    # Same aspect ratios must select 100% full frame exactly
    assert CropRect.max_fitted_to_aspect(16 / 9, 1920, 1080) == CropRect(0.0, 0.0, 1.0, 1.0)
    assert CropRect.max_fitted_to_aspect(9 / 16, 720, 1280) == CropRect(0.0, 0.0, 1.0, 1.0)
    assert CropRect.max_fitted_to_aspect(1.0, 1080, 1080) == CropRect(0.0, 0.0, 1.0, 1.0)

    # Cross-aspect: 16:9 source fitted to 9:16 output -> full height (h == 1.0), centered
    v_crop = CropRect.max_fitted_to_aspect(9 / 16, 1920, 1080)
    assert abs(v_crop.h - 1.0) < 1e-6
    assert abs(v_crop.y) < 1e-6
    assert abs((v_crop.x + v_crop.w * 0.5) - 0.5) < 1e-6
    x0, y0, x1, y1 = v_crop.to_pixel_box(1920, 1080)
    assert y1 - y0 == 1080
    assert abs((x1 - x0) / (y1 - y0) - (9 / 16)) < 0.01

    # Cross-aspect: 9:16 source fitted to 16:9 output -> full width (w == 1.0), centered
    h_crop = CropRect.max_fitted_to_aspect(16 / 9, 720, 1280)
    assert abs(h_crop.w - 1.0) < 1e-6
    assert abs(h_crop.x) < 1e-6
    assert abs((h_crop.y + h_crop.h * 0.5) - 0.5) < 1e-6
    x0, y0, x1, y1 = h_crop.to_pixel_box(720, 1280)
    assert x1 - x0 == 720
    assert abs((x1 - x0) / (y1 - y0) - (16 / 9)) < 0.01

    # Cross-aspect: 16:9 source fitted to 4:3 output -> full height (h == 1.0), centered
    c43 = CropRect.max_fitted_to_aspect(4 / 3, 1920, 1080)
    assert abs(c43.h - 1.0) < 1e-6
    assert abs((c43.x + c43.w * 0.5) - 0.5) < 1e-6
