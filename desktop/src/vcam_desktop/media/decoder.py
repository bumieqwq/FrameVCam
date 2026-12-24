"""Hardware-accelerated Annex-B video decoders (H.264 / HEVC / AV1 via PyAV + FFmpeg fallback)."""

from __future__ import annotations

from abc import ABC, abstractmethod
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

SUPPORTED_CODECS = ("h264", "hevc", "av1")


def is_clearly_mismatched_codec(codec_name: str, data: bytes) -> bool:
    """Detect unambiguous stale cross-codec Annex-B NAL packets during live H.264 <-> HEVC switch."""
    n = len(data)
    i = 0
    while i + 4 < n:
        if data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 1:
            hdr_off = i + 3
        elif i + 5 <= n and data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 0 and data[i + 3] == 1:
            hdr_off = i + 4
        else:
            i += 1
            continue
        if hdr_off + 1 >= n:
            return False
        b0 = data[hdr_off]
        b1 = data[hdr_off + 1]
        if b0 & 0x80:
            return False
        if codec_name == "hevc":
            return (b0 & 0x01) == 1 and (b0 & 0x1F) in (1, 5, 7)
        if codec_name == "h264":
            return b1 == 0x01 and b0 in (0x00, 0x02, 0x26, 0x2A, 0x40, 0x42, 0x44)
        return False
    return False


def _normalize_codec_name(name: str | None) -> str:
    low = (name or "h264").strip().lower()
    if low in ("h265", "hevc", "video/hevc"):
        return "hevc"
    if low in ("av1", "av01", "video/av01"):
        return "av1"
    return "h264"


def _platform_hw_candidates() -> tuple[str, ...]:
    if sys.platform == "win32":
        return ("d3d11va", "dxva2", "cuda", "qsv", "amf")
    if sys.platform == "darwin":
        return ("videotoolbox",)
    return ("vaapi", "cuda")


def _resolve_hwaccel_pref(prefer_hw: bool) -> str:
    env = os.environ.get("VCAM_HWACCEL", "").strip().lower()
    if env in ("0", "off", "false", "no", "sw", "software"):
        return "off"
    if env and env != "auto":
        return env
    return "auto" if prefer_hw else "off"


class BaseH264Decoder(ABC):
    """Base interface for video access-unit decoders (H.264 / HEVC / AV1)."""

    codec_name: str = "h264"
    active_backend: str = "software"
    is_hwaccel: bool = False
    is_hw_scale_active: bool = False
    supports_hw_crop_resize: bool = False

    @abstractmethod
    def configure(self, sps_pps: bytes, width: int = 0, height: int = 0) -> None:
        """Provide Annex-B parameter sets (SPS/PPS or VPS/SPS/PPS)."""

    @abstractmethod
    def decode(self, nalu_bytes: bytes) -> np.ndarray | None:
        """Decode one access unit into an RGB24 (H, W, 3) uint8 ndarray."""

    def decode_video_frame(self, nalu_bytes: bytes) -> Any | None:
        """Optional zero-copy native VideoFrame / RustDecodedFrame output (falls back to ndarray)."""
        return self.decode(nalu_bytes)

    def set_hw_crop_resize(
        self,
        crop_top: int,
        crop_bottom: int,
        crop_left: int,
        crop_right: int,
        out_w: int,
        out_h: int,
    ) -> bool:
        """Optional GPU silicon crop+resize fast path (supported on NVIDIA NVDEC/CUVID)."""
        return False

    def clear_hw_crop_resize(self) -> bool:
        """Disable GPU silicon crop+resize and return to full-frame decoding."""
        return False

    def set_codec(self, codec_name: str) -> None:
        """Switch codec (e.g. h264 <-> hevc <-> av1) and reset decoder state."""
        self.codec_name = _normalize_codec_name(codec_name)
        self.reset()

    @abstractmethod
    def reset(self) -> None:
        """Reset internal decoder state on stream reconnect or spec change."""

    @abstractmethod
    def close(self) -> None:
        """Release underlying decoder resources."""


