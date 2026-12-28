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
DEFAULT_MAX_FRAG_PAYLOAD = 1080  # Tunnel-safe MTU (<=1280B over WireGuard/Tailscale/IPv6 + AEAD)


def normalize_peer_ip(ip: str) -> str:
    """Normalize IPv4-mapped IPv6 addresses (`::ffff:192.0.2.1`) and strip IPv6 zone suffixes."""
    cleaned = str(ip or "").strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    low = cleaned.lower()
    if low.startswith("::ffff:") and "." in cleaned:
        return cleaned[7:]
    return cleaned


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
    max_frag_payload: int = DEFAULT_MAX_FRAG_PAYLOAD,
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

    def set_max_frame_age(self, age_sec: float) -> None:
        self._max_age = max(0.040, min(0.250, float(age_sec)))

    def update_rtt_ms(self, rtt_ms: int) -> None:
        """Dynamically adapt frame reassembly expiry window for LAN vs remote WAN/tunnel RTT."""
        if rtt_ms <= 0:
            return
        adaptive = max(0.060, min(0.220, (float(rtt_ms) / 1000.0) * 2.0 + 0.040))
        self.set_max_frame_age(adaptive)

    @property
    def max_frame_age_sec(self) -> float:
        return self._max_age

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
        on_vc_datagram: Callable[[bytes, tuple, str], None] | None = None,
    ) -> None:
        self._on_video_frame = on_video_frame
        self._on_request_keyframe = on_request_keyframe
        self._on_vc_datagram = on_vc_datagram
        self._sock: socket.socket | None = None
        self._tx_lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._assembler = UdpMediaAssembler()
        self._vu2_assembler = None
        self._vu2_active = False
        self._vu2_session_id = 0
        self._vu2_cipher_name = ""
        self._session_id = 0
        self._session_active = False
        self._expected_peer_ip: str = ""
        self._probe_token: int = 0
        self._bound_port = 0
        self._is_dual_stack = False

    @property
    def bound_host(self) -> str:
        if self._sock is not None:
            return str(self._sock.getsockname()[0])
        return ""

    @property
    def is_dual_stack(self) -> bool:
        return self._is_dual_stack

    @property
    def bound_port(self) -> int:
        return self._bound_port

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_encrypted_vu2(self) -> bool:
        with self._lock:
            return self._vu2_active

    @property
    def vu2_auth_failures(self) -> int:
        with self._lock:
            if self._vu2_assembler is not None:
                return int(self._vu2_assembler.auth_failures)
            return 0

    @property
    def loss_pct(self) -> float:
        with self._lock:
            if self._vu2_active and self._vu2_assembler is not None:
                return float(self._vu2_assembler.compute_loss_pct(time.monotonic()))
            return self._assembler.loss_pct

    def update_rtt_ms(self, rtt_ms: int) -> None:
        with self._lock:
            self._assembler.update_rtt_ms(rtt_ms)
            if self._vu2_assembler is not None and rtt_ms > 0:
                adaptive = max(0.060, min(0.220, (float(rtt_ms) / 1000.0) * 2.0 + 0.040))
                self._vu2_assembler.set_max_frame_age(adaptive)

    def set_session(self, session_id: int, peer_ip: str | None = None, probe_token: int = 0) -> None:
        with self._lock:
            self._vu2_active = False
            self._vu2_assembler = None
            self._vu2_session_id = 0
            self._vu2_cipher_name = ""
            self._session_id = session_id & 0xFFFF
            self._session_active = self._session_id != 0
            self._expected_peer_ip = normalize_peer_ip(peer_ip) if peer_ip else ""
            self._probe_token = int(probe_token) & 0xFFFFFFFF
            self._assembler.reset(self._session_id)

    def set_vu2_session(
        self,
        session_id: int,
        cipher_name: str,
        ekm_media44: bytes,
        peer_ip: str | None = None,
    ) -> None:
        rc = get_rust_core()
        if rc is None or not hasattr(rc, "RustVu2Assembler"):
            raise RuntimeError("RustVu2Assembler unavailable in vcam_core")
        asm = rc.RustVu2Assembler(int(session_id), str(cipher_name), bytes(ekm_media44), 0.08, 0.40)
        with self._lock:
            self._session_id = 0
            self._session_active = False
            self._assembler.reset(0)
            self._vu2_assembler = asm
            self._vu2_session_id = int(session_id)
            self._vu2_cipher_name = str(cipher_name)
            self._vu2_active = True
            self._expected_peer_ip = normalize_peer_ip(peer_ip) if peer_ip else ""

    def clear_session(self) -> None:
        """Invalidate active UDP media session so trailing post-disconnect datagrams are dropped."""
        with self._lock:
            self._session_id = 0
            self._session_active = False
            self._vu2_active = False
            self._vu2_assembler = None
            self._vu2_session_id = 0
            self._vu2_cipher_name = ""
            self._expected_peer_ip = ""
            self._probe_token = 0
            self._assembler.reset(0)

    def _open_udp_socket(self, host: str, port: int) -> tuple[socket.socket, bool]:
        cleaned = host.strip()
        if cleaned.startswith("[") and cleaned.endswith("]"):
            cleaned = cleaned[1:-1]

        def _configure_common(s: socket.socket) -> None:
            # Unicast UDP has no TIME_WAIT state; use SO_EXCLUSIVEADDRUSE on Windows and avoid
            # SO_REUSEADDR on macOS/BSD so port conflicts fail fast instead of silently sharing ports.
            if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
            except OSError:
                pass

        if cleaned == "::":
            try:
                sock6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
                _configure_common(sock6)
                sock6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                sock6.bind(("::", port))
                return sock6, True
            except OSError as exc:
                try:
                    sock6.close()
                except Exception:
                    pass
                # Re-raise real port-in-use conflicts; only fallback on IPv6 unsupported errors
                if getattr(exc, "errno", None) in (48, 98, 10048, 10013):
                    raise
                sock4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                _configure_common(sock4)
                try:
                    sock4.bind(("0.0.0.0", port))
                except OSError:
                    sock4.close()
                    raise
                return sock4, False

        if ":" in cleaned:
            sock6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            _configure_common(sock6)
            try:
                sock6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            except OSError:
                pass
            try:
                sock6.bind((cleaned, port))
            except OSError:
                sock6.close()
                raise
            return sock6, False

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _configure_common(sock)
        try:
            sock.bind((cleaned or "0.0.0.0", port))
        except OSError:
            sock.close()
            raise
        return sock, False

    def start(self, host: str, port: int) -> int:
        self.stop()
        sock, dual = self._open_udp_socket(host, port)
        sock.settimeout(0.4)
        self._sock = sock
        self._is_dual_stack = dual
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
        self._is_dual_stack = False

    def set_vc_handler(self, handler: Callable[[bytes, tuple, str], None] | None) -> None:
        self._on_vc_datagram = handler

    def send_raw_datagram(self, data: bytes, addr: tuple) -> None:
        sock = self._sock
        if sock is None:
            return
        with self._tx_lock:
            try:
                sock.sendto(data, addr)
            except OSError:
                pass

    def _recv_loop(self) -> None:
        while self._running and self._sock is not None:
            try:
                data, addr = self._sock.recvfrom(MAX_UDP_DATAGRAM)
            except TimeoutError:
                continue
            except OSError:
                break

            sender_ip = normalize_peer_ip(addr[0]) if addr else ""

            # Multiplexed `VC` reliable UDP control channel (same UDP port as VU2/VU1 media)
            if len(data) >= 20 and data[:2] == b"VC":
                vc_cb = self._on_vc_datagram
                if vc_cb is not None:
                    try:
                        vc_cb(data, addr, sender_ip)
                    except Exception:
                        pass
                continue

            # Encrypted VU2 mode strictly rejects plaintext VU packets and verifies AEAD + replay + peer IP
            with self._lock:
                vu2_mode = self._vu2_active
                expected_ip = self._expected_peer_ip
                vu2_asm = self._vu2_assembler

            if vu2_mode:
                if vu2_asm is None or len(data) < 36 or data[:2] != b"V2":
                    continue
                # Encrypted VU2 relies on cryptographic 128-bit AEAD (derived from TLS 1.3 EKM_MEDIA)
                # + 64-bit random session_id + direction + anti-replay window, so NAT-drifted or
                # KCP/QUIC-proxy-rewritten source IPs work seamlessly without sacrificing security.
                # VU2 header bytes 18..20 hold frag_cnt (0 == encrypted PROBE)
                if data[18] == 0 and data[19] == 0:
                    with self._lock:
                        ack = self._vu2_assembler.handle_probe(data) if self._vu2_assembler is not None else None
                    if ack is not None:
                        try:
                            self._sock.sendto(ack, addr)
                        except OSError:
                            pass
                    continue
                with self._lock:
                    if not self._vu2_active or self._vu2_assembler is None:
                        continue
                    frame_tuple, need_pli = self._vu2_assembler.feed_raw(data, time.monotonic())
                if frame_tuple is not None and self._on_video_frame is not None:
                    _seq, payload, rot, kf = frame_tuple
                    self._on_video_frame(bytes(payload), int(rot), bool(kf))
                if need_pli and self._on_request_keyframe is not None:
                    self._on_request_keyframe()
                continue

            if len(data) < UDP_HEADER_SIZE or data[:2] != UDP_MAGIC:
                continue

            # Fast probe check (frag_cnt == 0 at header bytes 10..12)
            if data[10] == 0 and data[11] == 0:
                dgram = parse_udp_datagram(data)
                if dgram is not None and dgram.is_probe:
                    with self._lock:
                        active = self._session_active
                        expected_sid = self._session_id
                        expected_ip = self._expected_peer_ip
                        expected_tok = self._probe_token
                        tok_matched = bool(expected_tok and dgram.frame_seq == expected_tok)
                        ip_ok = (not expected_ip) or (sender_ip == expected_ip) or tok_matched
                        if active and dgram.session_id == expected_sid and ip_ok:
                            if tok_matched and sender_ip:
                                # Learn NAT/proxy-translated UDP source IP after verifying per-session token
                                self._expected_peer_ip = sender_ip
                        else:
                            active = False
                    if active and dgram.session_id == expected_sid:
                        try:
                            self._sock.sendto(data[:UDP_HEADER_SIZE], addr)
                        except OSError:
                            pass
                continue

            with self._lock:
                if not self._session_active:
                    continue
                if self._expected_peer_ip and sender_ip != self._expected_peer_ip:
                    continue
                frame, need_pli = self._assembler.feed_raw(data)

            if frame is not None and self._on_video_frame is not None:
                self._on_video_frame(frame.payload, frame.rotation_deg, frame.is_keyframe)
            if need_pli and self._on_request_keyframe is not None:
                self._on_request_keyframe()
