"""H.264 Annex-B decoders: PyAV primary decoder and FFmpeg subprocess fallback."""

from __future__ import annotations

import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
from abc import ABC, abstractmethod

import numpy as np

logger = logging.getLogger(__name__)


class BaseH264Decoder(ABC):
    @abstractmethod
    def configure(self, sps_pps: bytes, width: int = 0, height: int = 0) -> None:
        """Provide Annex-B SPS/PPS parameter sets."""

    @abstractmethod
    def decode(self, nalu_bytes: bytes) -> np.ndarray | None:
        """Decode one Annex-B H.264 access unit into an RGB24 (H, W, 3) uint8 ndarray."""

    @abstractmethod
    def reset(self) -> None:
        """Reset internal decoder state on stream reconnect."""

    @abstractmethod
    def close(self) -> None:
        """Release underlying decoder resources."""


class PyAvH264Decoder(BaseH264Decoder):
    """Low-latency Annex-B H.264 decoder powered by PyAV (no OpenCV required)."""

    def __init__(self, prefer_hw: bool = False) -> None:
        import av  # Lazy import so ffmpeg fallback still works if PyAV is absent

        self._av = av
        self._prefer_hw = prefer_hw
        self._codec = None
        self._sps_pps: bytes = b""
        self._sent_config = False
        self._lock = threading.Lock()
        self._init_codec()

    def _init_codec(self) -> None:
        av = self._av
        codec = None
        if self._prefer_hw and sys.platform == "darwin":
            try:
                codec = av.CodecContext.create("h264_videotoolbox", "r")
                logger.info("Using macOS VideoToolbox H.264 hardware decoder")
            except Exception:
                codec = None

        if codec is None:
            codec = av.CodecContext.create("h264", "r")
            codec.thread_type = "SLICE"
            codec.thread_count = 2

        self._codec = codec
        self._sent_config = False

    def configure(self, sps_pps: bytes, width: int = 0, height: int = 0) -> None:
        with self._lock:
            if sps_pps:
                self._sps_pps = bytes(sps_pps)
                self._sent_config = False

    def decode(self, nalu_bytes: bytes) -> np.ndarray | None:
        if not nalu_bytes:
            return None

        with self._lock:
            if self._codec is None:
                self._init_codec()

            data = nalu_bytes
            if self._sps_pps and not self._sent_config:
                data = self._sps_pps + nalu_bytes
                self._sent_config = True

            latest_rgb: np.ndarray | None = None
            try:
                packets = self._codec.parse(data)
                if not packets:
                    # Fallback direct packet wrap if parser buffers single access unit
                    pkt = self._av.Packet(data)
                    packets = [pkt]

                for pkt in packets:
                    if pkt.size == 0:
                        continue
                    frames = self._codec.decode(pkt)
                    for frame in frames:
                        latest_rgb = frame.to_ndarray(format="rgb24")
            except Exception as exc:
                logger.debug("H.264 decode warning (waiting next keyframe): %s", exc)
                self._sent_config = False
                return None

            return latest_rgb

    def reset(self) -> None:
        with self._lock:
            self._sps_pps = b""
            self._sent_config = False
            self._init_codec()

    def close(self) -> None:
        with self._lock:
            self._codec = None


class FfmpegSubprocessDecoder(BaseH264Decoder):
    """Fallback H.264 decoder via external `ffmpeg` binary (zero C-extension risk on old macOS)."""

    def __init__(self, width: int = 1280, height: int = 720, ffmpeg_bin: str | None = None) -> None:
        self._bin = ffmpeg_bin or shutil.which("ffmpeg")
        if not self._bin:
            raise RuntimeError("未在 PATH 中找到 ffmpeg 可执行文件，无法启用 FFmpeg 兜底解码器")
        self._width = width
        self._height = height
        self._sps_pps = b""
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._frames: queue.Queue[np.ndarray] = queue.Queue(maxsize=2)
        self._lock = threading.Lock()

    def _start_proc(self) -> None:
        self._stop_proc()
        cmd = [
            self._bin or "ffmpeg",
            "-loglevel",
            "error",
            "-fflags",
            "nobuffer",
            "-flags",
            "low_delay",
            "-f",
            "h264",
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
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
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


def create_decoder(backend: str | None = None, width: int = 1280, height: int = 720) -> BaseH264Decoder:
    """Create configured H.264 decoder (respects VCAM_DECODER=auto|pyav|ffmpeg)."""
    choice = (backend or os.environ.get("VCAM_DECODER", "auto")).strip().lower()
    if choice == "ffmpeg":
        return FfmpegSubprocessDecoder(width=width, height=height)
    if choice == "pyav":
        return PyAvH264Decoder(prefer_hw=False)

    try:
        return PyAvH264Decoder(prefer_hw=False)
    except ImportError:
        logger.warning("PyAV unavailable, falling back to ffmpeg subprocess decoder")
        return FfmpegSubprocessDecoder(width=width, height=height)
