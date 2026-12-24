"""Thread-safe latest-frame buffer and high-speed ROI crop/rotate/mirror/letterbox pipeline (no OpenCV)."""

from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Any, Literal

import numpy as np
from PIL import Image

from vcam_desktop.rust_bridge import get_rust_core

try:
    import av as _av
except ImportError:  # pragma: no cover - fallback when PyAV is absent
    _av = None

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

    def cache_key(self) -> tuple:
        c = self.crop
        return (
            round(c.x, 5),
            round(c.y, 5),
            round(c.w, 5),
            round(c.h, 5),
            self.rotation_deg % 360,
            bool(self.mirror_h),
            self.fit_mode,
            int(self.out_width),
            int(self.out_height),
        )


def apply_output_mirror_to_config(
    cfg: TransformConfig,
    output_mirror_h: bool,
) -> TransformConfig:
    """Return a TransformConfig producing a post-crop horizontal mirror with zero extra passes.

    Mathematically identical to ``flip_h(crop_and_resize(orient(src, rot, pre_mirror), crop))``
    for both full-frame and off-center partial crops, as well as NVDEC ``hw_pre_cropped`` frames.
    """
    if not output_mirror_h:
        return cfg
    c = cfg.crop.clamped()
    mirrored_crop = CropRect(
        x=max(0.0, 1.0 - (c.x + c.w)),
        y=c.y,
        w=c.w,
        h=c.h,
    ).clamped()
    return TransformConfig(
        crop=mirrored_crop,
        rotation_deg=cfg.rotation_deg,
        mirror_h=not bool(cfg.mirror_h),
        fit_mode=cfg.fit_mode,
        out_width=cfg.out_width,
        out_height=cfg.out_height,
    )