class PyAvH264Decoder(BaseH264Decoder):
    """Low-latency Annex-B decoder powered by PyAV (in-process FFmpeg with auto GPU HWAccel)."""

    def __init__(self, prefer_hw: bool = True, codec_name: str = "h264") -> None:
        import av  # Lazy import so ffmpeg fallback still works if PyAV is absent

        self._av = av
        self._prefer_hw = prefer_hw
        self.codec_name = _normalize_codec_name(codec_name)
        self._codec = None
        self._sps_pps: bytes = b""
        self._sent_config = False
        self._lock = threading.Lock()
        self._hw_disabled_for_session = False
        self._hw_decode_successes = 0
        self._consecutive_hw_errors = 0
        self.active_backend = f"sw({self.codec_name})"
        self.is_hwaccel = False
        self._init_codec()

    def _create_hw_codec(self, av, target_hw: str):
        # 1. Modern PyAV (>=14) unified HWAccel API (Windows d3d11va/dxva2/cuda/qsv/amf & macOS videotoolbox)
        hw_mod = getattr(getattr(av, "codec", None), "hwaccel", None)
        if hw_mod is not None and hasattr(hw_mod, "HWAccel"):
            available = set()
            if hasattr(hw_mod, "hwdevices_available"):
                try:
                    available = {str(x).lower() for x in hw_mod.hwdevices_available()}
                except Exception:
                    available = set()
            candidates = (target_hw,) if target_hw != "auto" else _platform_hw_candidates()
            for dev in candidates:
                if available and dev not in available:
                    continue
                try:
                    hw = hw_mod.HWAccel(device_type=dev, allow_software_fallback=True)
                    ctx = av.CodecContext.create(self.codec_name, "r", hwaccel=hw)
                    if getattr(ctx, "is_hwaccel", False):
                        logger.info("Using %s hardware decoder for %s", dev, self.codec_name)
                        return ctx, f"hw:{dev}({self.codec_name})", True
                except Exception as exc:
                    logger.debug("HWAccel %s unavailable for %s: %s", dev, self.codec_name, exc)

        # 2. Legacy macOS PyAV 12-13 explicit VideoToolbox decoder name fallback
        if sys.platform == "darwin" and target_hw in ("auto", "videotoolbox"):
            vt_name = f"{self.codec_name}_videotoolbox"
            if vt_name in av.codecs_available:
                try:
                    ctx = av.CodecContext.create(vt_name, "r")
                    logger.info("Using legacy macOS VideoToolbox decoder: %s", vt_name)
                    return ctx, f"hw:videotoolbox({self.codec_name})", True
                except Exception as exc:
                    logger.debug("Legacy %s unavailable: %s", vt_name, exc)

        return None, "", False

    def _create_sw_codec(self, av):
        ctx = av.CodecContext.create(self.codec_name, "r")
        # SLICE threading avoids frame-queue latency while leveraging multiple cores when slices exist
        ctx.thread_type = "SLICE"
        ctx.thread_count = min(4, max(2, os.cpu_count() or 2))
        return ctx, f"sw({self.codec_name})", False

    def _init_codec(self, force_software: bool = False) -> None:
        av = self._av
        codec = None
        backend_label = f"sw({self.codec_name})"
        is_hw = False

        hw_pref = "off" if (force_software or self._hw_disabled_for_session) else _resolve_hwaccel_pref(self._prefer_hw)
        if hw_pref != "off":
            codec, backend_label, is_hw = self._create_hw_codec(av, hw_pref)

        if codec is None:
            codec, backend_label, is_hw = self._create_sw_codec(av)

        self._codec = codec
        self.active_backend = backend_label
        self.is_hwaccel = is_hw
        self._sent_config = False
        self._hw_decode_successes = 0
        self._consecutive_hw_errors = 0

    def set_codec(self, codec_name: str) -> None:
        normalized = _normalize_codec_name(codec_name)
        with self._lock:
            if normalized != self.codec_name:
                self.codec_name = normalized
                self._hw_disabled_for_session = False
                self._sps_pps = b""
                self._init_codec()

    def configure(self, sps_pps: bytes, width: int = 0, height: int = 0) -> None:
        with self._lock:
            if sps_pps and not is_clearly_mismatched_codec(self.codec_name, sps_pps):
                self._sps_pps = bytes(sps_pps)
                self._sent_config = False
                self._consecutive_hw_errors = 0

    def _decode_packet_locked(self, data: bytes):
        packets = self._codec.parse(data)
        if not packets:
            pkt = self._av.Packet(data)
            packets = [pkt]

        latest_frame = None
        for pkt in packets:
            if pkt.size == 0:
                continue
            frames = self._codec.decode(pkt)
            for frame in frames:
                latest_frame = frame
        return latest_frame

    def decode_video_frame(self, nalu_bytes: bytes) -> Any | None:
        """Decode one access unit and return native `av.VideoFrame` (YUV420p/NV12) with zero RGB copy."""
        if not nalu_bytes:
            return None
        if is_clearly_mismatched_codec(self.codec_name, nalu_bytes):
            return None

        with self._lock:
            if self._codec is None:
                self._init_codec()

            data = nalu_bytes
            if self._sps_pps and not self._sent_config:
                data = self._sps_pps + nalu_bytes
                self._sent_config = True

            try:
                frame = self._decode_packet_locked(data)
                if frame is not None and self.is_hwaccel:
                    self._hw_decode_successes += 1
                    self._consecutive_hw_errors = 0
                return frame
            except Exception as exc:
                logger.debug("Video decode warning (%s, %s): %s", self.active_backend, self.codec_name, exc)
                self._sent_config = False
                if self.is_hwaccel:
                    # Only count errors once valid parameter sets exist (or repeated post-init failures)
                    # and require >= 3 consecutive decode errors before permanently downgrading HW -> SW.
                    self._consecutive_hw_errors += 1
                    if self._consecutive_hw_errors >= 3:
                        logger.warning(
                            "Hardware decoder %s failed %d times consecutively (%s); falling back to software decoder",
                            self.active_backend,
                            self._consecutive_hw_errors,
                            exc,
                        )
                        self._hw_disabled_for_session = True
                        self._init_codec(force_software=True)
                        retry_data = self._sps_pps + nalu_bytes if self._sps_pps else nalu_bytes
                        self._sent_config = bool(self._sps_pps)
                        try:
                            return self._decode_packet_locked(retry_data)
                        except Exception:
                            self._sent_config = False
                            return None
                return None

    def decode(self, nalu_bytes: bytes) -> np.ndarray | None:
        frame = self.decode_video_frame(nalu_bytes)
        if frame is None:
            return None
        try:
            return frame.to_ndarray(format="rgb24")
        except Exception as exc:
            logger.debug("VideoFrame to_ndarray(rgb24) failed: %s", exc)
            return None

    def reset(self) -> None:
        with self._lock:
            self._sps_pps = b""
            self._sent_config = False
            self._init_codec()

    def close(self) -> None:
        with self._lock:
            self._codec = None


