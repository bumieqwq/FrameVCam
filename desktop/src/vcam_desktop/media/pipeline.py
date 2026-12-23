"""Thread-safe latest-frame buffer and ROI crop/rotate/mirror/letterbox pipeline (no OpenCV)."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Literal

import numpy as np
from PIL import Image

MIN_CROP_FRACTION = 0.05


@dataclass(frozen=True, slots=True)
class CropRect:
    """Normalized ROI rectangle in [0.0, 1.0] coordinates of the oriented source frame."""

    x: float = 0.0
    y: float = 0.0
    w: float = 1.0
    h: float = 1.0

    def clamped(self, min_size: float = MIN_CROP_FRACTION) -> CropRect:
        w = max(min_size, min(1.0, float(self.w)))
        h = max(min_size, min(1.0, float(self.h)))
        x = max(0.0, min(1.0 - w, float(self.x)))
        y = max(0.0, min(1.0 - h, float(self.y)))
        return CropRect(x=x, y=y, w=w, h=h)

    def to_pixel_box(self, img_w: int, img_h: int) -> tuple[int, int, int, int]:
        c = self.clamped()
        x0 = max(0, min(img_w - 2, int(round(c.x * img_w))))
        y0 = max(0, min(img_h - 2, int(round(c.y * img_h))))
        x1 = max(x0 + 2, min(img_w, int(round((c.x + c.w) * img_w))))
        y1 = max(y0 + 2, min(img_h, int(round((c.y + c.h) * img_h))))
        return x0, y0, x1, y1

    def fitted_to_aspect(self, target_aspect: float, img_w: int, img_h: int) -> CropRect:
        """Adjust rectangle around its center so pixel width/height matches target_aspect."""
        if img_w <= 0 or img_h <= 0 or target_aspect <= 0:
            return self.clamped()
        c = self.clamped()
        cx = (c.x + c.w * 0.5) * img_w
        cy = (c.y + c.h * 0.5) * img_h
        pw = c.w * img_w
        ph = c.h * img_h

        if pw / ph > target_aspect:
            pw = ph * target_aspect
        else:
            ph = pw / target_aspect

        if pw > img_w:
            pw = float(img_w)
            ph = pw / target_aspect
        if ph > img_h:
            ph = float(img_h)
            pw = ph * target_aspect

        nw = pw / img_w
        nh = ph / img_h
        nx = cx / img_w - nw * 0.5
        ny = cy / img_h - nh * 0.5
        return CropRect(x=nx, y=ny, w=nw, h=nh).clamped()

    @classmethod
    def max_fitted_to_aspect(cls, target_aspect: float, img_w: int, img_h: int) -> CropRect:
        """Return the largest centered rectangle within [0, 1]^2 matching target_aspect."""
        if img_w <= 0 or img_h <= 0 or target_aspect <= 0:
            return cls(0.0, 0.0, 1.0, 1.0)
        src_aspect = float(img_w) / float(img_h)
        if abs(src_aspect - target_aspect) < 1e-4:
            return cls(0.0, 0.0, 1.0, 1.0)
        return cls(0.0, 0.0, 1.0, 1.0).fitted_to_aspect(target_aspect, img_w, img_h)


@dataclass(slots=True)
class TransformConfig:
    crop: CropRect = CropRect()
    rotation_deg: int = 0
    mirror_h: bool = False
    fit_mode: Literal["letterbox", "stretch"] = "letterbox"
    out_width: int = 1280
    out_height: int = 720


def orient_frame(frame_rgb: np.ndarray, rotation_deg: int = 0, mirror_h: bool = False) -> np.ndarray:
    """Apply clockwise 90-degree rotation steps and optional horizontal mirror."""
    steps = (rotation_deg // 90) % 4
    img = frame_rgb
    if steps == 1:
        img = np.rot90(img, k=-1)
    elif steps == 2:
        img = np.rot90(img, k=2)
    elif steps == 3:
        img = np.rot90(img, k=1)

    if mirror_h:
        img = img[:, ::-1, :]

    if not img.flags["C_CONTIGUOUS"]:
        img = np.ascontiguousarray(img)
    return img


def compute_crop_pixel_size(
    src_w: int,
    src_h: int,
    crop: CropRect,
    rotation_deg: int = 0,
) -> tuple[int, int]:
    steps = (rotation_deg // 90) % 4
    eff_w, eff_h = (src_h, src_w) if steps in (1, 3) else (src_w, src_h)
    x0, y0, x1, y1 = crop.to_pixel_box(eff_w, eff_h)
    return x1 - x0, y1 - y0


def apply_transform(frame_rgb: np.ndarray, cfg: TransformConfig) -> np.ndarray:
    """Transform source RGB24 frame into exact (out_height, out_width, 3) uint8 output."""
    oriented = orient_frame(frame_rgb, rotation_deg=cfg.rotation_deg, mirror_h=cfg.mirror_h)
    src_h, src_w = oriented.shape[:2]

    x0, y0, x1, y1 = cfg.crop.to_pixel_box(src_w, src_h)
    cropped = oriented[y0:y1, x0:x1]
    crop_h, crop_w = cropped.shape[:2]

    out_w = max(16, int(cfg.out_width))
    out_h = max(16, int(cfg.out_height))

    if crop_w == out_w and crop_h == out_h:
        return np.ascontiguousarray(cropped)

    pil_img = Image.fromarray(cropped)

    if cfg.fit_mode == "stretch":
        resized = pil_img.resize((out_w, out_h), Image.Resampling.BILINEAR)
        return np.asarray(resized, dtype=np.uint8)

    # Letterbox: preserve aspect ratio and center on black canvas
    scale = min(out_w / crop_w, out_h / crop_h)
    target_w = max(1, min(out_w, int(round(crop_w * scale))))
    target_h = max(1, min(out_h, int(round(crop_h * scale))))
    resized = pil_img.resize((target_w, target_h), Image.Resampling.BILINEAR)

    if target_w == out_w and target_h == out_h:
        return np.asarray(resized, dtype=np.uint8)

    canvas = np.zeros((out_h, out_w, 3), dtype=np.uint8)
    off_x = (out_w - target_w) // 2
    off_y = (out_h - target_h) // 2
    canvas[off_y : off_y + target_h, off_x : off_x + target_w] = np.asarray(
        resized, dtype=np.uint8
    )
    return canvas


class LatestFrameBuffer:
    """Single-slot lock-guarded buffer that overwrites stale frames to cap latency."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._frame: np.ndarray | None = None
        self._seq: int = 0
        self._stream_rotation: int = 0

    def put(self, frame: np.ndarray, stream_rotation: int = 0) -> int:
        with self._lock:
            self._frame = frame
            self._stream_rotation = stream_rotation
            self._seq += 1
            return self._seq

    def get(self) -> tuple[int, np.ndarray | None, int]:
        with self._lock:
            return self._seq, self._frame, self._stream_rotation

    def clear(self) -> None:
        with self._lock:
            self._frame = None
            self._stream_rotation = 0
            self._seq += 1
