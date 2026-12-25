"""VCAM-UDP v1 MTU-safe media datagram assembler and UDP receiver server."""

from __future__ import annotations

import logging
import socket
import struct
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from vcam_desktop.protocol.framing import decode_rotation_flags
from vcam_desktop.rust_bridge import get_rust_core

logger = logging.getLogger(__name__)

UDP_MAGIC = b"VU"
UDP_HEADER_FMT = "!2sHIHHHH"
UDP_HEADER_SIZE = struct.calcsize(UDP_HEADER_FMT)  # 16 bytes
MAX_UDP_DATAGRAM = 2048


@dataclass(slots=True)
class ParsedUdpDatagram:
    session_id: int
    frame_seq: int
    frag_idx: int
    frag_cnt: int
    flags: int
    payload: bytes

    @property
    def is_probe(self) -> bool:
        return self.frag_cnt == 0


@dataclass(slots=True)
class ReassembledFrame:
    frame_seq: int
    payload: bytes
    rotation_deg: int
    is_keyframe: bool


def pack_udp_probe(session_id: int, token: int) -> bytes:
    return struct.pack(UDP_HEADER_FMT, UDP_MAGIC, session_id & 0xFFFF, token & 0xFFFFFFFF, 0, 0, 0, 0)


def fragment_udp_frame(
    session_id: int,
    frame_seq: int,
    flags: int,
    payload: bytes,
    max_frag_payload: int = 1180,
) -> list[bytes]:
    if not payload:
        return []
    frag_cnt = (len(payload) + max_frag_payload - 1) // max_frag_payload
    out: list[bytes] = []
    offset = 0
    for idx in range(frag_cnt):
        chunk = payload[offset : offset + max_frag_payload]
        hdr = struct.pack(
            UDP_HEADER_FMT,
            UDP_MAGIC,
            session_id & 0xFFFF,
            frame_seq & 0xFFFFFFFF,
            idx,
            frag_cnt,
            flags & 0xFFFF,
            len(chunk),
        )
        out.append(hdr + chunk)
        offset += len(chunk)
    return out


def parse_udp_datagram(data: bytes) -> ParsedUdpDatagram | None:
    if len(data) < UDP_HEADER_SIZE or data[:2] != UDP_MAGIC:
        return None
    _, session_id, frame_seq, frag_idx, frag_cnt, flags, payload_len = struct.unpack_from(
        UDP_HEADER_FMT, data, 0
    )
    if UDP_HEADER_SIZE + payload_len > len(data):
        return None
    payload = data[UDP_HEADER_SIZE : UDP_HEADER_SIZE + payload_len]
    return ParsedUdpDatagram(
        session_id=session_id,
        frame_seq=frame_seq,
        frag_idx=frag_idx,
        frag_cnt=frag_cnt,
        flags=flags,
        payload=payload,
    )


@dataclass(slots=True)
class _PendingFrame:
    frag_cnt: int
    flags: int
    created_at: float
    parts: dict[int, bytes] = field(default_factory=dict)


