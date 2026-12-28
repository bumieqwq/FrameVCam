"""VCAM-UDP Reliable Control Channel (`VC`) multiplexed on the existing UDP media port.

Allows FrameVCam to establish full TLS 1.3 mTLS + SPAKE2/QR/Approval control sessions
over UDP whenever transparent TCP proxies (such as EasyTier KCP/QUIC proxy on kernel
stacks or proxy TUN hijacks) blackhole TCP while raw UDP passes cleanly.

Wire header (`!2sBBIIII`, 20 bytes big-endian):
  magic (2B="VC") | pkt_type (u8) | flags (u8) | conn_id (u32) |
  seq (u32) | ack (u32) | sack_mask (u32) | payload (0..1060 B)

Security & MTU invariants:
- Max UDP payload = 1080 B (IPv6+UDP <= 1128 B < 1280 B WireGuard/Tailscale/EasyTier MTU).
- Stateless 1-RTT HMAC-SHA256 COOKIE handshake: client SYN is padded to 128 B while server
  COOKIE is 44 B (amplification factor 0.34x < 1.0) with ZERO memory allocated before cookie
  verification.
- Shares the exact same `VcamTcpServer` Pre-Auth quarantine semaphore (max 3 concurrent)
  and runs the exact same Rust `rustls` TLS 1.3 mTLS state machine as TCP.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import hmac
import logging
import os
import secrets
import struct
import threading
import time

logger = logging.getLogger(__name__)

VC_MAGIC = b"VC"
VC_HEADER_FMT = "!2sBBIIII"
VC_HEADER_SIZE = struct.calcsize(VC_HEADER_FMT)  # 20 bytes
MAX_VC_PAYLOAD = 1060  # 20 + 1060 = 1080 B UDP payload (< 1280 B IPv6/tunnel MTU)
VC_SYN_MIN_LEN = 128  # Anti-amplification: SYN >= 128 B, COOKIE == 44 B (0.34x)
VC_NONCE_LEN = 8
VC_COOKIE_LEN = 16

PKT_SYN = 0x01
PKT_COOKIE = 0x02
PKT_SYN_ACK = 0x03
PKT_DATA = 0x04
PKT_ACK = 0x05
PKT_FIN = 0x06
PKT_RST = 0x07

FLAG_HAS_COOKIE = 0x01

WINDOW_SIZE = 32
PRE_AUTH_RECV_CAP = 32 * 1024
POST_AUTH_RECV_CAP = 128 * 1024
DEFAULT_INITIAL_RTO = 0.12
MIN_RTO = 0.08
MAX_RTO = 1.0
MAX_RETRIES = 18
IDLE_EXPIRE_SEC = 25.0


@dataclass(slots=True)
class VcPacket:
    pkt_type: int
    flags: int
    conn_id: int
    seq: int
    ack: int
    sack_mask: int
    payload: bytes


def pack_vc_packet(
    pkt_type: int,
    conn_id: int,
    *,
    flags: int = 0,
    seq: int = 0,
    ack: int = 0,
    sack_mask: int = 0,
    payload: bytes = b"",
) -> bytes:
    if len(payload) > MAX_VC_PAYLOAD:
        raise ValueError(f"VC payload exceeds MTU cap {MAX_VC_PAYLOAD}: {len(payload)}")
    hdr = struct.pack(
        VC_HEADER_FMT,
        VC_MAGIC,
        pkt_type & 0xFF,
        flags & 0xFF,
        conn_id & 0xFFFFFFFF,
        seq & 0xFFFFFFFF,
        ack & 0xFFFFFFFF,
        sack_mask & 0xFFFFFFFF,
    )
    return hdr + payload


def parse_vc_packet(data: bytes) -> VcPacket | None:
    if len(data) < VC_HEADER_SIZE or data[:2] != VC_MAGIC:
        return None
    _, pkt_type, flags, conn_id, seq, ack, sack_mask = struct.unpack_from(VC_HEADER_FMT, data, 0)
    payload = data[VC_HEADER_SIZE:]
    if len(payload) > MAX_VC_PAYLOAD:
        return None
    return VcPacket(
        pkt_type=pkt_type,
        flags=flags,
        conn_id=conn_id,
        seq=seq,
        ack=ack,
        sack_mask=sack_mask,
        payload=payload,
    )


@dataclass(slots=True)
class _OutChunk:
    seq: int
    payload: bytes
    first_sent: float
    last_sent: float
    rto: float
    retries: int = 0


class UdpReliableSocket:
    """Socket-like reliable ordered byte-stream over UDP (`VC`), compatible with SocketChannel."""

    def __init__(
        self,
        conn_id: int,
        peer_addr: tuple,
        send_datagram: Callable[[bytes, tuple], None],
        *,
        on_closed: Callable[[], None] | None = None,
        initial_recv_cap: int = PRE_AUTH_RECV_CAP,
    ) -> None:
        self._conn_id = conn_id & 0xFFFFFFFF
        self._peer_addr = peer_addr
        self._send_datagram = send_datagram
        self._on_closed = on_closed

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._timeout: float | None = 10.0

        self._next_tx_seq = 1
        self._unacked: dict[int, _OutChunk] = {}
        self._srtt = 0.08

        self._recv_ack = 0
        self._ooo: dict[int, bytes] = {}
        self._recv_buf = bytearray()
        self._recv_cap = initial_recv_cap
        self._remote_fin_seq: int | None = None

        self._closed = False
        self._eof = False
        self._local_fin_sent = False
        self._last_rx = time.monotonic()

    @property
    def conn_id(self) -> int:
        return self._conn_id

    @property
    def peer_addr(self) -> tuple:
        return self._peer_addr

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def promote_post_auth(self) -> None:
        with self._lock:
            self._recv_cap = POST_AUTH_RECV_CAP

    def settimeout(self, timeout: float | None) -> None:
        with self._lock:
            self._timeout = timeout

    def setsockopt(self, *_args, **_kwargs) -> None:
        """No-op socket compatibility shim."""

    def _compute_sack_mask_locked(self) -> int:
        mask = 0
        base = self._recv_ack + 2
        for s in self._ooo:
            diff = s - base
            if 0 <= diff < 32:
                mask |= 1 << diff
        return mask

    def _send_ack_locked(self) -> None:
        pkt = pack_vc_packet(
            PKT_ACK,
            self._conn_id,
            seq=0,
            ack=self._recv_ack,
            sack_mask=self._compute_sack_mask_locked(),
        )
        self._safe_emit(pkt)

    def _safe_emit(self, raw: bytes) -> None:
        try:
            self._send_datagram(raw, self._peer_addr)
        except OSError:
            pass

    def _apply_ack_locked(self, ack_val: int, sack_mask: int, now: float) -> None:
        # Cumulative ACK
        acked_seqs = [s for s in self._unacked if s <= ack_val]
        for s in acked_seqs:
            ch = self._unacked.pop(s)
            if ch.retries == 0:
                sample = max(0.005, min(2.0, now - ch.first_sent))
                self._srtt = self._srtt * 0.75 + sample * 0.25

        # Selective ACK
        if sack_mask:
            base = ack_val + 2
            for bit in range(32):
                if sack_mask & (1 << bit):
                    s = base + bit
                    ch = self._unacked.pop(s, None)
                    if ch is not None and ch.retries == 0:
                        sample = max(0.005, min(2.0, now - ch.first_sent))
                        self._srtt = self._srtt * 0.75 + sample * 0.25

            # Fast retransmit missing hole `ack_val + 1` when higher chunks were SACKed
            hole = self._unacked.get(ack_val + 1)
            if hole is not None and (now - hole.last_sent) >= 0.025:
                hole.last_sent = now
                hole.retries += 1
                hole.rto = min(MAX_RTO, max(MIN_RTO, hole.rto * 1.4))
                pkt = pack_vc_packet(
                    PKT_DATA,
                    self._conn_id,
                    seq=hole.seq,
                    ack=self._recv_ack,
                    sack_mask=self._compute_sack_mask_locked(),
                    payload=hole.payload,
                )
                self._safe_emit(pkt)

        if acked_seqs or sack_mask:
            self._cond.notify_all()

    def on_packet(self, pkt: VcPacket, addr: tuple) -> None:
        now = time.monotonic()
        with self._lock:
            if self._closed:
                return
            self._peer_addr = addr
            self._last_rx = now

            if pkt.pkt_type == PKT_RST:
                self._eof = True
                self._closed = True
                self._cond.notify_all()
                return

            if pkt.ack > 0 or pkt.sack_mask:
                self._apply_ack_locked(pkt.ack, pkt.sack_mask, now)

            if pkt.pkt_type == PKT_DATA:
                seq = pkt.seq
                if seq <= self._recv_ack:
                    # Duplicate already delivered; re-ACK so sender advances
                    self._send_ack_locked()
                    return
                if seq <= self._recv_ack + WINDOW_SIZE:
                    pending_bytes = len(self._recv_buf) + sum(len(v) for v in self._ooo.values())
                    if seq not in self._ooo and (pending_bytes + len(pkt.payload)) <= self._recv_cap:
                        self._ooo[seq] = pkt.payload
                    while (self._recv_ack + 1) in self._ooo:
                        self._recv_ack += 1
                        self._recv_buf.extend(self._ooo.pop(self._recv_ack))
                    if self._remote_fin_seq is not None and (self._recv_ack + 1) >= self._remote_fin_seq:
                        self._eof = True
                    self._cond.notify_all()
                self._send_ack_locked()
                return

            if pkt.pkt_type == PKT_FIN:
                self._remote_fin_seq = pkt.seq if pkt.seq > 0 else (self._recv_ack + 1)
                if (self._recv_ack + 1) >= self._remote_fin_seq:
                    self._eof = True
                self._send_ack_locked()
                self._cond.notify_all()
                return

    def tick(self, now: float) -> bool:
        """Drive RTO retransmissions. Returns False when the connection expired/closed."""
        to_emit: list[bytes] = []
        expired = False
        with self._lock:
            if self._closed:
                return False
            if (now - self._last_rx) > IDLE_EXPIRE_SEC and not self._unacked:
                self._eof = True
                self._closed = True
                self._cond.notify_all()
                expired = True
            else:
                sack = self._compute_sack_mask_locked()
                for seq in sorted(self._unacked):
                    ch = self._unacked[seq]
                    if (now - ch.last_sent) >= ch.rto:
                        if ch.retries >= MAX_RETRIES:
                            self._eof = True
                            self._closed = True
                            self._cond.notify_all()
                            expired = True
                            break
                        ch.retries += 1
                        ch.last_sent = now
                        ch.rto = min(MAX_RTO, ch.rto * 1.5)
                        to_emit.append(
                            pack_vc_packet(
                                PKT_DATA,
                                self._conn_id,
                                seq=ch.seq,
                                ack=self._recv_ack,
                                sack_mask=sack,
                                payload=ch.payload,
                            )
                        )
        for raw in to_emit:
            self._safe_emit(raw)
        if expired and self._on_closed is not None:
            self._on_closed()
        return not expired

    def sendall(self, data: bytes) -> None:
        if not data:
            return
        offset = 0
        total = len(data)
        while offset < total:
            piece = data[offset : offset + MAX_VC_PAYLOAD]
            offset += len(piece)
            deadline = time.monotonic() + (self._timeout if self._timeout is not None else 10.0)
            with self._lock:
                while len(self._unacked) >= WINDOW_SIZE and not self._closed:
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        raise TimeoutError("VC UDP send window full")
                    self._cond.wait(timeout=min(0.1, rem))
                if self._closed:
                    raise OSError("VC UDP channel closed")
                seq = self._next_tx_seq
                self._next_tx_seq += 1
                now = time.monotonic()
                init_rto = max(MIN_RTO, min(0.4, self._srtt * 2.5 if self._srtt > 0 else DEFAULT_INITIAL_RTO))
                self._unacked[seq] = _OutChunk(seq=seq, payload=piece, first_sent=now, last_sent=now, rto=init_rto)
                pkt = pack_vc_packet(
                    PKT_DATA,
                    self._conn_id,
                    seq=seq,
                    ack=self._recv_ack,
                    sack_mask=self._compute_sack_mask_locked(),
                    payload=piece,
                )
            self._safe_emit(pkt)

    def recv(self, max_bytes: int = 65536) -> bytes:
        with self._lock:
            timeout = self._timeout
            deadline = None if timeout is None else (time.monotonic() + max(0.001, timeout))
            while not self._recv_buf:
                if self._eof or self._closed:
                    return b""
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        raise TimeoutError("VC UDP recv timed out")
                    self._cond.wait(timeout=min(0.1, rem))
                else:
                    self._cond.wait(timeout=0.1)
            take = bytes(self._recv_buf[:max_bytes])
            del self._recv_buf[: len(take)]
            return take

    def shutdown(self, _how: int = 0) -> None:
        with self._lock:
            if not self._local_fin_sent:
                self._local_fin_sent = True
                fin = pack_vc_packet(
                    PKT_FIN,
                    self._conn_id,
                    seq=self._next_tx_seq,
                    ack=self._recv_ack,
                    sack_mask=self._compute_sack_mask_locked(),
                )
                self._safe_emit(fin)

    def close(self) -> None:
        cb = None
        with self._lock:
            if not self._local_fin_sent:
                self._local_fin_sent = True
                fin = pack_vc_packet(
                    PKT_FIN,
                    self._conn_id,
                    seq=self._next_tx_seq,
                    ack=self._recv_ack,
                    sack_mask=self._compute_sack_mask_locked(),
                )
                self._safe_emit(fin)
            if not self._closed:
                self._closed = True
                self._eof = True
                self._cond.notify_all()
                cb = self._on_closed
        if cb is not None:
            cb()


class UdpControlMux:
    """Server-side `VC` demultiplexer with stateless HMAC cookie DoS defense and shared RTO timer."""

    def __init__(
        self,
        send_datagram: Callable[[bytes, tuple], None],
        on_accept: Callable[[UdpReliableSocket, tuple], bool],
    ) -> None:
        self._send_datagram = send_datagram
        self._on_accept = on_accept
        self._secret = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._conns: dict[tuple[str, int, int], UdpReliableSocket] = {}
        self._running = False
        self._timer_thread: threading.Thread | None = None

    @property
    def active_connection_count(self) -> int:
        with self._lock:
            return len(self._conns)

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._timer_thread = threading.Thread(target=self._timer_loop, name="vcam-vc-timer", daemon=True)
        self._timer_thread.start()

    def stop(self) -> None:
        self._running = False
        with self._lock:
            conns = list(self._conns.values())
            self._conns.clear()
        for c in conns:
            c.close()
        if self._timer_thread is not None:
            self._timer_thread.join(timeout=1.5)
            self._timer_thread = None

    def _timer_loop(self) -> None:
        while self._running:
            time.sleep(0.03)
            now = time.monotonic()
            with self._lock:
                items = list(self._conns.items())
            dead_keys: list[tuple[str, int, int]] = []
            for key, conn in items:
                if not conn.tick(now):
                    dead_keys.append(key)
            if dead_keys:
                with self._lock:
                    for key in dead_keys:
                        self._conns.pop(key, None)

    def _compute_cookie(self, peer_ip: str, peer_port: int, conn_id: int, nonce: bytes, epoch: int) -> bytes:
        msg = f"{peer_ip}|{peer_port}|{conn_id}|".encode("ascii") + nonce + struct.pack("!Q", epoch)
        return hmac.new(self._secret, msg, hashlib.sha256).digest()[:VC_COOKIE_LEN]

    def _verify_cookie(self, peer_ip: str, peer_port: int, conn_id: int, nonce: bytes, cookie: bytes) -> bool:
        if len(nonce) != VC_NONCE_LEN or len(cookie) != VC_COOKIE_LEN:
            return False
        epoch = int(time.time() // 60)
        for cand_epoch in (epoch, epoch - 1):
            expected = self._compute_cookie(peer_ip, peer_port, conn_id, nonce, cand_epoch)
            if hmac.compare_digest(expected, cookie):
                return True
        return False

    def handle_datagram(self, data: bytes, addr: tuple, normalized_ip: str) -> None:
        if not self._running:
            return
        pkt = parse_vc_packet(data)
        if pkt is None or pkt.conn_id == 0:
            return

        peer_port = int(addr[1])
        key = (normalized_ip, peer_port, pkt.conn_id)

        if pkt.pkt_type == PKT_SYN:
            if not (pkt.flags & FLAG_HAS_COOKIE):
                # Stage 1: Anti-amplification check + stateless cookie challenge (0 allocation!)
                if len(data) < VC_SYN_MIN_LEN or len(pkt.payload) < VC_NONCE_LEN:
                    return
                nonce = pkt.payload[:VC_NONCE_LEN]
                epoch = int(time.time() // 60)
                cookie = self._compute_cookie(normalized_ip, peer_port, pkt.conn_id, nonce, epoch)
                reply = pack_vc_packet(PKT_COOKIE, pkt.conn_id, payload=nonce + cookie)
                try:
                    self._send_datagram(reply, addr)
                except OSError:
                    pass
                return

            # Stage 2: Verify stateless cookie before allocating any state
            if len(pkt.payload) < (VC_NONCE_LEN + VC_COOKIE_LEN):
                return
            nonce = pkt.payload[:VC_NONCE_LEN]
            cookie = pkt.payload[VC_NONCE_LEN : VC_NONCE_LEN + VC_COOKIE_LEN]
            if not self._verify_cookie(normalized_ip, peer_port, pkt.conn_id, nonce, cookie):
                return

            with self._lock:
                existing = self._conns.get(key)
            if existing is not None:
                # Duplicate SYN+COOKIE (SYN_ACK was dropped): idempotently re-emit SYN_ACK
                try:
                    self._send_datagram(pack_vc_packet(PKT_SYN_ACK, pkt.conn_id), addr)
                except OSError:
                    pass
                return

            def _remove_conn() -> None:
                with self._lock:
                    self._conns.pop(key, None)

            sock = UdpReliableSocket(
                pkt.conn_id,
                addr,
                self._send_datagram,
                on_closed=_remove_conn,
            )
            with self._lock:
                self._conns[key] = sock

            accepted = False
            try:
                accepted = bool(self._on_accept(sock, addr))
            except Exception:
                accepted = False

            if not accepted:
                with self._lock:
                    self._conns.pop(key, None)
                try:
                    self._send_datagram(pack_vc_packet(PKT_RST, pkt.conn_id), addr)
                except OSError:
                    pass
                return

            try:
                self._send_datagram(pack_vc_packet(PKT_SYN_ACK, pkt.conn_id), addr)
            except OSError:
                pass
            return

        with self._lock:
            conn = self._conns.get(key)
        if conn is not None:
            conn.on_packet(pkt, addr)


class UdpReliableClient:
    """Client-side `VC` reliable control channel (used in desktop tests and Python tools)."""

    def __init__(self, host: str, port: int, timeout: float = 5.0) -> None:
        import socket as _socket

        self._host = host
        self._port = int(port)
        self._timeout = float(timeout)
        fam = _socket.AF_INET6 if ":" in host else _socket.AF_INET
        self._sock = _socket.socket(fam, _socket.SOCK_DGRAM)
        self._sock.settimeout(0.05)
        self._target = (host, int(port))
        self._conn_id = int.from_bytes(os.urandom(4), "big") or 1
        self._nonce = os.urandom(VC_NONCE_LEN)
        self._running = False
        self._rx_thread: threading.Thread | None = None
        self._timer_thread: threading.Thread | None = None
        self._reliable: UdpReliableSocket | None = None
        self._non_vc_handler: Callable[[bytes, tuple], None] | None = None

    @property
    def raw_udp_socket(self):
        return self._sock

    def set_non_vc_handler(self, handler: Callable[[bytes, tuple], None] | None) -> None:
        self._non_vc_handler = handler

    def connect(self) -> UdpReliableSocket:
        syn1_payload = self._nonce + b"\x00" * (VC_SYN_MIN_LEN - VC_HEADER_SIZE - VC_NONCE_LEN)
        syn1 = pack_vc_packet(PKT_SYN, self._conn_id, flags=0, payload=syn1_payload)

        deadline = time.monotonic() + self._timeout
        cookie: bytes | None = None
        next_send = 0.0
        while time.monotonic() < deadline and cookie is None:
            now = time.monotonic()
            if now >= next_send:
                self._sock.sendto(syn1, self._target)
                next_send = now + 0.15
            try:
                raw, _addr = self._sock.recvfrom(2048)
            except TimeoutError:
                continue
            pkt = parse_vc_packet(raw)
            if (
                pkt is not None
                and pkt.pkt_type == PKT_COOKIE
                and pkt.conn_id == self._conn_id
                and len(pkt.payload) >= (VC_NONCE_LEN + VC_COOKIE_LEN)
                and pkt.payload[:VC_NONCE_LEN] == self._nonce
            ):
                cookie = pkt.payload[VC_NONCE_LEN : VC_NONCE_LEN + VC_COOKIE_LEN]

        if cookie is None:
            self._sock.close()
            raise TimeoutError("VC UDP COOKIE handshake timed out")

        syn2 = pack_vc_packet(
            PKT_SYN,
            self._conn_id,
            flags=FLAG_HAS_COOKIE,
            payload=self._nonce + cookie,
        )
        got_ack = False
        next_send = 0.0
        while time.monotonic() < deadline and not got_ack:
            now = time.monotonic()
            if now >= next_send:
                self._sock.sendto(syn2, self._target)
                next_send = now + 0.15
            try:
                raw, _addr = self._sock.recvfrom(2048)
            except TimeoutError:
                continue
            pkt = parse_vc_packet(raw)
            if pkt is not None and pkt.conn_id == self._conn_id:
                if pkt.pkt_type == PKT_SYN_ACK:
                    got_ack = True
                elif pkt.pkt_type == PKT_RST:
                    self._sock.close()
                    raise ConnectionRefusedError("VC UDP connection rejected (RST)")

        if not got_ack:
            self._sock.close()
            raise TimeoutError("VC UDP SYN_ACK handshake timed out")

        def _send(raw_bytes: bytes, addr: tuple) -> None:
            self._sock.sendto(raw_bytes, addr)

        rel = UdpReliableSocket(self._conn_id, self._target, _send, initial_recv_cap=POST_AUTH_RECV_CAP)
        rel.settimeout(self._timeout)
        self._reliable = rel
        self._running = True
        self._rx_thread = threading.Thread(target=self._rx_loop, name="vcam-vc-cli-rx", daemon=True)
        self._timer_thread = threading.Thread(target=self._timer_loop, name="vcam-vc-cli-timer", daemon=True)
        self._rx_thread.start()
        self._timer_thread.start()
        return rel

    def _rx_loop(self) -> None:
        while self._running:
            try:
                raw, addr = self._sock.recvfrom(2048)
            except TimeoutError:
                continue
            except OSError:
                break
            pkt = parse_vc_packet(raw)
            if pkt is not None and pkt.conn_id == self._conn_id and self._reliable is not None:
                self._reliable.on_packet(pkt, addr)
            elif self._non_vc_handler is not None:
                self._non_vc_handler(raw, addr)

    def _timer_loop(self) -> None:
        while self._running and self._reliable is not None:
            time.sleep(0.03)
            if not self._reliable.tick(time.monotonic()):
                break

    def close(self) -> None:
        self._running = False
        if self._reliable is not None:
            self._reliable.close()
        try:
            self._sock.close()
        except OSError:
            pass
        if self._rx_thread is not None:
            self._rx_thread.join(timeout=1.0)
        if self._timer_thread is not None:
            self._timer_thread.join(timeout=1.0)
