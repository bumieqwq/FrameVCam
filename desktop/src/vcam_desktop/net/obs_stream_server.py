"""Windowless local HTTP streaming server for OBS Media Source & Browser Source capture.

Endpoints (default 127.0.0.1:9100, zero extra desktop windows required):
  - GET /view         : Full-bleed HTML wrapper for OBS Browser Source
  - GET /cropped.mjpg : Low-latency cropped/rotated/standby MJPEG stream (OBS Media/Browser Source)
  - GET /cropped.ts   : PyAV ultrafast/zerolatency H.264 MPEG-TS of cropped output (OBS Media Source)
  - GET /raw.ts       : Zero-reencode direct pass-through H.264 MPEG-TS from phone (4K / 120-240 FPS)
"""

from __future__ import annotations

import io
import logging
import queue
import struct
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

_HTML_VIEW = (
    b"<!DOCTYPE html><html><head><meta charset='utf-8'><title>VCam OBS Feed</title>"
    b"<style>html,body{margin:0;padding:0;width:100%;height:100%;background:#000;overflow:hidden;}"
    b"img{width:100vw;height:100vh;object-fit:contain;display:block;}</style></head>"
    b"<body><img src='/cropped.mjpg' alt='VCam Live Feed'></body></html>"
)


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


class RawH264TsMuxer:
    """Minimal zero-dependency 188-byte MPEG-TS muxer for raw H.264 Annex-B pass-through."""

    PID_PAT = 0x0000
    PID_PMT = 0x1000
    PID_VIDEO = 0x0100

    def __init__(self) -> None:
        self._cc_pat = 0
        self._cc_pmt = 0
        self._cc_vid = 0
        self._t0 = time.monotonic()

    def _build_pat(self) -> bytes:
        # PAT section: table_id=0x00, section_syntax=1, section_len=13, tsid=1, ver=0, cur=1, prog1->PID_PMT
        sec = struct.pack("!BHHBBBHH", 0x00, 0xB00D, 0x0001, 0xC1, 0x00, 0x00, 0x0001, 0xE000 | self.PID_PMT)
        sec += struct.pack("!I", _crc32_mpeg2(sec))
        hdr = struct.pack("!BBHB", 0x47, 0x40, self.PID_PAT, 0x10 | (self._cc_pat & 0x0F))
        self._cc_pat = (self._cc_pat + 1) & 0x0F
        body = b"\x00" + sec
        return hdr + body + b"\xFF" * (188 - len(hdr) - len(body))

    def _build_pmt(self) -> bytes:
        # PMT section: program=1, PCR_PID=PID_VIDEO, stream_type=0x1B (H.264), elementary_PID=PID_VIDEO
        sec = struct.pack(
            "!BHHBBBHHBHH",
            0x02,
            0xB012,
            0x0001,
            0xC1,
            0x00,
            0x00,
            0xE000 | self.PID_VIDEO,
            0xF000,
            0x1B,
            0xE000 | self.PID_VIDEO,
            0xF000,
        )
        sec += struct.pack("!I", _crc32_mpeg2(sec))
        hdr = struct.pack("!BBHB", 0x47, 0x40, self.PID_PMT, 0x10 | (self._cc_pmt & 0x0F))
        self._cc_pmt = (self._cc_pmt + 1) & 0x0F
        body = b"\x00" + sec
        return hdr + body + b"\xFF" * (188 - len(hdr) - len(body))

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

    def mux_access_unit(self, annex_b: bytes, is_keyframe: bool, sps_pps: bytes = b"") -> bytes:
        if not annex_b:
            return b""
        pts90k = int((time.monotonic() - self._t0) * 90000.0)
        aud = b"\x00\x00\x00\x01\x09\xF0"
        es = aud + (sps_pps if is_keyframe and sps_pps else b"") + annex_b

        pes = b"\x00\x00\x01\xE0\x00\x00\x80\x80\x05" + self._encode_pts(pts90k) + es

        chunks: list[bytes] = []
        if is_keyframe:
            chunks.append(self._build_pat())
            chunks.append(self._build_pmt())

        offset = 0
        total = len(pes)
        first = True
        while offset < total:
            rem = total - offset
            pusi = 0x40 if first else 0x00
            first = False
            if rem >= 184:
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