class UdpMediaAssembler:
    """Out-of-order tolerant frame reassembler with tight latency budget & PLI throttling."""

    def __init__(
        self,
        max_frame_age_sec: float = 0.060,
        pli_cooldown_sec: float = 0.40,
    ) -> None:
        self._max_age = max_frame_age_sec
        self._pli_cooldown = pli_cooldown_sec
        self._session_id: int = 0
        self._pending: dict[int, _PendingFrame] = {}
        self._last_delivered_seq: int = -1
        self._last_pli_ts: float = 0.0
        self._recent_outcomes: deque[tuple[float, bool]] = deque()  # (ts, completed)
        rc = get_rust_core()
        self._rust = (
            rc.RustUdpAssembler(max_frame_age_sec, pli_cooldown_sec)
            if rc is not None
            else None
        )
        self._used_rust_raw = False

    def reset(self, session_id: int) -> None:
        self._session_id = session_id & 0xFFFF
        self._pending.clear()
        self._last_delivered_seq = -1
        self._recent_outcomes.clear()
        self._used_rust_raw = False
        if self._rust is not None:
            self._rust.reset(self._session_id)

    @property
    def loss_pct(self) -> float:
        return self.compute_loss_pct()

    def compute_loss_pct(self, now: float | None = None) -> float:
        ts = time.monotonic() if now is None else now
        if self._rust is not None and self._used_rust_raw:
            return float(self._rust.compute_loss_pct(ts))
        while self._recent_outcomes and ts - self._recent_outcomes[0][0] > 3.0:
            self._recent_outcomes.popleft()
        total = len(self._recent_outcomes)
        if total == 0:
            return 0.0
        lost = sum(1 for _, ok in self._recent_outcomes if not ok)
        return round(100.0 * lost / total, 1)

    def feed_raw(
        self,
        data: bytes,
        now: float | None = None,
    ) -> tuple[ReassembledFrame | None, bool]:
        """Fast path: parse & reassemble raw UDP datagram (uses Rust SIMD/RS-FEC assembler when available)."""
        ts = time.monotonic() if now is None else now
        if self._rust is not None:
            self._used_rust_raw = True
            frame_tuple, should_pli, _nack = self._rust.feed_raw(data, ts)
            if frame_tuple is None:
                return None, bool(should_pli)
            seq, payload, rot, kf = frame_tuple
            return (
                ReassembledFrame(
                    frame_seq=int(seq),
                    payload=bytes(payload),
                    rotation_deg=int(rot),
                    is_keyframe=bool(kf),
                ),
                bool(should_pli),
            )
        dgram = parse_udp_datagram(data)
        if dgram is None:
            return None, False
        return self.feed(dgram, now=ts)

    def feed(
        self,
        dgram: ParsedUdpDatagram,
        now: float | None = None,
    ) -> tuple[ReassembledFrame | None, bool]:
        """Feeds one parsed UDP datagram.

        Returns `(completed_frame_or_None, should_request_keyframe_pli)`.
        """
        ts = time.monotonic() if now is None else now
        if dgram.is_probe or dgram.session_id != self._session_id:
            return None, False
        if dgram.frag_cnt <= 0 or dgram.frag_idx >= dgram.frag_cnt:
            return None, False
        if dgram.frame_seq <= self._last_delivered_seq:
            return None, False

        need_pli = False
        entry = self._pending.get(dgram.frame_seq)
        if entry is None:
            entry = _PendingFrame(frag_cnt=dgram.frag_cnt, flags=dgram.flags, created_at=ts)
            self._pending[dgram.frame_seq] = entry
        entry.parts[dgram.frag_idx] = dgram.payload

        completed: ReassembledFrame | None = None
        if len(entry.parts) == entry.frag_cnt:
            payload = b"".join(entry.parts[i] for i in range(entry.frag_cnt))
            rot, kf = decode_rotation_flags(entry.flags)
            completed = ReassembledFrame(
                frame_seq=dgram.frame_seq,
                payload=payload,
                rotation_deg=rot,
                is_keyframe=kf,
            )
            del self._pending[dgram.frame_seq]

            # Count any older incomplete frames as dropped immediately (no HoL blocking!)
            stale_seqs = [s for s in self._pending if s < dgram.frame_seq]
            for s in stale_seqs:
                del self._pending[s]
                self._recent_outcomes.append((ts, False))
                need_pli = True

            # Also detect completely skipped sequence numbers
            if self._last_delivered_seq >= 0 and dgram.frame_seq > self._last_delivered_seq + 1:
                gap = min(20, dgram.frame_seq - self._last_delivered_seq - 1 - len(stale_seqs))
                for _ in range(max(0, gap)):
                    self._recent_outcomes.append((ts, False))
                    need_pli = True

            self._last_delivered_seq = dgram.frame_seq
            self._recent_outcomes.append((ts, True))

        # Expire aged incomplete frames
        expired = [s for s, f in self._pending.items() if ts - f.created_at > self._max_age]
        for s in expired:
            del self._pending[s]
            self._recent_outcomes.append((ts, False))
            need_pli = True

        # Cap pending dictionary size
        while len(self._pending) > 12:
            oldest = min(self._pending)
            del self._pending[oldest]
            self._recent_outcomes.append((ts, False))
            need_pli = True

        should_pli = False
        if need_pli and (ts - self._last_pli_ts) >= self._pli_cooldown:
            self._last_pli_ts = ts
            should_pli = True

        return completed, should_pli


