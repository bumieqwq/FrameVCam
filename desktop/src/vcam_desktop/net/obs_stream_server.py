"""Windowless local HTTP streaming server for OBS Media Source & Browser Source capture.

Endpoints (default 127.0.0.1:19100, zero extra desktop windows required):
  - GET /view         : Full-bleed HTML wrapper for OBS Browser Source (with auto-reconnect)
  - GET /cropped.mjpg : Low-latency event-driven cropped/rotated/standby MJPEG stream (shared cache)
  - GET /cropped.ts   : Ultra-low-latency HW/SW H.264 -> zero-buffer PCR/RAI MPEG-TS (90kHz wall PTS)
  - GET /raw.ts       : Zero-reencode pass-through H.264/HEVC MPEG-TS with PCR/RAI & instant PLI
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import logging
import socket
import struct
import sys
import threading
import time
from typing import Any

import numpy as np
from PIL import Image

from vcam_desktop.rust_bridge import get_rust_core

logger = logging.getLogger(__name__)

_HTML_VIEW = (
    b"<!DOCTYPE html><html><head><meta charset='utf-8'><title>VCam OBS Feed</title>"
    b"<style>html,body{margin:0;padding:0;width:100%;height:100%;background:#000;overflow:hidden;}"
    b"img{width:100vw;height:100vh;object-fit:contain;display:block;}</style></head>"
    b"<body><img id='f' src='/cropped.mjpg' alt='VCam Live Feed'>"
    b"<script>"
    b"(function(){var img=document.getElementById('f'),t=0;"
    b"img.onerror=function(){clearTimeout(t);t=setTimeout(function(){"
    b"img.src='/cropped.mjpg?r='+Date.now();},400);};})();"
    b"</script></body></html>"
)

PCR_INTERVAL_90K = 3_150       # 35ms (ISO/IEC 13818-1 mandates <= 40ms/100ms)
PAT_PMT_INTERVAL_90K = 18_000  # 200ms periodic PAT/PMT refresh
PCR_LEAD_90K = 1_800           # 20ms PCR lead before PTS/DTS


def _crc32_mpeg2(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
    return crc


_PAT_BODY_CACHE: bytes | None = None
_PMT_BODY_CACHE: dict[int, bytes] = {}


def _precomputed_pat_body(pid_pmt: int) -> bytes:
    global _PAT_BODY_CACHE
    if _PAT_BODY_CACHE is None:
        sec = struct.pack("!BHHBBBHH", 0x00, 0xB00D, 0x0001, 0xC1, 0x00, 0x00, 0x0001, 0xE000 | pid_pmt)
        sec += struct.pack("!I", _crc32_mpeg2(sec))
        body = b"\x00" + sec
        _PAT_BODY_CACHE = body + b"\xFF" * (184 - len(body))
    return _PAT_BODY_CACHE


def _precomputed_pmt_body(pid_video: int, stream_type: int) -> bytes:
    cached = _PMT_BODY_CACHE.get(stream_type)
    if cached is None:
        sec = struct.pack(
            "!BHHBBBHHBHH",
            0x02,
            0xB012,
            0x0001,
            0xC1,
            0x00,
            0x00,
            0xE000 | pid_video,
            0xF000,
            stream_type & 0xFF,
            0xE000 | pid_video,
            0xF000,
        )
        sec += struct.pack("!I", _crc32_mpeg2(sec))
        body = b"\x00" + sec
        cached = body + b"\xFF" * (184 - len(body))
        _PMT_BODY_CACHE[stream_type] = cached
    return cached


def _encode_pcr(pcr_base: int, pcr_ext: int = 0) -> bytes:
    base = pcr_base & 0x1FFFFFFFF
    ext = pcr_ext & 0x1FF
    return bytes(
        [
            (base >> 25) & 0xFF,
            (base >> 17) & 0xFF,
            (base >> 9) & 0xFF,
            (base >> 1) & 0xFF,
            ((base & 1) << 7) | 0x7E | ((ext >> 8) & 1),
            ext & 0xFF,
        ]
    )


class RawH264TsMuxer:
    """Zero-dependency 188-byte MPEG-TS muxer for raw H.264 (0x1B) / HEVC (0x24) with PCR & RAI."""

    PID_PAT = 0x0000
    PID_PMT = 0x1000
    PID_VIDEO = 0x0100
    STREAM_TYPE_H264 = 0x1B
    STREAM_TYPE_HEVC = 0x24

    def __init__(self, codec: str = "h264", *, use_rust: bool = True) -> None:
        self._cc_pat = 0
        self._cc_pmt = 0
        self._cc_vid = 0
        self._t0 = time.monotonic()
        self._last_pts90k: int | None = None
        self._last_pcr_pts90k: int | None = None
        self._last_pat_pmt_pts90k: int | None = None
        self._codec = "hevc" if codec.lower() in ("hevc", "h265") else "h264"
        rc = get_rust_core() if use_rust else None
        self._rust = rc.RustTsMuxer(self._codec) if rc is not None else None

    @property
    def stream_type(self) -> int:
        if self._rust is not None:
            return int(self._rust.stream_type)
        return self.STREAM_TYPE_HEVC if self._codec == "hevc" else self.STREAM_TYPE_H264

    def set_codec(self, codec: str) -> None:
        self._codec = "hevc" if codec.lower() in ("hevc", "h265") else "h264"
        if self._rust is not None:
            self._rust.set_codec(self._codec)

    def _build_pat(self) -> bytes:
        hdr = struct.pack("!BHB", 0x47, 0x4000 | self.PID_PAT, 0x10 | (self._cc_pat & 0x0F))
        self._cc_pat = (self._cc_pat + 1) & 0x0F
        return hdr + _precomputed_pat_body(self.PID_PMT)

    def _build_pmt(self) -> bytes:
        hdr = struct.pack("!BHB", 0x47, 0x4000 | self.PID_PMT, 0x10 | (self._cc_pmt & 0x0F))
        self._cc_pmt = (self._cc_pmt + 1) & 0x0F
        return hdr + _precomputed_pmt_body(self.PID_VIDEO, self.stream_type)

    @staticmethod
    def _encode_pts(pts90k: int) -> bytes:
        pts = pts90k & 0x1FFFFFFFF
        return bytes(
            [
                0x21 | (((pts >> 30) & 0x07) << 1),
                (pts >> 22) & 0xFF,
                0x01 | (((pts >> 15) & 0x7F) << 1),
                (pts >> 7) & 0xFF,
                0x01 | ((pts & 0x7F) << 1),
            ]
        )

    def mux_access_unit(
        self,
        annex_b: bytes,
        is_keyframe: bool,
        sps_pps: bytes = b"",
        pts90k: int | None = None,
    ) -> bytes:
        if not annex_b:
            return b""
        if self._rust is not None:
            return self._rust.mux_access_unit(
                annex_b,
                bool(is_keyframe),
                sps_pps,
                int(pts90k) if pts90k is not None else None,
            )

        raw_pts = (
            int(pts90k)
            if pts90k is not None
            else int((time.monotonic() - self._t0) * 90000.0) + PCR_LEAD_90K
        )
        if self._last_pts90k is not None and raw_pts <= self._last_pts90k:
            eff_pts = self._last_pts90k + 1
        else:
            eff_pts = max(0, raw_pts)
        self._last_pts90k = eff_pts

        emit_tables = is_keyframe or (
            self._last_pat_pmt_pts90k is None
            or (eff_pts - self._last_pat_pmt_pts90k) >= PAT_PMT_INTERVAL_90K
        )
        emit_pcr = is_keyframe or (
            self._last_pcr_pts90k is None
            or (eff_pts - self._last_pcr_pts90k) >= PCR_INTERVAL_90K
        )

        aud = b"\x00\x00\x00\x01\x46\x01\x50" if self._codec == "hevc" else b"\x00\x00\x00\x01\x09\xF0"
        prepend_cfg = sps_pps if (is_keyframe and sps_pps and not annex_b.startswith(sps_pps)) else b""
        es = aud + prepend_cfg + annex_b
        pes = b"\x00\x00\x01\xE0\x00\x00\x80\x80\x05" + self._encode_pts(eff_pts) + es

        chunks: list[bytes] = []
        if emit_tables:
            self._last_pat_pmt_pts90k = eff_pts
            chunks.append(self._build_pat())
            chunks.append(self._build_pmt())

        offset = 0
        total = len(pes)
        first = True
        while offset < total:
            rem = total - offset
            is_first = first
            pusi = 0x40 if is_first else 0x00
            first = False

            if is_first and emit_pcr:
                self._last_pcr_pts90k = eff_pts
                pcr_base = max(0, eff_pts - PCR_LEAD_90K)
                pcr_bytes = _encode_pcr(pcr_base, 0)
                take = min(rem, 176)
                adapt_len = 183 - take
                stuff = adapt_len - 7
                flags = 0x50 if is_keyframe else 0x10  # RAI | PCR vs PCR
                hdr = struct.pack("!BHB", 0x47, (pusi << 8) | self.PID_VIDEO, 0x30 | (self._cc_vid & 0x0F))
                self._cc_vid = (self._cc_vid + 1) & 0x0F
                adapt = bytes([adapt_len, flags]) + pcr_bytes + (b"\xFF" * stuff)
                chunks.append(hdr + adapt + pes[offset : offset + take])
                offset += take
            elif rem >= 184:
                hdr = struct.pack("!BHB", 0x47, (pusi << 8) | self.PID_VIDEO, 0x10 | (self._cc_vid & 0x0F))
                self._cc_vid = (self._cc_vid + 1) & 0x0F
                chunks.append(hdr + pes[offset : offset + 184])
                offset += 184
            else:
                pad_total = 184 - rem
                hdr = struct.pack("!BHB", 0x47, (pusi << 8) | self.PID_VIDEO, 0x30 | (self._cc_vid & 0x0F))
                self._cc_vid = (self._cc_vid + 1) & 0x0F
                if pad_total == 1:
                    adapt = b"\x00"
                else:
                    adapt = bytes([pad_total - 1, 0x00]) + b"\xFF" * (pad_total - 2)
                chunks.append(hdr + adapt + pes[offset:])
                offset = total

        return b"".join(chunks)


class _LowLatencyRawQueue:
    """Bounded keyframe-preserving subscriber queue capping /raw.ts latency to <= maxsize frames."""

    def __init__(self, maxsize: int = 4) -> None:
        self._maxsize = max(2, int(maxsize))
        self._cond = threading.Condition()
        self._items: deque[tuple[bytes, bool, bytes, str, float]] = deque()
        self._dropped = 0
        self._awaiting_keyframe = False

    @property
    def dropped(self) -> int:
        with self._cond:
            return self._dropped

    def put(self, item: tuple[bytes, bool, bytes, str, float]) -> None:
        _nalu, is_kf, _sps, _codec, _ts = item
        with self._cond:
            if is_kf:
                if len(self._items) >= self._maxsize:
                    self._dropped += len(self._items)
                    self._items.clear()
                self._awaiting_keyframe = False
                self._items.append(item)
                self._cond.notify()
                return

            if self._awaiting_keyframe:
                self._dropped += 1
                return

            if len(self._items) >= self._maxsize:
                self._dropped += 1
                self._awaiting_keyframe = True
                return

            self._items.append(item)
            self._cond.notify()

    def get(self, timeout: float = 0.25) -> tuple[bytes, bool, bytes, str, float] | None:
        with self._cond:
            if not self._items:
                self._cond.wait(timeout=max(0.005, float(timeout)))
            if not self._items:
                return None
            return self._items.popleft()

    def wake(self) -> None:
        with self._cond:
            self._cond.notify_all()


def _configure_stream_socket(handler: BaseHTTPRequestHandler) -> None:
    """Disable Nagle and cap kernel send buffer so stale frames never pile up in TCP queues."""
    sock = getattr(handler, "connection", None)
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 131072)
    except OSError:
        pass


def _make_nv12_av_frame(av_mod: Any, nv12_flat: np.ndarray, width: int, height: int) -> Any:
    """Construct a PyAV NV12 VideoFrame from either 1D or 2D packed uint8 NV12 buffer (respecting stride)."""
    flat = np.ascontiguousarray(nv12_flat, dtype=np.uint8).reshape(-1)
    vf = av_mod.VideoFrame(width, height, "nv12")
    y_len = width * height
    y_plane = vf.planes[0]
    uv_plane = vf.planes[1]
    y_stride = int(y_plane.line_size)
    uv_stride = int(uv_plane.line_size)
    uv_h = height // 2

    if y_stride == width:
        y_plane.update(memoryview(flat)[:y_len])
    else:
        y_pad = np.zeros((height, y_stride), dtype=np.uint8)
        y_pad[:, :width] = flat[:y_len].reshape((height, width))
        y_plane.update(y_pad)

    if uv_stride == width:
        uv_plane.update(memoryview(flat)[y_len : y_len + uv_h * width])
    else:
        uv_pad = np.zeros((uv_h, uv_stride), dtype=np.uint8)
        uv_pad[:, :width] = flat[y_len : y_len + uv_h * width].reshape((uv_h, width))
        uv_plane.update(uv_pad)
    return vf


def _target_ts_bitrate(width: int, height: int, fps: int) -> int:
    pixels = max(1, int(width) * int(height))
    if pixels >= 3840 * 2160:
        base = 18_000_000
    elif pixels >= 2560 * 1440:
        base = 12_000_000
    elif pixels >= 1920 * 1080:
        base = 8_000_000
    else:
        base = 4_500_000
    mult = 1.45 if fps >= 90 else (1.25 if fps >= 50 else 1.0)
    return int(base * mult)


def _ts_encoder_candidates() -> tuple[tuple[str, str], ...]:
    if sys.platform == "win32":
        return (
            ("h264_nvenc", "nv12"),
            ("h264_amf", "nv12"),
            ("h264_qsv", "nv12"),
            ("libx264", "yuv420p"),
        )
    if sys.platform == "darwin":
        return (
            ("h264_videotoolbox", "nv12"),
            ("libx264", "yuv420p"),
        )
    return (
        ("h264_nvenc", "nv12"),
        ("libx264", "yuv420p"),
    )


def _open_low_latency_h264_encoder(
    av_mod: Any,
    width: int,
    height: int,
    fps: int,
    *,
    force_software: bool = False,
) -> tuple[Any, str, str, bytes]:
    """Open a standalone zero-reorder Annex-B H.264 encoder (HW-preferred) with zero muxer queue."""
    w = max(16, int(width)) & ~1
    h = max(16, int(height)) & ~1
    rate = max(15, min(120, int(fps)))
    gop = max(15, min(60, rate // 2))
    bitrate = _target_ts_bitrate(w, h, rate)
    available = getattr(av_mod, "codecs_available", set())

    candidates = (("libx264", "yuv420p"),) if force_software else _ts_encoder_candidates()
    last_err: Exception | None = None

    for enc_name, pix_fmt in candidates:
        if available and enc_name not in available:
            continue
        try:
            ctx = av_mod.CodecContext.create(enc_name, "w")
            ctx.width = w
            ctx.height = h
            ctx.pix_fmt = pix_fmt
            ctx.bit_rate = bitrate
            ctx.gop_size = gop
            ctx.max_b_frames = 0
            ctx.time_base = Fraction(1, 90000)

            if enc_name == "h264_nvenc":
                ctx.options = {
                    "preset": "p1",
                    "tune": "ull",
                    "zerolatency": "1",
                    "delay": "0",
                    "bf": "0",
                    "forced-idr": "1",
                }
            elif enc_name == "h264_amf":
                ctx.options = {"usage": "ultralowlatency", "quality": "speed", "header_insertion_mode": "idr"}
            elif enc_name == "h264_qsv":
                ctx.options = {"preset": "veryfast", "look_ahead": "0"}
            elif enc_name == "h264_videotoolbox":
                ctx.options = {"realtime": "1", "allow_sw": "1"}
            else:
                ctx.options = {
                    "preset": "ultrafast",
                    "tune": "zerolatency",
                    "threads": "4",
                    "x264-params": (
                        "repeat-headers=1:annexb=1:bframes=0:rc-lookahead=0:"
                        "sync-lookahead=0:sliced-threads=1:scenecut=0"
                    ),
                }

            ctx.open()
            extradata = bytes(ctx.extradata) if ctx.extradata else b""
            logger.debug("OBS /cropped.ts opened %s (%s) %dx%d@%dfps", enc_name, pix_fmt, w, h, rate)
            return ctx, enc_name, pix_fmt, extradata
        except Exception as exc:
            last_err = exc
            continue

    raise RuntimeError(f"Failed to initialize /cropped.ts encoder: {last_err}")


class _FastJpegEncoder:
    """Fast RGB24 -> JPEG encoder preferring PyAV libavcodec SIMD mjpeg with Pillow fallback."""

    def __init__(self, quality: int = 82) -> None:
        self._quality = quality
        self._av: Any = None
        try:
            import av

            self._av = av
        except ImportError:
            self._av = None
        self._ctx: Any = None
        self._dims: tuple[int, int] = (0, 0)
        self._av_failed = False

    def encode(self, frame_rgb: np.ndarray) -> bytes:
        h, w = frame_rgb.shape[:2]
        if self._av is not None and not self._av_failed and (w % 2 == 0) and (h % 2 == 0):
            try:
                if self._ctx is None or self._dims != (w, h):
                    ctx = self._av.CodecContext.create("mjpeg", "w")
                    ctx.width = w
                    ctx.height = h
                    ctx.pix_fmt = "yuvj420p"
                    ctx.time_base = Fraction(1, 60)
                    ctx.qmin = 5
                    ctx.qmax = 8
                    ctx.options = {"strict": "unofficial"}
                    ctx.open()
                    self._ctx = ctx
                    self._dims = (w, h)
                vf = self._av.VideoFrame.from_ndarray(frame_rgb, format="rgb24").reformat(format="yuvj420p")
                pkts = self._ctx.encode(vf)
                if pkts:
                    return bytes(pkts[0])
            except Exception:
                self._av_failed = True
                self._ctx = None

        buf = io.BytesIO()
        Image.fromarray(frame_rgb).save(buf, format="JPEG", quality=self._quality, subsampling=2)
        return buf.getvalue()


class ObsStreamServer:
    """Multi-client local HTTP server feeding OBS Media Source / Browser Source with zero windows."""

    def __init__(
        self,
        get_cropped_frame: Callable[[], np.ndarray | None],
        get_target_fps: Callable[[], int] = lambda: 30,
        host: str = "127.0.0.1",
        *,
        on_raw_subscriber_connected: Callable[[], None] | None = None,
        wait_for_frame: Callable[[int, float], tuple[int, bool]] | None = None,
        get_cropped_frame_with_seq: Callable[[], tuple[int, np.ndarray | None]] | None = None,
        get_cropped_nv12_with_seq: Callable[[], tuple[int, tuple[int, int], np.ndarray | None]] | None = None,
    ) -> None:
        self._get_cropped_frame = get_cropped_frame
        self._get_target_fps = get_target_fps
        self._host = host
        self._on_raw_subscriber_connected = on_raw_subscriber_connected
        self._wait_for_frame = wait_for_frame
        self._get_cropped_frame_with_seq = get_cropped_frame_with_seq
        self._get_cropped_nv12_with_seq = get_cropped_nv12_with_seq

        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._bound_port = 0

        # Raw H.264/HEVC pass-through subscriber queues + latest IDR cache
        self._raw_lock = threading.Lock()
        self._sps_pps: bytes = b""
        self._raw_codec: str = "h264"
        self._last_raw_kf: tuple[bytes, bytes, str, float] | None = None
        self._raw_subs: list[_LowLatencyRawQueue] = []

        # Shared JPEG cache keyed by (frame_seq, width, height) across concurrent MJPEG clients
        self._mjpeg_cache_lock = threading.Lock()
        self._mjpeg_cache_key: tuple[int, int, int] = (-1, 0, 0)
        self._mjpeg_cache_bytes: bytes = b""
        self._mjpeg_encode_count = 0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def bound_port(self) -> int:
        return self._bound_port

    def url_for(self, mode: str) -> str:
        port = self._bound_port or 19100
        if mode == "raw_ts":
            return f"http://{self._host}:{port}/raw.ts"
        if mode == "cropped_ts":
            return f"http://{self._host}:{port}/cropped.ts"
        if mode == "browser_view":
            return f"http://{self._host}:{port}/view"
        return f"http://{self._host}:{port}/cropped.mjpg"

    def push_raw_config(self, sps_pps: bytes) -> None:
        with self._raw_lock:
            self._sps_pps = bytes(sps_pps)

    def set_raw_codec(self, codec: str) -> None:
        with self._raw_lock:
            norm = "hevc" if codec.lower() in ("hevc", "h265") else "h264"
            if norm != self._raw_codec:
                self._raw_codec = norm
                self._last_raw_kf = None

    def clear_raw_cache(self) -> None:
        with self._raw_lock:
            self._last_raw_kf = None
            self._sps_pps = b""

    def push_raw_frame(self, annex_b: bytes, is_keyframe: bool) -> None:
        if not self._running or not annex_b:
            return
        arrived_ts = time.monotonic()
        with self._raw_lock:
            sps = self._sps_pps
            codec = self._raw_codec
            if is_keyframe:
                self._last_raw_kf = (annex_b, sps, codec, arrived_ts)
            if not self._raw_subs:
                return
            subs = list(self._raw_subs)
        item = (annex_b, bool(is_keyframe), sps, codec, arrived_ts)
        for q in subs:
            q.put(item)

    def _subscribe_raw(self) -> _LowLatencyRawQueue:
        q = _LowLatencyRawQueue(maxsize=4)
        with self._raw_lock:
            self._raw_subs.append(q)
        return q

    def _unsubscribe_raw(self, q: _LowLatencyRawQueue) -> None:
        with self._raw_lock:
            if q in self._raw_subs:
                self._raw_subs.remove(q)

    def start(self, port: int = 19100) -> int:
        if self._running:
            return self._bound_port

        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:
                pass

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path in ("/", "/view"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(_HTML_VIEW)))
                    self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                    self.end_headers()
                    self.wfile.write(_HTML_VIEW)
                elif path == "/cropped.mjpg":
                    parent._serve_mjpeg(self)
                elif path == "/cropped.ts":
                    parent._serve_cropped_ts(self)
                elif path == "/raw.ts":
                    parent._serve_raw_ts(self)
                else:
                    self.send_error(404, "Not Found")

        class ReuseServer(ThreadingHTTPServer):
            allow_reuse_address = sys.platform != "win32"
            daemon_threads = True

        httpd = ReuseServer((self._host, int(port)), Handler)
        self._httpd = httpd
        self._bound_port = int(httpd.server_address[1])
        self._running = True
        self._thread = threading.Thread(target=httpd.serve_forever, name="vcam-obs-http", daemon=True)
        self._thread.start()
        return self._bound_port

    def stop(self) -> None:
        self._running = False
        with self._raw_lock:
            for q in self._raw_subs:
                q.wake()
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._bound_port = 0

    def _fetch_rgb_with_seq(self) -> tuple[int, np.ndarray | None]:
        if self._get_cropped_frame_with_seq is not None:
            return self._get_cropped_frame_with_seq()
        frame = self._get_cropped_frame()
        if frame is None:
            return -1, None
        return -2, frame

    def _get_or_encode_jpeg(self, seq: int, frame: np.ndarray, encoder: _FastJpegEncoder) -> bytes:
        h, w = frame.shape[:2]
        if seq >= 0:
            key = (seq, w, h)
            with self._mjpeg_cache_lock:
                if self._mjpeg_cache_key == key and self._mjpeg_cache_bytes:
                    return self._mjpeg_cache_bytes
            jpg = encoder.encode(frame)
            with self._mjpeg_cache_lock:
                self._mjpeg_cache_key = key
                self._mjpeg_cache_bytes = jpg
                self._mjpeg_encode_count += 1
            return jpg
        with self._mjpeg_cache_lock:
            self._mjpeg_encode_count += 1
        return encoder.encode(frame)

    def _serve_mjpeg(self, handler: BaseHTTPRequestHandler) -> None:
        _configure_stream_socket(handler)
        handler.send_response(200)
        handler.send_header("Content-Type", "multipart/x-mixed-replace; boundary=vcamframe")
        handler.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        handler.send_header("Pragma", "no-cache")
        handler.send_header("Connection", "close")
        handler.end_headers()

        encoder = _FastJpegEncoder(quality=82)
        last_sent_seq = -1
        last_send_ts = 0.0
        next_deadline = time.perf_counter()

        while self._running:
            fps = max(5, min(120, int(self._get_target_fps())))
            interval = 1.0 / float(fps)

            frame_start_ts = time.perf_counter()
            if self._wait_for_frame is not None and last_sent_seq >= 0:
                cur_seq, has_frame = self._wait_for_frame(last_sent_seq, 0.25)
                if not self._running:
                    break
                if not has_frame:
                    last_sent_seq = -1
                    continue
                frame_start_ts = time.perf_counter()
                if cur_seq == last_sent_seq and (frame_start_ts - last_send_ts) < 0.25:
                    continue
                if last_send_ts > 0.0 and cur_seq != last_sent_seq:
                    if (frame_start_ts - last_send_ts) < interval * 0.72:
                        last_sent_seq = cur_seq
                        continue
            elif self._wait_for_frame is None:
                now = frame_start_ts
                rem = next_deadline - now
                if rem > 0.002:
                    time.sleep(min(rem - 0.001, 0.001))
                while self._running and time.perf_counter() < next_deadline:
                    time.sleep(0)
                frame_start_ts = time.perf_counter()
                next_deadline = max(frame_start_ts, next_deadline + interval)

            seq, frame = self._fetch_rgb_with_seq()
            if frame is None:
                last_sent_seq = -1
                if self._wait_for_frame is None:
                    time.sleep(0.03)
                continue

            jpg = self._get_or_encode_jpeg(seq, frame, encoder)
            header = (
                f"--vcamframe\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpg)}\r\n\r\n"
            ).encode("ascii")
            try:
                handler.wfile.write(header + jpg + b"\r\n")
                handler.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                break
            last_sent_seq = seq
            last_send_ts = frame_start_ts

    def _serve_raw_ts(self, handler: BaseHTTPRequestHandler) -> None:
        _configure_stream_socket(handler)
        handler.send_response(200)
        handler.send_header("Content-Type", "video/mp2t")
        handler.send_header("Cache-Control", "no-cache, no-store")
        handler.send_header("Connection", "close")
        handler.end_headers()

        sub = self._subscribe_raw()
        if self._on_raw_subscriber_connected is not None:
            try:
                self._on_raw_subscriber_connected()
            except Exception as exc:
                logger.debug("on_raw_subscriber_connected warning: %s", exc)

        muxer = RawH264TsMuxer(codec=self._raw_codec)
        got_key = False
        stream_t0: float | None = None
        connect_ts = time.monotonic()

        try:
            while self._running:
                item = sub.get(timeout=0.18)
                if item is None:
                    if not got_key and (time.monotonic() - connect_ts) >= 0.16:
                        with self._raw_lock:
                            cached = self._last_raw_kf
                        if cached is not None and (time.monotonic() - cached[3]) <= 2.0:
                            c_nalu, c_sps, c_codec, _c_ts = cached
                            muxer.set_codec(c_codec)
                            stream_t0 = time.monotonic()
                            ts_bytes = muxer.mux_access_unit(
                                c_nalu,
                                is_keyframe=True,
                                sps_pps=c_sps,
                                pts90k=PCR_LEAD_90K,
                            )
                            got_key = True
                            if ts_bytes:
                                try:
                                    handler.wfile.write(ts_bytes)
                                    handler.wfile.flush()
                                except (BrokenPipeError, ConnectionResetError, OSError):
                                    break
                    continue

                nalu, is_kf, sps_pps, codec, arrived_ts = item
                muxer.set_codec(codec)
                if not got_key:
                    if not is_kf:
                        continue
                    got_key = True
                    stream_t0 = arrived_ts

                assert stream_t0 is not None
                pts90k = max(0, int((arrived_ts - stream_t0) * 90000.0)) + PCR_LEAD_90K
                ts_bytes = muxer.mux_access_unit(
                    nalu,
                    is_keyframe=is_kf,
                    sps_pps=sps_pps,
                    pts90k=pts90k,
                )
                if ts_bytes:
                    try:
                        handler.wfile.write(ts_bytes)
                        handler.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break
        finally:
            self._unsubscribe_raw(sub)

    def _serve_cropped_ts(self, handler: BaseHTTPRequestHandler) -> None:
        try:
            import av
        except ImportError:
            handler.send_error(503, "PyAV unavailable")
            return

        init_dims: tuple[int, int] | None = None
        for _ in range(40):
            if not self._running:
                return
            if self._get_cropped_nv12_with_seq is not None:
                _s, dims, nv = self._get_cropped_nv12_with_seq()
                if nv is not None and dims[0] >= 16 and dims[1] >= 16:
                    init_dims = dims
                    break
            _s, first = self._fetch_rgb_with_seq()
            if first is not None:
                init_dims = (int(first.shape[1]), int(first.shape[0]))
                break
            time.sleep(0.05)

        if init_dims is None:
            handler.send_error(503, "No active video frame")
            return

        _configure_stream_socket(handler)
        handler.send_response(200)
        handler.send_header("Content-Type", "video/mp2t")
        handler.send_header("Cache-Control", "no-cache, no-store")
        handler.send_header("Connection", "close")
        handler.end_headers()

        cur_w, cur_h = init_dims[0] & ~1, init_dims[1] & ~1
        cur_fps = max(15, min(120, int(self._get_target_fps())))
        force_sw = False
        muxer = RawH264TsMuxer(codec="h264")

        enc_ctx, enc_name, enc_pix_fmt, extradata = _open_low_latency_h264_encoder(
            av, cur_w, cur_h, cur_fps, force_software=force_sw
        )
        stream_t0 = time.perf_counter()
        last_pts = -1
        last_sent_seq = -1
        last_encode_ts = 0.0
        next_deadline = stream_t0
        frame_idx = 0

        try:
            while self._running:
                target_fps = max(15, min(120, int(self._get_target_fps())))
                interval = 1.0 / float(target_fps)

                frame_start_ts = time.perf_counter()
                if self._wait_for_frame is not None and last_sent_seq >= 0:
                    cur_seq, has_frame = self._wait_for_frame(last_sent_seq, 0.25)
                    if not self._running:
                        break
                    if not has_frame:
                        last_sent_seq = -1
                        continue
                    frame_start_ts = time.perf_counter()
                    if cur_seq == last_sent_seq and (frame_start_ts - last_encode_ts) < 0.25:
                        continue
                    if last_encode_ts > 0.0 and cur_seq != last_sent_seq:
                        if (frame_start_ts - last_encode_ts) < interval * 0.72:
                            last_sent_seq = cur_seq
                            continue
                elif self._wait_for_frame is None:
                    now = frame_start_ts
                    rem = next_deadline - now
                    if rem > 0.002:
                        time.sleep(min(rem - 0.001, 0.001))
                    while self._running and time.perf_counter() < next_deadline:
                        time.sleep(0)
                    frame_start_ts = time.perf_counter()
                    next_deadline = max(frame_start_ts, next_deadline + interval)

                seq = -1
                vf = None
                frame_dims: tuple[int, int] | None = None

                if enc_pix_fmt == "nv12" and self._get_cropped_nv12_with_seq is not None:
                    seq, dims, nv12_arr = self._get_cropped_nv12_with_seq()
                    if nv12_arr is not None and dims[0] >= 16 and dims[1] >= 16:
                        frame_dims = (dims[0] & ~1, dims[1] & ~1)
                        if frame_dims == (cur_w, cur_h):
                            vf = _make_nv12_av_frame(av, nv12_arr, cur_w, cur_h)

                if vf is None and frame_dims is None:
                    seq, rgb_frame = self._fetch_rgb_with_seq()
                    if rgb_frame is None:
                        last_sent_seq = -1
                        if self._wait_for_frame is None:
                            time.sleep(0.03)
                        continue
                    fw, fh = int(rgb_frame.shape[1]) & ~1, int(rgb_frame.shape[0]) & ~1
                    frame_dims = (fw, fh)
                    if frame_dims == (cur_w, cur_h):
                        if rgb_frame.shape[1] != cur_w or rgb_frame.shape[0] != cur_h:
                            rgb_frame = rgb_frame[:cur_h, :cur_w]
                        vf = av.VideoFrame.from_ndarray(np.ascontiguousarray(rgb_frame), format="rgb24")
                        if enc_pix_fmt != "rgb24":
                            vf = vf.reformat(format=enc_pix_fmt)

                if frame_dims is not None and frame_dims != (cur_w, cur_h):
                    try:
                        enc_ctx.close()
                    except Exception:
                        pass
                    cur_w, cur_h = frame_dims
                    cur_fps = target_fps
                    enc_ctx, enc_name, enc_pix_fmt, extradata = _open_low_latency_h264_encoder(
                        av, cur_w, cur_h, cur_fps, force_software=force_sw
                    )
                    frame_idx = 0
                    last_sent_seq = -1
                    continue

                if vf is None:
                    continue

                now_enc = time.perf_counter()
                pts90k = int((now_enc - stream_t0) * 90000.0) + PCR_LEAD_90K
                if pts90k <= last_pts:
                    pts90k = last_pts + 1
                last_pts = pts90k
                vf.pts = pts90k
                vf.time_base = Fraction(1, 90000)
                if frame_idx in (0, 8):
                    vf.pict_type = getattr(av.video.frame.PictureType, "I", 1)

                try:
                    pkts = enc_ctx.encode(vf)
                except Exception as exc:
                    if not force_sw and enc_name != "libx264":
                        logger.warning("OBS /cropped.ts %s encode failed (%s); falling back to libx264", enc_name, exc)
                        force_sw = True
                        try:
                            enc_ctx.close()
                        except Exception:
                            pass
                        enc_ctx, enc_name, enc_pix_fmt, extradata = _open_low_latency_h264_encoder(
                            av, cur_w, cur_h, cur_fps, force_software=True
                        )
                        frame_idx = 0
                        continue
                    raise

                out_chunks: list[bytes] = []
                for pkt in pkts:
                    nalu = bytes(pkt)
                    if not nalu:
                        continue
                    pkt_pts = int(pkt.pts) if pkt.pts is not None else pts90k
                    ts_bytes = muxer.mux_access_unit(
                        nalu,
                        is_keyframe=bool(pkt.is_keyframe),
                        sps_pps=extradata,
                        pts90k=pkt_pts,
                    )
                    if ts_bytes:
                        out_chunks.append(ts_bytes)

                if out_chunks:
                    try:
                        handler.wfile.write(b"".join(out_chunks))
                        handler.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break
                frame_idx += 1
                last_sent_seq = seq
                last_encode_ts = frame_start_ts
        finally:
            try:
                enc_ctx.close()
            except Exception:
                pass