def unrotate_pixel_box(
    src_w: int,
    src_h: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    rotation_deg: int = 0,
    mirror_h: bool = False,
) -> tuple[int, int, int, int]:
    """Map an exact integer pixel box in oriented (rotated+mirrored) space back to source space.

    Allows slicing the ROI BEFORE rotating/copying, cutting memory bandwidth by 50-80% on zoomed crops
    while preserving bit-exact pixel alignment with `orient_frame(...) -> crop`.
    """
    steps = (rotation_deg // 90) % 4
    eff_w = src_h if steps in (1, 3) else src_w

    if mirror_h:
        mx0, mx1 = eff_w - x1, eff_w - x0
    else:
        mx0, mx1 = x0, x1
    my0, my1 = y0, y1

    if steps == 0:
        return mx0, my0, mx1, my1
    if steps == 1:  # 90 deg CW: oriented[r, c] = src[src_h - 1 - c, r]
        return my0, src_h - mx1, my1, src_h - mx0
    if steps == 2:  # 180 deg: oriented[r, c] = src[src_h - 1 - r, src_w - 1 - c]
        return src_w - mx1, src_h - my1, src_w - mx0, src_h - my0
    # steps == 3 (270 deg CW): oriented[r, c] = src[c, src_w - 1 - r]
    return src_w - my1, mx0, src_w - my0, mx1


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


def _resize_rgb_fast(cropped: np.ndarray, target_w: int, target_h: int) -> np.ndarray:
    """Resize RGB24 via FFmpeg libswscale SIMD when PyAV is present, else Pillow bilinear."""
    if _av is not None:
        try:
            if not cropped.flags["C_CONTIGUOUS"]:
                cropped = np.ascontiguousarray(cropped)
            vf = _av.VideoFrame.from_ndarray(cropped, format="rgb24")
            scaled = vf.reformat(
                width=target_w,
                height=target_h,
                format="rgb24",
                interpolation="BILINEAR",
            )
            return scaled.to_ndarray(format="rgb24")
        except Exception:
            pass
    pil_img = Image.fromarray(cropped)
    resized = pil_img.resize((target_w, target_h), Image.Resampling.BILINEAR)
    return np.asarray(resized, dtype=np.uint8)


def convert_rgb_to_vcam_format(frame_rgb: np.ndarray, pixel_format: str) -> np.ndarray:
    """Convert contiguous RGB24 (H, W, 3) to native virtual camera format (NV12 / UYVY / I420 / RGB)."""
    fmt = pixel_format.strip().lower()
    if fmt == "rgb":
        return np.ascontiguousarray(frame_rgb)

    if not frame_rgb.flags["C_CONTIGUOUS"]:
        frame_rgb = np.ascontiguousarray(frame_rgb)

    rc = get_rust_core()
    if rc is not None and fmt in ("nv12", "uyvy"):
        try:
            return rc.rust_convert_rgb24_to_vcam(frame_rgb, fmt)
        except Exception:
            pass

    if _av is None:
        return frame_rgb
    h, w = frame_rgb.shape[:2]
    vf = _av.VideoFrame.from_ndarray(frame_rgb, format="rgb24")
    if fmt == "nv12":
        return vf.reformat(format="nv12").to_ndarray()
    if fmt == "i420":
        return vf.reformat(format="yuv420p").to_ndarray()
    if fmt == "uyvy":
        uyvy_vf = vf.reformat(format="uyvy422")
        plane = uyvy_vf.planes[0]
        raw = np.frombuffer(plane, dtype=np.uint8)
        stride = plane.line_size
        if stride == w * 2:
            return raw[: h * w * 2].copy()
        rows = raw[: h * stride].reshape((h, stride))
        return np.ascontiguousarray(rows[:, : w * 2]).reshape(-1)
    return frame_rgb


@dataclass(frozen=True, slots=True)
class HwScaleSpec:
    """NVIDIA NVDEC silicon crop + resize parameters (in unrotated source orientation)."""

    crop_top: int
    crop_bottom: int
    crop_left: int
    crop_right: int
    out_w: int
    out_h: int

    @property
    def has_crop(self) -> bool:
        return (self.crop_top | self.crop_bottom | self.crop_left | self.crop_right) > 0


def compute_nvdec_hw_scale_spec(
    src_w: int,
    src_h: int,
    cfg: TransformConfig,
    *,
    stream_rotation: int = 0,
    in_edit_view: bool = False,
    nvdec_hw_scale_pref: str = "auto",
    supports_hw_scale: bool = True,
) -> HwScaleSpec | None:
    """Compute even-aligned NVDEC silicon `crop + resize` parameters when profitable & safe.

    Safety gates:
    - Disabled when `nvdec_hw_scale_pref != "auto"` or decoder lacks CUVID support.
    - In Edit View with a partial crop box, returns `None` so full uncropped FOV stays visible for dragging.
    - Only activates on net downscale (saves >= 15% pixels vs source and never upscales inside CUVID).
    - Swaps `(pre_w, pre_h)` automatically for 90°/270° rotations so CUVID outputs ready-to-transpose portrait NV12.
    """
    if nvdec_hw_scale_pref != "auto" or not supports_hw_scale:
        return None
    if src_w < 64 or src_h < 64:
        return None

    total_rot = (cfg.rotation_deg + stream_rotation) % 360
    steps = (total_rot // 90) % 4
    eff_w, eff_h = (src_h, src_w) if steps in (1, 3) else (src_w, src_h)

    c = cfg.crop.clamped()
    is_partial_crop = c.x > 1e-3 or c.y > 1e-3 or c.w < 0.999 or c.h < 0.999
    if in_edit_view and is_partial_crop:
        return None

    if is_partial_crop:
        x0, y0, x1, y1 = c.to_pixel_box(eff_w, eff_h)
        raw_sx0, raw_sy0, raw_sx1, raw_sy1 = unrotate_pixel_box(
            src_w, src_h, x0, y0, x1, y1, rotation_deg=total_rot, mirror_h=cfg.mirror_h
        )
        sx0 = (raw_sx0 & ~1)
        sy0 = (raw_sy0 & ~1)
        sx1 = min(src_w, max(sx0 + 16, (raw_sx1 + 1) & ~1))
        sy1 = min(src_h, max(sy0 + 16, (raw_sy1 + 1) & ~1))
        crop_left = max(0, sx0)
        crop_top = max(0, sy0)
        crop_right = max(0, (src_w - sx1) & ~1)
        crop_bottom = max(0, (src_h - sy1) & ~1)
    else:
        crop_left = crop_top = crop_right = crop_bottom = 0

    sub_w = src_w - crop_left - crop_right
    sub_h = src_h - crop_top - crop_bottom
    if sub_w < 32 or sub_h < 32:
        return None

    crop_w, crop_h = (sub_h, sub_w) if steps in (1, 3) else (sub_w, sub_h)
    out_w = max(16, int(cfg.out_width)) & ~1
    out_h = max(16, int(cfg.out_height)) & ~1

    if cfg.fit_mode == "stretch":
        target_w, target_h = out_w, out_h
    else:
        scale = min(out_w / float(crop_w), out_h / float(crop_h))
        target_w = max(16, min(out_w, int(round(crop_w * scale)))) & ~1
        target_h = max(16, min(out_h, int(round(crop_h * scale)))) & ~1

    pre_w, pre_h = (target_h, target_w) if steps in (1, 3) else (target_w, target_h)
    # Require true downscale in both axes and >= 15% PCIe pixel savings over full-frame decode
    if pre_w > sub_w or pre_h > sub_h:
        return None
    if pre_w * pre_h > int(src_w * src_h * 0.85):
        return None

    return HwScaleSpec(
        crop_top=crop_top,
        crop_bottom=crop_bottom,
        crop_left=crop_left,
        crop_right=crop_right,
        out_w=pre_w,
        out_h=pre_h,
    )


def fast_transform_avframe_to_vcam(
    av_frame: Any,
    cfg: TransformConfig,
    pixel_format: str,
) -> np.ndarray | None:
    """Zero-4K-RGB fast path from native `RustDecodedFrame` or PyAV `VideoFrame` to `RGB24`/`NV12`/`UYVY`.

    - For `RustDecodedFrame`: ALWAYS runs direct multi-core Rayon YUV/NV12 crop+resize+rotate+mirror
      without EVER allocating a 4K RGB24 frame (for all crops, rotations, and formats).
    - For PyAV `av.VideoFrame`: runs direct `libswscale` when unrotated full-frame, or Rust NV12 direct
      SIMD when PyAV frame is NV12.
    """
    if av_frame is None:
        return None

    fmt = pixel_format.strip().lower()
    out_w = max(16, int(cfg.out_width)) & ~1
    out_h = max(16, int(cfg.out_height)) & ~1

    # 1. Native RustDecodedFrame fast path (supports ALL crops, ALL rotations, ALL mirror/fit modes!)
    if hasattr(av_frame, "transform_rgb24"):
        c = cfg.crop.clamped()
        rot = int(cfg.rotation_deg % 360)
        stretch = cfg.fit_mode == "stretch"
        try:
            if fmt == "rgb":
                return av_frame.transform_rgb24(
                    float(c.x),
                    float(c.y),
                    float(c.w),
                    float(c.h),
                    rot,
                    bool(cfg.mirror_h),
                    stretch,
                    out_w,
                    out_h,
                )
            if fmt in ("nv12", "uyvy"):
                return av_frame.transform_to_vcam(
                    float(c.x),
                    float(c.y),
                    float(c.w),
                    float(c.h),
                    rot,
                    bool(cfg.mirror_h),
                    stretch,
                    out_w,
                    out_h,
                    fmt,
                )
        except Exception:
            return None

    # 2. PyAV VideoFrame zero-copy NV12 -> Rust direct YUV multi-core path (any crop/rot/mirror!)
    if hasattr(av_frame, "format") and getattr(av_frame.format, "name", "") == "nv12":
        rc = get_rust_core()
        if rc is not None and hasattr(rc, "rust_transform_nv12_to_rgb24") and fmt in ("rgb", "nv12", "uyvy"):
            try:
                y_plane = av_frame.planes[0]
                uv_plane = av_frame.planes[1]
                c = cfg.crop.clamped()
                rot = int(cfg.rotation_deg % 360)
                stretch = cfg.fit_mode == "stretch"
                if fmt == "rgb":
                    return rc.rust_transform_nv12_to_rgb24(
                        y_plane,
                        uv_plane,
                        int(y_plane.line_size),
                        int(uv_plane.line_size),
                        int(av_frame.width),
                        int(av_frame.height),
                        float(c.x),
                        float(c.y),
                        float(c.w),
                        float(c.h),
                        rot,
                        bool(cfg.mirror_h),
                        stretch,
                        out_w,
                        out_h,
                    )
                return rc.rust_transform_nv12_to_vcam(
                    y_plane,
                    uv_plane,
                    int(y_plane.line_size),
                    int(uv_plane.line_size),
                    int(av_frame.width),
                    int(av_frame.height),
                    float(c.x),
                    float(c.y),
                    float(c.w),
                    float(c.h),
                    rot,
                    bool(cfg.mirror_h),
                    stretch,
                    out_w,
                    out_h,
                    fmt,
                )
            except Exception:
                pass

    # 3. PyAV libswscale full-frame unrotated fast path
    if _av is None or not hasattr(av_frame, "reformat"):
        return None
    if (cfg.rotation_deg % 360) != 0 or cfg.mirror_h:
        return None
    c = cfg.crop.clamped()
    if c.x > 1e-4 or c.y > 1e-4 or c.w < 0.9999 or c.h < 0.9999:
        return None

    src_w = int(av_frame.width)
    src_h = int(av_frame.height)
    if cfg.fit_mode != "stretch":
        scale = min(out_w / max(1, src_w), out_h / max(1, src_h))
        tw = max(1, min(out_w, int(round(src_w * scale))))
        th = max(1, min(out_h, int(round(src_h * scale))))
        if tw != out_w or th != out_h:
            return None

    try:
        if fmt == "nv12":
            return av_frame.reformat(
                width=out_w, height=out_h, format="nv12", interpolation="BILINEAR"
            ).to_ndarray()
        if fmt == "i420":
            return av_frame.reformat(
                width=out_w, height=out_h, format="yuv420p", interpolation="BILINEAR"
            ).to_ndarray()
        if fmt == "uyvy":
            uyvy_vf = av_frame.reformat(
                width=out_w, height=out_h, format="uyvy422", interpolation="BILINEAR"
            )
            plane = uyvy_vf.planes[0]
            raw = np.frombuffer(plane, dtype=np.uint8)
            stride = plane.line_size
            if stride == out_w * 2:
                return raw[: out_h * out_w * 2].copy()
            rows = raw[: out_h * stride].reshape((out_h, stride))
            return np.ascontiguousarray(rows[:, : out_w * 2]).reshape(-1)
        if fmt == "rgb":
            return av_frame.reformat(
                width=out_w, height=out_h, format="rgb24", interpolation="BILINEAR"
            ).to_ndarray(format="rgb24")
    except Exception:
        return None
    return None


def apply_transform(frame_rgb: np.ndarray, cfg: TransformConfig) -> np.ndarray:
    """Transform source RGB24 frame into exact (out_height, out_width, 3) uint8 output.

    Uses GIL-free Rust SIMD (`vcam_core`) when available, else crop-before-rotate + libswscale/Pillow.
    """
    rc = get_rust_core()
    if rc is not None and frame_rgb.ndim == 3 and frame_rgb.shape[2] == 3:
        src = frame_rgb if frame_rgb.flags["C_CONTIGUOUS"] else np.ascontiguousarray(frame_rgb)
        c = cfg.crop.clamped()
        try:
            return rc.rust_transform_rgb24(
                src,
                float(c.x),
                float(c.y),
                float(c.w),
                float(c.h),
                int(cfg.rotation_deg % 360),
                bool(cfg.mirror_h),
                cfg.fit_mode == "stretch",
                max(16, int(cfg.out_width)),
                max(16, int(cfg.out_height)),
            )
        except Exception:
            pass

    raw_h, raw_w = frame_rgb.shape[:2]
    steps = (cfg.rotation_deg // 90) % 4
    eff_w, eff_h = (raw_h, raw_w) if steps in (1, 3) else (raw_w, raw_h)

    x0, y0, x1, y1 = cfg.crop.to_pixel_box(eff_w, eff_h)
    sx0, sy0, sx1, sy1 = unrotate_pixel_box(
        raw_w,
        raw_h,
        x0,
        y0,
        x1,
        y1,
        rotation_deg=cfg.rotation_deg,
        mirror_h=cfg.mirror_h,
    )
    # Zero-copy slice in source space, then rotate/mirror ONLY the cropped ROI
    sub = frame_rgb[sy0:sy1, sx0:sx1]
    cropped = orient_frame(sub, rotation_deg=cfg.rotation_deg, mirror_h=cfg.mirror_h)
    crop_h, crop_w = cropped.shape[:2]

    out_w = max(16, int(cfg.out_width))
    out_h = max(16, int(cfg.out_height))

    if crop_w == out_w and crop_h == out_h:
        return np.ascontiguousarray(cropped)

    if cfg.fit_mode == "stretch":
        return _resize_rgb_fast(cropped, out_w, out_h)

    # Letterbox: preserve aspect ratio and center on black canvas
    scale = min(out_w / crop_w, out_h / crop_h)
    target_w = max(1, min(out_w, int(round(crop_w * scale))))
    target_h = max(1, min(out_h, int(round(crop_h * scale))))
    resized = _resize_rgb_fast(cropped, target_w, target_h)

    if target_w == out_w and target_h == out_h:
        return resized

    canvas = np.zeros((out_h, out_w, 3), dtype=np.uint8)
    off_x = (out_w - target_w) // 2
    off_y = (out_h - target_h) // 2
    canvas[off_y : off_y + target_h, off_x : off_x + target_w] = resized
    return canvas


class LatestFrameBuffer:
    """Single-slot lock-guarded buffer that overwrites stale frames to cap latency."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._frame: np.ndarray | None = None
        self._av_frame: Any | None = None
        self._seq: int = 0
        self._stream_rotation: int = 0

    def put(
        self,
        frame: np.ndarray | None,
        stream_rotation: int = 0,
        *,
        av_frame: Any | None = None,
    ) -> int:
        with self._lock:
            self._frame = frame
            self._av_frame = av_frame
            self._stream_rotation = stream_rotation
            self._seq += 1
            return self._seq

    def get(self) -> tuple[int, np.ndarray | None, int]:
        with self._lock:
            if self._frame is None and self._av_frame is not None:
                try:
                    if hasattr(self._av_frame, "to_rgb24"):
                        self._frame = self._av_frame.to_rgb24()
                    else:
                        self._frame = self._av_frame.to_ndarray(format="rgb24")
                except Exception:
                    return self._seq, None, self._stream_rotation
            return self._seq, self._frame, self._stream_rotation

    def get_with_av(self) -> tuple[int, np.ndarray | None, Any | None, int]:
        with self._lock:
            return self._seq, self._frame, self._av_frame, self._stream_rotation

    def clear(self) -> None:
        with self._lock:
            self._frame = None
            self._av_frame = None
            self._stream_rotation = 0
            self._seq += 1