class UdpMediaServer:
    """Background UDP listener paired with VcamTcpServer for low-latency H.264 media frames."""

    def __init__(
        self,
        on_video_frame: Callable[[bytes, int, bool], None] | None = None,
        on_request_keyframe: Callable[[], None] | None = None,
    ) -> None:
        self._on_video_frame = on_video_frame
        self._on_request_keyframe = on_request_keyframe
        self._sock: socket.socket | None = None
        self._running = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._assembler = UdpMediaAssembler()
        self._session_id = 0
        self._session_active = False
        self._bound_port = 0

    @property
    def bound_host(self) -> str:
        if self._sock is not None:
            return str(self._sock.getsockname()[0])
        return ""

    @property
    def bound_port(self) -> int:
        return self._bound_port

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def loss_pct(self) -> float:
        with self._lock:
            return self._assembler.loss_pct

    def set_session(self, session_id: int) -> None:
        with self._lock:
            self._session_id = session_id & 0xFFFF
            self._session_active = self._session_id != 0
            self._assembler.reset(self._session_id)

    def clear_session(self) -> None:
        """Invalidate active UDP media session so trailing post-disconnect datagrams are dropped."""
        with self._lock:
            self._session_id = 0
            self._session_active = False
            self._assembler.reset(0)

    def start(self, host: str, port: int) -> int:
        self.stop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # Unicast UDP has no TIME_WAIT state; use SO_EXCLUSIVEADDRUSE on Windows and avoid
        # SO_REUSEADDR on macOS/BSD so port conflicts fail fast instead of silently sharing ports.
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        except OSError:
            pass
        try:
            sock.bind((host, port))
        except OSError:
            sock.close()
            raise
        sock.settimeout(0.4)
        self._sock = sock
        self._bound_port = int(sock.getsockname()[1])
        self._running = True
        self._thread = threading.Thread(target=self._recv_loop, name="vcam-udp-recv", daemon=True)
        self._thread.start()
        return self._bound_port

    def stop(self) -> None:
        self._running = False
        self.clear_session()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        self._bound_port = 0

    def _recv_loop(self) -> None:
        while self._running and self._sock is not None:
            try:
                data, addr = self._sock.recvfrom(MAX_UDP_DATAGRAM)
            except TimeoutError:
                continue
            except OSError:
                break

            if len(data) < UDP_HEADER_SIZE or data[:2] != UDP_MAGIC:
                continue

            # Fast probe check (frag_cnt == 0 at header bytes 10..12)
            if data[10] == 0 and data[11] == 0:
                dgram = parse_udp_datagram(data)
                if dgram is not None and dgram.is_probe:
                    with self._lock:
                        active = self._session_active
                        expected_sid = self._session_id
                    if active and dgram.session_id == expected_sid:
                        try:
                            self._sock.sendto(data[:UDP_HEADER_SIZE], addr)
                        except OSError:
                            pass
                continue

            with self._lock:
                if not self._session_active:
                    continue
                frame, need_pli = self._assembler.feed_raw(data)

            if frame is not None and self._on_video_frame is not None:
                self._on_video_frame(frame.payload, frame.rotation_deg, frame.is_keyframe)
            if need_pli and self._on_request_keyframe is not None:
                self._on_request_keyframe()
