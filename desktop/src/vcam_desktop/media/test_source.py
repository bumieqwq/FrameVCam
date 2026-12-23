"""Built-in synthetic H.264 TCP streamer for phone-free testing and CI verification."""

from __future__ import annotations

from fractions import Fraction
import logging
import socket
import threading
import time

import numpy as np
from PIL import Image, ImageDraw

from vcam_desktop.protocol import (
    HelloMessage,
    MsgType,
    StatusMessage,
    encode_rotation_flags,
    pack_frame,
)

logger = logging.getLogger(__name__)


def _generate_test_frame(width: int, height: int, frame_idx: int) -> np.ndarray:
    """Create a moving colorful test pattern with crosshair and frame index."""
    img = Image.new("RGB", (width, height), (18, 22, 30))
    draw = ImageDraw.Draw(img)

    # Top color bars
    bars = [
        (239, 68, 68),
        (245, 158, 11),
        (34, 197, 94),
        (59, 130, 246),
        (168, 85, 247),
        (236, 72, 153),
    ]
    bar_w = width // len(bars)
    for i, color in enumerate(bars):
        draw.rectangle([i * bar_w, 0, (i + 1) * bar_w, height // 6], fill=color)

    # Moving marker box so user sees live motion while dragging crop box
    box_size = max(48, min(width, height) // 7)
    t = (frame_idx * 8) % max(1, (width - box_size))
    by = height // 2 - box_size // 2
    draw.rectangle([t, by, t + box_size, by + box_size], fill=(59, 130, 246), outline=(255, 255, 255), width=3)

    # Center crosshair & border
    cx, cy = width // 2, height // 2
    draw.line([(cx - 40, cy), (cx + 40, cy)], fill=(226, 232, 240), width=2)
    draw.line([(cx, cy - 40), (cx, cy + 40)], fill=(226, 232, 240), width=2)
    draw.rectangle([8, 8, width - 9, height - 9], outline=(100, 116, 139), width=2)

    draw.text((24, height - 44), f"VCam Synthetic H.264 Stream | {width}x{height} | Frame #{frame_idx}", fill=(241, 245, 249))
    return np.asarray(img, dtype=np.uint8)


class SyntheticH264Streamer:
    """Encodes animated frames to real H.264 Annex-B via PyAV and streams over VCAM v1 TCP."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 9000,
        width: int = 960,
        height: int = 540,
        fps: int = 24,
    ) -> None:
        self._host = host
        self._port = port
        self._width = width
        self._height = height
        self._fps = fps
        self._running = False
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run,
            name="vcam-synthetic-h264",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _run(self) -> None:
        import av

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(3.0)
            sock.connect((self._host, self._port))
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

            hello = HelloMessage(
                device="VCam-TestSource",
                width=self._width,
                height=self._height,
                fps=self._fps,
                codec="h264",
                rotation=0,
            )
            sock.sendall(pack_frame(MsgType.HELLO, hello.to_bytes()))

            codec = av.CodecContext.create("libx264", "w")
            codec.width = self._width
            codec.height = self._height
            codec.pix_fmt = "yuv420p"
            codec.time_base = Fraction(1, self._fps)
            codec.gop_size = self._fps
            codec.options = {
                "preset": "ultrafast",
                "tune": "zerolatency",
                "profile": "baseline",
                "x264-params": "repeat-headers=1:annexb=1:bframes=0",
            }
            codec.open()

            if codec.extradata:
                sock.sendall(pack_frame(MsgType.VIDEO_CONFIG, bytes(codec.extradata)))

            frame_idx = 0
            interval = 1.0 / max(1, self._fps)
            last_status = time.monotonic()

            while self._running:
                t0 = time.monotonic()
                rgb = _generate_test_frame(self._width, self._height, frame_idx)
                av_frame = av.VideoFrame.from_ndarray(rgb, format="rgb24").reformat(format="yuv420p")
                av_frame.pts = frame_idx

                for pkt in codec.encode(av_frame):
                    data = bytes(pkt)
                    if not data:
                        continue
                    flags = encode_rotation_flags(0, keyframe=bool(pkt.is_keyframe))
                    sock.sendall(pack_frame(MsgType.VIDEO_FRAME, data, flags=flags))

                now = time.monotonic()
                if now - last_status >= 2.0:
                    st = StatusMessage(fps=float(self._fps), bitrate_kbps=1800, facing="back", torch=False)
                    sock.sendall(pack_frame(MsgType.STATUS, st.to_bytes()))
                    last_status = now

                frame_idx += 1
                elapsed = time.monotonic() - t0
                if elapsed < interval:
                    time.sleep(interval - elapsed)
        except Exception as exc:
            logger.warning("Synthetic H.264 streamer stopped: %s", exc)
        finally:
            self._running = False
            try:
                sock.close()
            except OSError:
                pass