class _TsChunkBuffer:
    """File-like writable sink capturing PyAV MPEG-TS output packets in memory."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def write(self, data: bytes) -> int:
        self._buf.extend(data)
        return len(data)

    def flush(self) -> None:
        pass

    def drain(self) -> bytes:
        if not self._buf:
            return b""
        out = bytes(self._buf)
        self._buf.clear()
        return out


class ObsStreamServer:
    """Multi-client local HTTP server feeding OBS Media Source / Browser Source with zero windows."""

    def __init__(
        self,
        get_cropped_frame: Callable[[], np.ndarray | None],
        get_target_fps: Callable[[], int] = lambda: 30,
        host: str = "127.0.0.1",
    ) -> None:
        self._get_cropped_frame = get_cropped_frame
        self._get_target_fps = get_target_fps
        self._host = host

        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._bound_port = 0

        # Raw H.264 pass-through subscriber queues
        self._raw_lock = threading.Lock()
        self._sps_pps: bytes = b""
        self._raw_subs: list[queue.Queue[tuple[bytes, bool, bytes]]] = []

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

    def push_raw_frame(self, annex_b: bytes, is_keyframe: bool) -> None:
        if not self._running:
            return
        with self._raw_lock:
            if not self._raw_subs:
                return
            sps = self._sps_pps
            subs = list(self._raw_subs)
        for q in subs:
            try:
                q.put_nowait((annex_b, is_keyframe, sps))
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait((annex_b, is_keyframe, sps))
                except queue.Empty:
                    pass

    def _subscribe_raw(self) -> queue.Queue[tuple[bytes, bool, bytes]]:
        q: queue.Queue[tuple[bytes, bool, bytes]] = queue.Queue(maxsize=30)
        with self._raw_lock:
            self._raw_subs.append(q)
        return q

    def _unsubscribe_raw(self, q: queue.Queue) -> None:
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
                    self.send_header("Cache-Control", "no-cache")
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

    def _serve_mjpeg(self, handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "multipart/x-mixed-replace; boundary=vcamframe")
        handler.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        handler.send_header("Connection", "close")
        handler.end_headers()

        while self._running:
            fps = max(5, min(60, int(self._get_target_fps())))
            t_start = time.monotonic()
            frame = self._get_cropped_frame()
            if frame is None:
                time.sleep(0.05)
                continue
            buf = io.BytesIO()
            Image.fromarray(frame).save(buf, format="JPEG", quality=85)
            jpg = buf.getvalue()
            header = (
                f"--vcamframe\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpg)}\r\n\r\n"
            ).encode("ascii")
            try:
                handler.wfile.write(header)
                handler.wfile.write(jpg)
                handler.wfile.write(b"\r\n")
                handler.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                break
            elapsed = time.monotonic() - t_start
            remain = (1.0 / fps) - elapsed
            if remain > 0:
                time.sleep(remain)

    def _serve_raw_ts(self, handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "video/mp2t")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "close")
        handler.end_headers()

        sub = self._subscribe_raw()
        muxer = RawH264TsMuxer()
        got_key = False
        try:
            while self._running:
                try:
                    nalu, is_kf, sps_pps = sub.get(timeout=0.3)
                except queue.Empty:
                    continue
                if not got_key:
                    if not is_kf:
                        continue
                    got_key = True
                ts_bytes = muxer.mux_access_unit(nalu, is_keyframe=is_kf, sps_pps=sps_pps)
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

        # Wait briefly for a first cropped frame to know dimensions
        first = None
        for _ in range(40):
            if not self._running:
                return
            first = self._get_cropped_frame()
            if first is not None:
                break
            time.sleep(0.05)
        if first is None:
            handler.send_error(503, "No active video frame")
            return

        h, w = first.shape[:2]
        fps = max(15, min(60, int(self._get_target_fps())))

        handler.send_response(200)
        handler.send_header("Content-Type", "video/mp2t")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "close")
        handler.end_headers()

        sink = _TsChunkBuffer()
        container = av.open(sink, mode="w", format="mpegts")
        stream = container.add_stream("libx264", rate=fps)
        stream.width = w
        stream.height = h
        stream.pix_fmt = "yuv420p"
        stream.options = {"preset": "ultrafast", "tune": "zerolatency", "g": str(fps)}

        try:
            while self._running:
                t_start = time.monotonic()
                frame = self._get_cropped_frame()
                if frame is None:
                    time.sleep(0.03)
                    continue
                if frame.shape[1] != w or frame.shape[0] != h:
                    frame = np.asarray(
                        Image.fromarray(frame).resize((w, h), Image.Resampling.BILINEAR),
                        dtype=np.uint8,
                    )
                vf = av.VideoFrame.from_ndarray(frame, format="rgb24")
                for pkt in stream.encode(vf):
                    container.mux(pkt)
                data = sink.drain()
                if data:
                    try:
                        handler.wfile.write(data)
                        handler.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break
                remain = (1.0 / fps) - (time.monotonic() - t_start)
                if remain > 0:
                    time.sleep(remain)
        finally:
            try:
                container.close()
            except Exception:
                pass
