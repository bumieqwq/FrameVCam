"""Decoupled asynchronous DecodeWorker + multi-consumer cached FrameHub.

Eliminates two major desktop bottlenecks:
1. Decouples H.264/HEVC decoding from TCP/UDP socket receive loops so high-bitrate decoding
   never overflows OS UDP receive buffers or stalls TCP heartbeat RTT echoes.
2. Caches transformed output frames by `(frame_seq, transform_key, pixel_format)` so VirtualCam,
   OBS HTTP streams, CleanFeedWindow, and CropCanvas share one transform per decoded frame.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
import logging
import threading
import time
from typing import Any

import numpy as np

from vcam_desktop.debug_telemetry import percentile

from vcam_desktop.media.decoder import BaseH264Decoder
from vcam_desktop.media.pipeline import (
    HwScaleSpec,
    LatestFrameBuffer,
    TransformConfig,
    apply_transform,
    convert_rgb_to_vcam_format,
    fast_transform_avframe_to_vcam,
    orient_frame,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _QueuedUnit:
    kind: str  # "config" | "frame" | "reset" | "codec" | "engine" | "hw_scale"
    payload: bytes = b""
    rotation_deg: int = 0
    is_keyframe: bool = False
    codec_name: str = ""
    engine_name: str = ""
    hw_scale_spec: HwScaleSpec | None = None
    generation: int = 0


class DecodeWorker:
    """Dedicated background decode thread with keyframe-preserving bounded queue."""

    def __init__(
        self,
        decoder: BaseH264Decoder,
        frame_hub: FrameHub,
        on_frame_decoded: Callable[[int], None] | None = None,
        on_decode_error_streak: Callable[[str, int], None] | None = None,
        on_engine_fallback: Callable[[str, str, str], None] | None = None,
        max_queue: int = 4,
    ) -> None:
        self._decoder = decoder
        self._hub = frame_hub
        self._on_frame_decoded = on_frame_decoded
        self._on_decode_error_streak = on_decode_error_streak
        self._on_engine_fallback = on_engine_fallback
        self._max_queue = max(2, int(max_queue))

        self._cond = threading.Condition()
        self._queue: deque[_QueuedUnit] = deque()
        self._running = False
        self._thread: threading.Thread | None = None
        self._dropped_frames = 0
        self._keyframe_fail_streak = 0
        self._awaiting_config_or_kf = False
        self._decode_ms_samples: deque[float] = deque(maxlen=120)
        self._decoded_total = 0

    @property
    def dropped_frames(self) -> int:
        with self._cond:
            return self._dropped_frames

    def perf_snapshot(self) -> dict[str, float | int]:
        with self._cond:
            samples = list(self._decode_ms_samples)
            dropped = self._dropped_frames
            decoded_total = self._decoded_total
        return {
            "decode_p50_ms": round(percentile(samples, 50), 3),
            "decode_p95_ms": round(percentile(samples, 95), 3),
            "decoded_total": decoded_total,
            "dropped_frames": dropped,
        }

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, name="vcam-decode-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._cond:
            self._running = False
            self._queue.clear()
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def submit_config(self, sps_pps: bytes) -> None:
        with self._cond:
            self._queue.append(_QueuedUnit(kind="config", payload=bytes(sps_pps)))
            self._cond.notify()

    def submit_reset(self) -> None:
        # Advance FrameHub generation first so any frame mid-decode on the worker thread
        # is atomically discarded and cannot resurrect a stale image after clear().
        gen = self._hub.clear()
        with self._cond:
            self._queue.clear()
            self._awaiting_config_or_kf = True
            self._queue.append(_QueuedUnit(kind="reset", generation=gen))
            self._cond.notify()

    def submit_codec(self, codec_name: str) -> None:
        with self._cond:
            self._queue.clear()
            self._awaiting_config_or_kf = True
            self._queue.append(_QueuedUnit(kind="codec", codec_name=codec_name))
            self._cond.notify()

    def submit_engine(self, engine_name: str) -> None:
        with self._cond:
            self._queue.clear()
            self._awaiting_config_or_kf = True
            self._queue.append(_QueuedUnit(kind="engine", engine_name=engine_name))
            self._cond.notify()

    def submit_hw_scale(self, spec: HwScaleSpec | None) -> None:
        """Apply or clear NVDEC silicon crop+resize cleanly on the decode worker thread."""
        with self._cond:
            # Coalesce any pending hw_scale commands so rapid UI drags never pile up reopens
            self._queue = deque(u for u in self._queue if u.kind != "hw_scale")
            self._queue.append(_QueuedUnit(kind="hw_scale", hw_scale_spec=spec))
            self._cond.notify()

    def submit_frame(self, payload: bytes, rotation_deg: int, is_keyframe: bool) -> None:
        gen = self._hub.generation
        with self._cond:
            # While switching codec or resetting stream, drop trailing non-keyframe P-frames cleanly
            if self._awaiting_config_or_kf and not is_keyframe:
                return
            # Cap latency: if backlog exceeds max_queue, evict oldest non-keyframe P-frame first
            frame_items = sum(1 for item in self._queue if item.kind == "frame")
            if frame_items >= self._max_queue:
                if not is_keyframe:
                    self._dropped_frames += 1
                    return
                evicted = False
                for idx, item in enumerate(self._queue):
                    if item.kind == "frame" and not item.is_keyframe:
                        del self._queue[idx]
                        self._dropped_frames += 1
                        evicted = True
                        break
                if not evicted:
                    # Drop oldest queued frame so fresh keyframe gets decoded immediately
                    for idx, item in enumerate(self._queue):
                        if item.kind == "frame":
                            del self._queue[idx]
                            self._dropped_frames += 1
                            break
            self._queue.append(
                _QueuedUnit(
                    kind="frame",
                    payload=payload,
                    rotation_deg=rotation_deg,
                    is_keyframe=is_keyframe,
                    generation=gen,
                )
            )
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                while self._running and not self._queue:
                    self._cond.wait(timeout=0.2)
                if not self._running:
                    break
                unit = self._queue.popleft()

            if unit.kind == "reset":
                self._decoder.reset()
                self._keyframe_fail_streak = 0
                continue
            if unit.kind == "codec":
                self._decoder.set_codec(unit.codec_name)
                self._keyframe_fail_streak = 0
                continue
            if unit.kind == "engine":
                if hasattr(self._decoder, "set_engine"):
                    actual_eng, fb_reason = self._decoder.set_engine(unit.engine_name)
                    if fb_reason and self._on_engine_fallback is not None:
                        self._on_engine_fallback(unit.engine_name, actual_eng, fb_reason)
                self._keyframe_fail_streak = 0
                continue
            if unit.kind == "hw_scale":
                spec = unit.hw_scale_spec
                if spec is None:
                    self._decoder.clear_hw_crop_resize()
                else:
                    self._decoder.set_hw_crop_resize(
                        spec.crop_top,
                        spec.crop_bottom,
                        spec.crop_left,
                        spec.crop_right,
                        spec.out_w,
                        spec.out_h,
                    )
                continue
            if unit.kind == "config":
                self._decoder.configure(unit.payload)
                with self._cond:
                    self._awaiting_config_or_kf = False
                continue

            if unit.generation != self._hub.generation:
                continue

            t0 = time.perf_counter()
            decoded = self._decoder.decode_video_frame(unit.payload)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if decoded is not None:
                if isinstance(decoded, np.ndarray):
                    seq = self._hub.publish_if_generation(
                        unit.generation,
                        rgb_frame=decoded,
                        av_frame=None,
                        stream_rotation=unit.rotation_deg,
                    )
                else:
                    seq = self._hub.publish_if_generation(
                        unit.generation,
                        rgb_frame=None,
                        av_frame=decoded,
                        stream_rotation=unit.rotation_deg,
                    )
                if seq is None:
                    # Session was cleared/disconnected while this frame was mid-decode; discard cleanly
                    continue
                with self._cond:
                    self._awaiting_config_or_kf = False
                    self._decode_ms_samples.append(elapsed_ms)
                    self._decoded_total += 1
                self._keyframe_fail_streak = 0
                if self._on_frame_decoded is not None:
                    self._on_frame_decoded(seq)
            elif unit.is_keyframe and unit.generation == self._hub.generation:
                self._keyframe_fail_streak += 1
                # First try cascading decoder engine (Rust HW -> Rust SW -> PyAV compat) before downgrading codec
                if self._keyframe_fail_streak >= 3 and hasattr(self._decoder, "fallback_to_next_engine"):
                    fb = self._decoder.fallback_to_next_engine(
                        f"{self._decoder.codec_name} 连续 {self._keyframe_fail_streak} 个关键帧解码失败"
                    )
                    if fb is not None:
                        prev_eng, next_eng = fb
                        self._keyframe_fail_streak = 0
                        if self._on_engine_fallback is not None:
                            self._on_engine_fallback(
                                prev_eng,
                                next_eng,
                                f"{self._decoder.codec_name} 解码异常自动降级",
                            )
                        continue
                if self._on_decode_error_streak is not None:
                    self._on_decode_error_streak(self._decoder.codec_name, self._keyframe_fail_streak)


class FrameHub:
    """Single-slot latest-frame hub with multi-consumer transform caching, generation fencing, and wakeup."""

    def __init__(self) -> None:
        self._buf = LatestFrameBuffer()
        self._cache_lock = threading.Lock()
        self._state_cond = threading.Condition(self._cache_lock)
        self._generation: int = 0
        self._cache_seq: int = -1
        self._rgb_cache: dict[tuple, np.ndarray] = {}
        self._vcam_cache: dict[tuple, np.ndarray] = {}
        self._oriented_cache: dict[tuple[int, bool], np.ndarray] = {}
        self._transform_hits = 0
        self._transform_misses = 0
        self._transform_ms_samples: deque[float] = deque(maxlen=120)

    @property
    def generation(self) -> int:
        with self._cache_lock:
            return self._generation

    @property
    def cache_stats(self) -> tuple[int, int]:
        with self._cache_lock:
            return self._transform_hits, self._transform_misses

    def perf_snapshot(self) -> dict[str, float | int]:
        with self._cache_lock:
            samples = list(self._transform_ms_samples)
            hits = self._transform_hits
            misses = self._transform_misses
        total = hits + misses
        hit_pct = round(100.0 * hits / total, 1) if total > 0 else 0.0
        return {
            "transform_p50_ms": round(percentile(samples, 50), 3),
            "transform_p95_ms": round(percentile(samples, 95), 3),
            "cache_hit_pct": hit_pct,
        }

    def publish(
        self,
        rgb_frame: np.ndarray | None,
        av_frame: Any | None,
        stream_rotation: int = 0,
    ) -> int:
        with self._state_cond:
            seq = self._buf.put(rgb_frame, stream_rotation=stream_rotation, av_frame=av_frame)
            self._cache_seq = seq
            self._rgb_cache.clear()
            self._vcam_cache.clear()
            self._oriented_cache.clear()
            self._state_cond.notify_all()
            return seq

    def publish_if_generation(
        self,
        expected_generation: int,
        rgb_frame: np.ndarray | None,
        av_frame: Any | None,
        stream_rotation: int = 0,
    ) -> int | None:
        """Atomically publish only if generation still matches; drops stale post-disconnect frames."""
        with self._state_cond:
            if self._generation != expected_generation:
                return None
            seq = self._buf.put(rgb_frame, stream_rotation=stream_rotation, av_frame=av_frame)
            self._cache_seq = seq
            self._rgb_cache.clear()
            self._vcam_cache.clear()
            self._oriented_cache.clear()
            self._state_cond.notify_all()
            return seq

    def clear(self) -> int:
        """Clear latest frame and caches while advancing generation to fence out in-flight decodes."""
        with self._state_cond:
            self._generation += 1
            self._buf.clear()
            self._cache_seq = -1
            self._rgb_cache.clear()
            self._vcam_cache.clear()
            self._oriented_cache.clear()
            self._state_cond.notify_all()
            return self._generation

    def wait_for_frame(self, last_seq: int, timeout: float = 0.25) -> tuple[int, bool]:
        """Event-driven wait for a newer frame or clear(). Returns ``(current_seq, has_frame)``."""
        with self._state_cond:
            if self._cache_seq == last_seq:
                self._state_cond.wait(timeout=max(0.001, float(timeout)))
            return self._cache_seq, self._cache_seq >= 0

    def latest_meta(self) -> tuple[int, tuple[int, int] | None, int]:
        """Return `(seq, (raw_w, raw_h) or None, stream_rotation)` without triggering RGB conversion."""
        seq, rgb, avf, rot = self._buf.get_with_av()
        if avf is not None and hasattr(avf, "width"):
            return seq, (int(avf.width), int(avf.height)), rot
        if rgb is not None:
            return seq, (int(rgb.shape[1]), int(rgb.shape[0])), rot
        return seq, None, rot

    def latest_meta_ext(self) -> tuple[int, tuple[int, int] | None, int, bool, bool]:
        """Return `(seq, raw_size, stream_rot, hw_pre_cropped, hw_pre_resized)` without RGB conversion."""
        seq, rgb, avf, rot = self._buf.get_with_av()
        if avf is not None and hasattr(avf, "width"):
            return (
                seq,
                (int(avf.width), int(avf.height)),
                rot,
                bool(getattr(avf, "hw_pre_cropped", False)),
                bool(getattr(avf, "hw_pre_resized", False)),
            )
        if rgb is not None:
            return seq, (int(rgb.shape[1]), int(rgb.shape[0])), rot, False, False
        return seq, None, rot, False, False

    def get_oriented_preview(
        self,
        local_rotation_deg: int,
        mirror_h: bool,
        *,
        max_edge: int = 1920,
    ) -> tuple[int, np.ndarray | None]:
        """Return cached oriented RGB24 frame for CropCanvas edit view (zero 4K RGB24 on RustDecodedFrame)."""
        seq, rgb, avf, stream_rot = self._buf.get_with_av()
        if rgb is None and avf is None:
            return seq, None
        total_rot = (local_rotation_deg + stream_rot) % 360
        key = (total_rot, bool(mirror_h))
        with self._cache_lock:
            if self._cache_seq == seq and key in self._oriented_cache:
                self._transform_hits += 1
                return seq, self._oriented_cache[key]

        oriented: np.ndarray | None = None
        if avf is not None and hasattr(avf, "transform_rgb24"):
            raw_w, raw_h = int(avf.width), int(avf.height)
            eff_w, eff_h = (raw_h, raw_w) if ((total_rot // 90) % 2 == 1) else (raw_w, raw_h)
            long_edge = max(eff_w, eff_h)
            if max_edge > 0 and long_edge > max_edge:
                scale = float(max_edge) / float(long_edge)
                pv_w = max(16, int(round(eff_w * scale))) & ~1
                pv_h = max(16, int(round(eff_h * scale))) & ~1
            else:
                pv_w = max(16, eff_w) & ~1
                pv_h = max(16, eff_h) & ~1
            try:
                oriented = avf.transform_rgb24(
                    0.0,
                    0.0,
                    1.0,
                    1.0,
                    int(total_rot),
                    bool(mirror_h),
                    True,
                    pv_w,
                    pv_h,
                )
            except Exception:
                oriented = None

        if oriented is None:
            _, src_rgb, _ = self._buf.get()
            if src_rgb is None:
                return seq, None
            oriented = orient_frame(src_rgb, rotation_deg=total_rot, mirror_h=mirror_h)

        with self._cache_lock:
            if self._cache_seq == seq:
                self._oriented_cache[key] = oriented
            self._transform_misses += 1
        return seq, oriented

    def get_output_rgb(self, base_cfg: TransformConfig) -> tuple[int, np.ndarray | None]:
        """Return cached transformed RGB24 output frame shared by Preview, CleanFeed, and OBS HTTP."""
        seq, rgb, avf, stream_rot = self._buf.get_with_av()
        if rgb is None and avf is None:
            return seq, None
        eff_cfg = TransformConfig(
            crop=base_cfg.crop,
            rotation_deg=(base_cfg.rotation_deg + stream_rot) % 360,
            mirror_h=base_cfg.mirror_h,
            fit_mode=base_cfg.fit_mode,
            out_width=base_cfg.out_width,
            out_height=base_cfg.out_height,
        )
        key = eff_cfg.cache_key()
        with self._cache_lock:
            if self._cache_seq == seq and key in self._rgb_cache:
                self._transform_hits += 1
                return seq, self._rgb_cache[key]

        t0 = time.perf_counter()
        out = fast_transform_avframe_to_vcam(avf, eff_cfg, "rgb")
        if out is None:
            _, src_rgb, _ = self._buf.get()
            if src_rgb is None:
                return seq, None
            out = apply_transform(src_rgb, eff_cfg)
        xform_ms = (time.perf_counter() - t0) * 1000.0

        with self._cache_lock:
            if self._cache_seq == seq:
                self._rgb_cache[key] = out
            self._transform_misses += 1
            self._transform_ms_samples.append(xform_ms)
        return seq, out

    def get_output_for_vcam(
        self,
        base_cfg: TransformConfig,
        pixel_format: str = "rgb",
    ) -> tuple[int, np.ndarray | None]:
        """Return cached frame in exact virtual-camera native pixel format (`nv12`/`uyvy`/`rgb`)."""
        fmt = pixel_format.strip().lower()
        if fmt == "rgb":
            return self.get_output_rgb(base_cfg)

        seq, rgb, avf, stream_rot = self._buf.get_with_av()
        if rgb is None and avf is None:
            return seq, None
        eff_cfg = TransformConfig(
            crop=base_cfg.crop,
            rotation_deg=(base_cfg.rotation_deg + stream_rot) % 360,
            mirror_h=base_cfg.mirror_h,
            fit_mode=base_cfg.fit_mode,
            out_width=base_cfg.out_width,
            out_height=base_cfg.out_height,
        )
        vkey = (eff_cfg.cache_key(), fmt)
        with self._cache_lock:
            if self._cache_seq == seq and vkey in self._vcam_cache:
                self._transform_hits += 1
                return seq, self._vcam_cache[vkey]

        t0 = time.perf_counter()
        # 1. Try direct zero-RGB YUV -> NV12/UYVY fast path first
        out = fast_transform_avframe_to_vcam(avf, eff_cfg, fmt)
        if out is None:
            # 2. Reuse cached transformed RGB24 and convert via libswscale
            _, rgb_out = self.get_output_rgb(base_cfg)
            if rgb_out is None:
                return seq, None
            out = convert_rgb_to_vcam_format(rgb_out, fmt)
        xform_ms = (time.perf_counter() - t0) * 1000.0

        with self._cache_lock:
            if self._cache_seq == seq:
                self._vcam_cache[vkey] = out
            self._transform_misses += 1
            self._transform_ms_samples.append(xform_ms)
        return seq, out