class FfmpegSubprocessDecoder(BaseH264Decoder):
    """Fallback decoder via external `ffmpeg` binary (zero C-extension risk if PyAV is absent)."""

    def __init__(
        self,
        width: int = 1280,
        height: int = 720,
        ffmpeg_bin: str | None = None,
        codec_name: str = "h264",
    ) -> None:
        self._bin = ffmpeg_bin or shutil.which("ffmpeg")
        if not self._bin:
            raise RuntimeError("未在 PATH 中找到 ffmpeg 可执行文件，无法启用 FFmpeg 兜底解码器")
        self.codec_name = _normalize_codec_name(codec_name)
        self.active_backend = f"ffmpeg-cli({self.codec_name})"
        self.is_hwaccel = False
        self._width = width
        self._height = height
        self._sps_pps = b""
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._frames: queue.Queue[np.ndarray] = queue.Queue(maxsize=2)
        self._lock = threading.Lock()

    def _start_proc(self) -> None:
        self._stop_proc()
        in_fmt = "hevc" if self.codec_name == "hevc" else "h264"
        cmd = [
            self._bin or "ffmpeg",
            "-loglevel",
            "error",
            "-fflags",
            "nobuffer",
            "-flags",
            "low_delay",
            "-f",
            in_fmt,
            "-i",
            "pipe:0",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{self._width}x{self._height}",
            "pipe:1",
        ]
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            creationflags=creationflags,
        )
        self._reader_thread = threading.Thread(
            target=self._read_loop,
            args=(self._proc, self._width, self._height),
            name="vcam-ffmpeg-reader",
            daemon=True,
        )
        self._reader_thread.start()

    def _read_loop(self, proc: subprocess.Popen[bytes], w: int, h: int) -> None:
        frame_bytes = w * h * 3
        stdout = proc.stdout
        if stdout is None:
            return
        while True:
            buf = bytearray()
            while len(buf) < frame_bytes:
                chunk = stdout.read(frame_bytes - len(buf))
                if not chunk:
                    return
                buf.extend(chunk)
            arr = np.frombuffer(bytes(buf), dtype=np.uint8).reshape((h, w, 3))
            if self._frames.full():
                try:
                    self._frames.get_nowait()
                except queue.Empty:
                    pass
            try:
                self._frames.put_nowait(arr)
            except queue.Full:
                pass

    def _stop_proc(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
            except OSError:
                pass
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def configure(self, sps_pps: bytes, width: int = 0, height: int = 0) -> None:
        with self._lock:
            if width > 0 and height > 0:
                self._width = width
                self._height = height
            self._sps_pps = bytes(sps_pps)
            self._start_proc()
            if self._proc and self._proc.stdin and self._sps_pps:
                try:
                    self._proc.stdin.write(self._sps_pps)
                    self._proc.stdin.flush()
                except OSError:
                    pass

    def decode(self, nalu_bytes: bytes) -> np.ndarray | None:
        with self._lock:
            if self._proc is None:
                self._start_proc()
            if self._proc and self._proc.stdin:
                try:
                    self._proc.stdin.write(nalu_bytes)
                    self._proc.stdin.flush()
                except OSError:
                    return None
        latest = None
        while True:
            try:
                latest = self._frames.get_nowait()
            except queue.Empty:
                break
        return latest

    def reset(self) -> None:
        with self._lock:
            self._stop_proc()
            self._sps_pps = b""

    def close(self) -> None:
        with self._lock:
            self._stop_proc()


def _pyav_ffmpeg_lib_dirs() -> list[str]:
    dirs: list[str] = []
    try:
        import av
        from pathlib import Path

        av_dir = Path(av.__file__).resolve().parent
        for cand in (av_dir.parent / "av.libs", av_dir / ".dylibs", av_dir):
            if cand.is_dir():
                dirs.append(str(cand))
    except Exception:
        pass
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        from pathlib import Path

        mp = Path(meipass)
        for cand in (mp / "av.libs", mp / "av" / ".dylibs", mp):
            if cand.is_dir():
                dirs.append(str(cand))
    return dirs


class NativeRustDecoder(BaseH264Decoder):
    """Plan C native Rust decoder (`vcam_core.RustNativeDecoder`) dynamically loading bundled FFmpeg."""

    def __init__(self, prefer_hw: bool = True, codec_name: str = "h264") -> None:
        import vcam_core

        self.codec_name = _normalize_codec_name(codec_name)
        self._native = vcam_core.RustNativeDecoder(
            codec=self.codec_name,
            prefer_hw=prefer_hw,
            lib_dirs=_pyav_ffmpeg_lib_dirs(),
        )
        self._sync_native_state()

    def _sync_native_state(self) -> None:
        self.active_backend = str(self._native.active_backend)
        self.is_hwaccel = bool(self._native.is_hwaccel)
        self.is_hw_scale_active = bool(getattr(self._native, "is_hw_scale_active", False))
        self.supports_hw_crop_resize = bool(getattr(self._native, "supports_hw_crop_resize", False))

    def configure(self, sps_pps: bytes, width: int = 0, height: int = 0) -> None:
        if sps_pps:
            self._native.configure(bytes(sps_pps))

    def set_codec(self, codec_name: str) -> None:
        norm = _normalize_codec_name(codec_name)
        if norm != self.codec_name:
            self._native.set_codec(norm)
            self.codec_name = norm
            self._sync_native_state()

    def set_hw_crop_resize(
        self,
        crop_top: int,
        crop_bottom: int,
        crop_left: int,
        crop_right: int,
        out_w: int,
        out_h: int,
    ) -> bool:
        if not hasattr(self._native, "set_hw_crop_resize"):
            return False
        try:
            active = bool(
                self._native.set_hw_crop_resize(
                    int(crop_top),
                    int(crop_bottom),
                    int(crop_left),
                    int(crop_right),
                    int(out_w),
                    int(out_h),
                )
            )
            self._sync_native_state()
            return active
        except Exception as exc:
            logger.debug("NativeRustDecoder set_hw_crop_resize fallback: %s", exc)
            self._sync_native_state()
            return False

    def clear_hw_crop_resize(self) -> bool:
        if not hasattr(self._native, "clear_hw_crop_resize"):
            return False
        try:
            active = bool(self._native.clear_hw_crop_resize())
            self._sync_native_state()
            return active
        except Exception as exc:
            logger.debug("NativeRustDecoder clear_hw_crop_resize warning: %s", exc)
            self._sync_native_state()
            return False

    def decode_video_frame(self, nalu_bytes: bytes) -> Any | None:
        """Zero-4K-RGB native YUV/NV12 decode returning a `RustDecodedFrame` handle."""
        if not nalu_bytes:
            return None
        try:
            if hasattr(self._native, "decode_frame"):
                frame = self._native.decode_frame(nalu_bytes)
            else:
                frame = self._native.decode_rgb24(nalu_bytes)
            self._sync_native_state()
            return frame
        except Exception as exc:
            logger.debug("NativeRustDecoder decode_frame warning: %s", exc)
            self._sync_native_state()
            return None

    def decode(self, nalu_bytes: bytes) -> np.ndarray | None:
        if not nalu_bytes:
            return None
        try:
            out = self._native.decode_rgb24(nalu_bytes)
            self._sync_native_state()
            return out
        except Exception as exc:
            logger.debug("NativeRustDecoder warning: %s", exc)
            self._sync_native_state()
            return None

    def reset(self) -> None:
        self._native.reset()
        self._sync_native_state()

    def close(self) -> None:
        pass


DECODER_ENGINES = ("rust_native", "rust_sw", "compat_pyav")

_ENGINE_FALLBACK_ORDER: dict[str, tuple[str, ...]] = {
    "rust_native": ("rust_native", "rust_sw", "compat_pyav"),
    "rust_sw": ("rust_sw", "compat_pyav"),
    "compat_pyav": ("compat_pyav",),
}


def normalize_decoder_engine(engine: str | None) -> str:
    low = (engine or "rust_native").strip().lower()
    if low in ("auto", "rust", "rust_native", "native", "rust_hw"):
        return "rust_native"
    if low in ("rust_sw", "native_sw"):
        return "rust_sw"
    if low in ("compat_pyav", "pyav", "compat", "legacy"):
        return "compat_pyav"
    return "rust_native"


def _instantiate_engine(engine: str, codec_name: str, width: int = 1280, height: int = 720) -> BaseH264Decoder:
    from vcam_desktop.rust_bridge import rust_enabled

    norm = normalize_decoder_engine(engine)
    if norm == "rust_native":
        if not rust_enabled():
            raise RuntimeError("Rust vcam_core is disabled or unavailable")
        return NativeRustDecoder(prefer_hw=True, codec_name=codec_name)
    if norm == "rust_sw":
        if not rust_enabled():
            raise RuntimeError("Rust vcam_core is disabled or unavailable")
        return NativeRustDecoder(prefer_hw=False, codec_name=codec_name)
    try:
        return PyAvH264Decoder(prefer_hw=True, codec_name=codec_name)
    except ImportError:
        logger.warning("PyAV unavailable, falling back to ffmpeg subprocess decoder")
        return FfmpegSubprocessDecoder(width=width, height=height, codec_name=codec_name)


class ManagedDecoder(BaseH264Decoder):
    """Scheme-A primary Rust decoder with manual hot-switching and automatic cascading fallback.

    Fallback cascade:
      rust_native (Rust HW -> Rust SW) -> rust_sw (Rust multi-threaded SW) -> compat_pyav (PyAV HW/SW)
    """

    def __init__(
        self,
        engine: str = "rust_native",
        codec_name: str = "h264",
        width: int = 1280,
        height: int = 720,
    ) -> None:
        self._lock = threading.Lock()
        self._width = width
        self._height = height
        self.codec_name = _normalize_codec_name(codec_name)
        self.requested_engine = normalize_decoder_engine(engine)
        self.active_engine = self.requested_engine
        self.last_fallback_reason: str | None = None
        self._sps_pps: bytes = b""
        self._inner: BaseH264Decoder | None = None
        self.active_backend = "initializing"
        self.is_hwaccel = False
        self._open_with_cascade(self.requested_engine)

    def _sync_meta_locked(self) -> None:
        if self._inner is not None:
            self.active_backend = str(self._inner.active_backend)
            self.is_hwaccel = bool(self._inner.is_hwaccel)
            self.codec_name = str(self._inner.codec_name)
            self.is_hw_scale_active = bool(getattr(self._inner, "is_hw_scale_active", False))
            self.supports_hw_crop_resize = bool(getattr(self._inner, "supports_hw_crop_resize", False))

    def set_hw_crop_resize(
        self,
        crop_top: int,
        crop_bottom: int,
        crop_left: int,
        crop_right: int,
        out_w: int,
        out_h: int,
    ) -> bool:
        with self._lock:
            if self._inner is None:
                return False
            active = self._inner.set_hw_crop_resize(
                crop_top, crop_bottom, crop_left, crop_right, out_w, out_h
            )
            self._sync_meta_locked()
            return active

    def clear_hw_crop_resize(self) -> bool:
        with self._lock:
            if self._inner is None:
                return False
            active = self._inner.clear_hw_crop_resize()
            self._sync_meta_locked()
            return active

    def _open_with_cascade(self, target_engine: str) -> tuple[str, str | None]:
        chain = _ENGINE_FALLBACK_ORDER.get(normalize_decoder_engine(target_engine), ("compat_pyav",))
        errors: list[str] = []
        for idx, cand in enumerate(chain):
            try:
                dec = _instantiate_engine(cand, self.codec_name, self._width, self._height)
                if self._sps_pps:
                    dec.configure(self._sps_pps, self._width, self._height)
                old = self._inner
                self._inner = dec
                self.active_engine = cand
                self._sync_meta_locked()
                if old is not None:
                    try:
                        old.close()
                    except Exception:
                        pass
                reason = "; ".join(errors) if idx > 0 else None
                self.last_fallback_reason = reason
                if reason:
                    logger.warning(
                        "[FIELD] Decoder engine auto-fallback: %s -> %s (%s)",
                        target_engine,
                        cand,
                        reason,
                    )
                else:
                    logger.info(
                        "[FIELD] Decoder engine active: engine=%s backend=%s hw=%s",
                        self.active_engine,
                        self.active_backend,
                        self.is_hwaccel,
                    )
                return self.active_engine, reason
            except Exception as exc:
                errors.append(f"{cand}: {exc}")
                logger.warning("Decoder engine %s init failed: %s", cand, exc)
        raise RuntimeError("All decoder engines failed: " + "; ".join(errors))

    def set_engine(self, engine: str) -> tuple[str, str | None]:
        """Manually switch decoder engine with automatic cascade if target cannot initialize."""
        norm = normalize_decoder_engine(engine)
        with self._lock:
            self.requested_engine = norm
            return self._open_with_cascade(norm)

    def fallback_to_next_engine(self, reason: str) -> tuple[str, str] | None:
        """Cascade to the next lower compatibility tier after runtime decode failures.

        Returns `(previous_engine, new_engine)` if downgraded, or `None` if already at lowest tier.
        """
        with self._lock:
            chain = _ENGINE_FALLBACK_ORDER.get(self.active_engine, ("compat_pyav",))
            if len(chain) <= 1:
                return None
            prev = self.active_engine
            for nxt in chain[1:]:
                # If rust_native already silently downgraded to native-sw internally, skip straight to compat_pyav
                if prev == "rust_native" and nxt == "rust_sw" and not self.is_hwaccel:
                    continue
                actual, _ = self._open_with_cascade(nxt)
                self.last_fallback_reason = reason
                logger.warning(
                    "[FIELD] Runtime decoder fallback: %s -> %s (%s)",
                    prev,
                    actual,
                    reason,
                )
                return prev, actual
            return None

    def configure(self, sps_pps: bytes, width: int = 0, height: int = 0) -> None:
        with self._lock:
            if sps_pps and not is_clearly_mismatched_codec(self.codec_name, sps_pps):
                self._sps_pps = bytes(sps_pps)
            if width > 0 and height > 0:
                self._width, self._height = width, height
            if self._inner is not None:
                self._inner.configure(sps_pps, width, height)
                self._sync_meta_locked()

    def set_codec(self, codec_name: str) -> None:
        norm = _normalize_codec_name(codec_name)
        with self._lock:
            self.codec_name = norm
            self._sps_pps = b""
            if self._inner is not None:
                try:
                    self._inner.set_codec(norm)
                    self._sync_meta_locked()
                    return
                except Exception as exc:
                    logger.warning("Engine %s failed switching to codec %s: %s", self.active_engine, norm, exc)
            # Re-open via fallback cascade if active engine could not open requested codec
            self._open_with_cascade(self.active_engine)

    def decode_video_frame(self, nalu_bytes: bytes) -> Any | None:
        with self._lock:
            if self._inner is None:
                return None
            out = self._inner.decode_video_frame(nalu_bytes)
            self._sync_meta_locked()
            return out

    def decode(self, nalu_bytes: bytes) -> np.ndarray | None:
        with self._lock:
            if self._inner is None:
                return None
            out = self._inner.decode(nalu_bytes)
            self._sync_meta_locked()
            return out

    def reset(self) -> None:
        with self._lock:
            self._sps_pps = b""
            if self._inner is not None:
                self._inner.reset()
                self._sync_meta_locked()

    def close(self) -> None:
        with self._lock:
            if self._inner is not None:
                self._inner.close()
                self._inner = None


def create_decoder(
    backend: str | None = None,
    width: int = 1280,
    height: int = 720,
    prefer_hw: bool = True,
    codec_name: str = "h264",
) -> BaseH264Decoder:
    """Create configured video decoder.

    - Explicit single-backend choices (`rust_native`, `rust_sw`, `pyav`, `ffmpeg`) return the requested backend
      (when `backend="managed"` or env/default `auto`, returns `ManagedDecoder` defaulting to high-performance Rust
      with automatic cascading fallback to `rust_sw` and `compat_pyav`).
    """
    raw = (backend if backend is not None else os.environ.get("VCAM_DECODER", "auto")).strip().lower()
    if raw == "ffmpeg":
        return FfmpegSubprocessDecoder(width=width, height=height, codec_name=codec_name)
    if raw == "pyav":
        return PyAvH264Decoder(prefer_hw=prefer_hw, codec_name=codec_name)
    if raw in ("rust", "rust_native", "native") and backend is not None:
        return NativeRustDecoder(prefer_hw=prefer_hw, codec_name=codec_name)
    if raw in ("rust_sw", "native_sw") and backend is not None:
        return NativeRustDecoder(prefer_hw=False, codec_name=codec_name)

    engine = normalize_decoder_engine(raw if raw != "managed" else "rust_native")
    if not prefer_hw and engine == "rust_native":
        engine = "rust_sw"
    return ManagedDecoder(engine=engine, codec_name=codec_name, width=width, height=height)
