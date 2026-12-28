"""Hybrid TCP-control + UDP-media server accepting wireless Android VCAM v1/v2 streams.

When `security_manager` is attached (Desktop default):
- Enforces TLS 1.3 mTLS (via Rust `rustls` GIL-free engine) unless user explicitly enabled
  temporary plaintext mode (ephemeral, memory-only, auto-restores on restart).
- Isolates every incoming connection in a bounded Pre-Auth quarantine (max 3 concurrent,
  16 KiB frame cap, 5s handshake timeout, 30s approval timeout) so unauthenticated peers
  can NEVER preempt or disrupt an active streaming session.
- Supports 4 seamless authorization paths inside TLS 1.3 mTLS:
  1. Trusted paired device (`paired_devices.json` mTLS SPKI fingerprint)
  2. QR direct connect (`v=2` pinned fingerprint + active QR token)
  3. 6-digit Connect Code via RFC 9382 SPAKE2-P256 bound to TLS 1.3 RFC 5705 EKM
  4. Interactive Desktop click-to-approve with 6-digit SAS verification
- Activates hardware-adaptive `VU2` AEAD UDP media encryption (AES-128-GCM HW preferred
  <-> ChaCha20-Poly1305 fallback) derived directly from TLS 1.3 EKM_MEDIA.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import logging
import random
import socket
import sys
import threading
import time

from vcam_desktop.net.security import (
    APPROVAL_WAIT_TIMEOUT_SEC,
    MAX_PRE_AUTH_CONCURRENT,
    MAX_PRE_AUTH_PAYLOAD,
    PRE_AUTH_HANDSHAKE_TIMEOUT_SEC,
    PlainSocketChannel,
    RustTlsSocketChannel,
    SecurityManager,
    SocketChannel,
    b64url_decode,
    b64url_encode,
    is_loopback_ip,
    new_random_session_material,
)
from vcam_desktop.net.udp_control import UdpControlMux, UdpReliableSocket
from vcam_desktop.net.udp_media import DEFAULT_MAX_FRAG_PAYLOAD, UdpMediaServer, normalize_peer_ip
from vcam_desktop.protocol import (
    ControlCommand,
    FrameParser,
    HelloMessage,
    MsgType,
    Packet,
    StatusMessage,
    format_host_port,
    pack_frame,
)
from vcam_desktop.protocol.framing import pack_heartbeat_echo
from vcam_desktop.rust_bridge import get_rust_core

logger = logging.getLogger(__name__)


@dataclass
class ClientCallbacks:
    on_connected: Callable[[str], None] | None = None
    on_disconnected: Callable[[str], None] | None = None
    on_hello: Callable[[HelloMessage], None] | None = None
    on_video_config: Callable[[bytes], None] | None = None
    on_video_frame: Callable[[bytes, int, bool], None] | None = None
    on_status: Callable[[StatusMessage], None] | None = None
    on_error: Callable[[str], None] | None = None
    on_security_changed: Callable[[dict[str, object]], None] | None = None


class VcamTcpServer:
    """Single-active-client TCP control server paired with an optional UDP media receiver."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 9000,
        callbacks: ClientCallbacks | None = None,
        heartbeat_timeout_sec: float = 15.0,
        enable_udp: bool = True,
        security_manager: SecurityManager | None = None,
        approval_timeout_sec: float = APPROVAL_WAIT_TIMEOUT_SEC,
    ) -> None:
        self._host = host
        self._port = port
        self._callbacks = callbacks or ClientCallbacks()
        self._heartbeat_timeout = heartbeat_timeout_sec
        self._enable_udp = enable_udp
        self._security = security_manager
        self._approval_timeout = float(approval_timeout_sec)

        self._running = False
        self._is_dual_stack = False
        self._server_sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None

        self._client_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._client_chan: SocketChannel | None = None
        self._client_addr: str = ""
        self._client_peer_ip: str = ""
        self._client_effective_loopback: bool = False
        self._client_device_name: str = ""
        self._client_gen = 0
        self._active_security_info: dict[str, object] = {}

        self._pre_auth_sem = threading.Semaphore(MAX_PRE_AUTH_CONCURRENT)
        self._pre_auth_seq = 0
        self._pre_auth_rejected_count = 0

        self._rx_fps_provider: Callable[[], float] | None = None
        self._rx_bytes_lock = threading.Lock()
        self._rx_video_bytes = 0
        self._external_udp_port: int | None = None
        self._udp_server = UdpMediaServer(
            on_video_frame=self._on_udp_video_frame,
            on_request_keyframe=self._on_udp_pli_request,
        )
        self._vc_mux: UdpControlMux | None = None

    def set_rx_fps_provider(self, provider: Callable[[], float] | None) -> None:
        self._rx_fps_provider = provider

    def set_external_udp_port(self, port: int | None) -> None:
        self._external_udp_port = int(port) if (port and 1 <= int(port) <= 65535) else None

    def pop_rx_bitrate_mbps(self, elapsed_sec: float) -> float:
        with self._rx_bytes_lock:
            n = self._rx_video_bytes
            self._rx_video_bytes = 0
        if elapsed_sec <= 0.0:
            return 0.0
        return round((n * 8.0) / (elapsed_sec * 1_000_000.0), 2)

    @property
    def security_manager(self) -> SecurityManager | None:
        return self._security

    @property
    def active_security_info(self) -> dict[str, object]:
        with self._client_lock:
            return dict(self._active_security_info)

    @property
    def pre_auth_rejected_count(self) -> int:
        return self._pre_auth_rejected_count

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_dual_stack(self) -> bool:
        return self._is_dual_stack

    @property
    def bound_host(self) -> str:
        if self._server_sock is not None:
            return str(self._server_sock.getsockname()[0])
        return self._host

    @property
    def bound_port(self) -> int:
        if self._server_sock is not None:
            return int(self._server_sock.getsockname()[1])
        return self._port

    @property
    def udp_port(self) -> int:
        return self._udp_server.bound_port

    @property
    def udp_loss_pct(self) -> float:
        return self._udp_server.loss_pct

    @property
    def udp_server(self) -> UdpMediaServer:
        return self._udp_server

    @property
    def connected_peer(self) -> str:
        with self._client_lock:
            return self._client_addr

    @property
    def active_device_name(self) -> str:
        with self._client_lock:
            return self._client_device_name or self._client_addr

    def _open_tcp_socket(self, host: str, port: int) -> tuple[socket.socket, bool, str]:
        cleaned = host.strip()
        if cleaned.startswith("[") and cleaned.endswith("]"):
            cleaned = cleaned[1:-1]

        def _configure_common(s: socket.socket) -> None:
            if sys.platform == "win32":
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        if cleaned == "::":
            # On macOS (Darwin/XNU), SO_REUSEADDR lets an AF_INET6 dual-stack
            # wildcard socket ("::", IPV6_V6ONLY=0) co-bind a port already held
            # by an AF_INET wildcard listener ("0.0.0.0") without raising
            # EADDRINUSE, silently routing IPv4 traffic to the other process.
            # Probe IPv4 occupancy first (with SO_REUSEADDR so TIME_WAIT still passes).
            if sys.platform == "darwin" and port != 0:
                probe4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    _configure_common(probe4)
                    probe4.bind(("0.0.0.0", port))
                except OSError as probe_exc:
                    if getattr(probe_exc, "errno", None) in (48, 98, 10048, 10013):
                        raise
                finally:
                    probe4.close()
            try:
                sock6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
                _configure_common(sock6)
                sock6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                sock6.bind(("::", port))
                sock6.listen(8)
                sock6.settimeout(0.5)
                return sock6, True, "::"
            except OSError as exc:
                try:
                    sock6.close()
                except Exception:
                    pass
                if getattr(exc, "errno", None) in (48, 98, 10048, 10013):
                    raise
                sock4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                _configure_common(sock4)
                try:
                    sock4.bind(("0.0.0.0", port))
                    sock4.listen(8)
                    sock4.settimeout(0.5)
                except OSError:
                    sock4.close()
                    raise
                return sock4, False, "0.0.0.0"

        if ":" in cleaned:
            sock6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            _configure_common(sock6)
            try:
                sock6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            except OSError:
                pass
            try:
                sock6.bind((cleaned, port))
                sock6.listen(8)
                sock6.settimeout(0.5)
            except OSError:
                sock6.close()
                raise
            return sock6, False, cleaned

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _configure_common(sock)
        bind_h = cleaned or "0.0.0.0"
        try:
            sock.bind((bind_h, port))
            sock.listen(8)
            sock.settimeout(0.5)
        except OSError:
            sock.close()
            raise
        return sock, False, bind_h

    def start(self, port: int | None = None, *, host: str | None = None) -> int:
        if self._running:
            return self.bound_port
        if port is not None:
            self._port = port
        if host is not None:
            self._host = host

        sock, dual, effective_host = self._open_tcp_socket(self._host, self._port)
        self._server_sock = sock
        self._is_dual_stack = dual
        bound = int(sock.getsockname()[1])

        if self._enable_udp:
            try:
                self._udp_server.start(effective_host, bound)
                mux = UdpControlMux(
                    send_datagram=self._udp_server.send_raw_datagram,
                    on_accept=self._on_vc_udp_accept,
                )
                mux.start()
                self._vc_mux = mux
                self._udp_server.set_vc_handler(mux.handle_datagram)
            except OSError as exc:
                logger.warning("UDP media listener unavailable on port %d (%s); using TCP only", bound, exc)

        self._running = True
        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            name="vcam-tcp-accept",
            daemon=True,
        )
        self._accept_thread.start()
        return bound

    def stop(self) -> None:
        self._running = False
        self._is_dual_stack = False
        self._udp_server.set_vc_handler(None)
        if self._vc_mux is not None:
            self._vc_mux.stop()
            self._vc_mux = None
        self._udp_server.stop()
        self._close_active_client()
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
            self._accept_thread = None

    def send_control(self, command: ControlCommand) -> bool:
        frame = pack_frame(MsgType.CONTROL, command.to_bytes())
        return self._send_raw(frame)

    def notify_encryption_policy_changed(self) -> bool:
        """Push live encryption mode change to the currently connected phone when its active state differs."""
        if self._security is None:
            return False
        with self._client_lock:
            if self._client_chan is None or not self._client_peer_ip:
                return False
            effective_loopback = self._client_effective_loopback
            active_encrypted = bool(self._active_security_info.get("encrypted", False))
        plaintext_allowed = (not self._security.encryption_enabled) or (
            self._security.loopback_plaintext_allowed and effective_loopback
        )
        desired_encrypted = not plaintext_allowed
        if desired_encrypted == active_encrypted:
            return False
        return self.send_control(ControlCommand.set_encryption_mode(desired_encrypted))

    def _on_udp_video_frame(self, payload: bytes, rotation_deg: int, is_keyframe: bool) -> None:
        with self._rx_bytes_lock:
            self._rx_video_bytes += len(payload)
        if self._callbacks.on_video_frame:
            self._callbacks.on_video_frame(payload, rotation_deg, is_keyframe)

    def _on_udp_pli_request(self) -> None:
        self.send_control(ControlCommand.request_keyframe())

    def _send_raw(self, data: bytes) -> bool:
        with self._client_lock:
            chan = self._client_chan
        if chan is None:
            return False
        with self._send_lock:
            try:
                chan.sendall(data)
                return True
            except OSError as exc:
                logger.warning("Failed sending to client: %s", exc)
                return False

    def _close_active_client(self) -> None:
        with self._client_lock:
            chan = self._client_chan
            self._client_chan = None
            self._client_addr = ""
            self._client_peer_ip = ""
            self._client_effective_loopback = False
            self._client_device_name = ""
            self._active_security_info = {}
        if chan is not None:
            chan.close()

    def _promote_authenticated_client(
        self,
        chan: SocketChannel,
        peer: str,
        peer_ip: str,
        device_name: str,
        sec_info: dict[str, object],
        *,
        effective_loopback: bool | None = None,
    ) -> int:
        """Atomically promote a verified connection to the single active streaming slot."""
        with self._client_lock:
            old_chan = self._client_chan
            self._client_gen += 1
            gen = self._client_gen
            self._client_chan = chan
            self._client_addr = peer
            self._client_peer_ip = peer_ip
            self._client_effective_loopback = (
                is_loopback_ip(peer_ip) if effective_loopback is None else bool(effective_loopback)
            )
            self._client_device_name = device_name
            self._active_security_info = dict(sec_info)
        if old_chan is not None:
            old_chan.close()
        return gen

    def _accept_loop(self) -> None:
        while self._running and self._server_sock is not None:
            try:
                client_sock, addr = self._server_sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break

            peer_ip = normalize_peer_ip(addr[0])
            peer = format_host_port(peer_ip, addr[1])
            try:
                client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                client_sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                client_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
                client_sock.settimeout(1.0)
            except OSError:
                pass

            if self._security is None:
                # Legacy unauthenticated path (explicitly opted into by unit tests without SecurityManager)
                chan = PlainSocketChannel(client_sock)
                gen = self._promote_authenticated_client(
                    chan,
                    peer,
                    peer_ip,
                    peer,
                    {"encrypted": False, "mode": "legacy_plain", "tls_version": "", "media_cipher": "plain"},
                )
                reader = threading.Thread(
                    target=self._client_loop,
                    args=(chan, peer, peer_ip, gen, None, None),
                    name=f"vcam-client-{gen}",
                    daemon=True,
                )
                reader.start()
                continue

            # Pre-Auth Quarantine: bound concurrent handshakes so floods never exhaust threads or kick active peer
            if not self._pre_auth_sem.acquire(blocking=False):
                self._pre_auth_rejected_count += 1
                try:
                    client_sock.close()
                except OSError:
                    pass
                continue

            self._pre_auth_seq += 1
            seq = self._pre_auth_seq
            t = threading.Thread(
                target=self._pre_auth_worker,
                args=(client_sock, peer, peer_ip),
                name=f"vcam-preauth-{seq}",
                daemon=True,
            )
            t.start()

    def _on_vc_udp_accept(self, vc_sock: UdpReliableSocket, addr: tuple) -> bool:
        """Accept a cookie-verified `VC` UDP control connection into the exact same quarantine/auth flow."""
        if not self._running:
            return False
        peer_ip = normalize_peer_ip(addr[0])
        peer = format_host_port(peer_ip, addr[1])
        if self._security is None:
            vc_sock.promote_post_auth()
            chan = PlainSocketChannel(vc_sock)  # type: ignore[arg-type]
            gen = self._promote_authenticated_client(
                chan,
                peer,
                peer_ip,
                peer,
                {
                    "encrypted": False,
                    "mode": "legacy_plain",
                    "tls_version": "",
                    "media_cipher": "plain",
                    "control_transport": "udp_vc",
                },
            )
            reader = threading.Thread(
                target=self._client_loop,
                args=(chan, peer, peer_ip, gen, None, None),
                name=f"vcam-vc-client-{gen}",
                daemon=True,
            )
            reader.start()
            return True

        if not self._pre_auth_sem.acquire(blocking=False):
            self._pre_auth_rejected_count += 1
            return False

        self._pre_auth_seq += 1
        seq = self._pre_auth_seq
        t = threading.Thread(
            target=self._pre_auth_worker,
            args=(vc_sock, peer, peer_ip),
            kwargs={"transport_kind": "udp_vc"},
            name=f"vcam-vc-preauth-{seq}",
            daemon=True,
        )
        t.start()
        return True

    # ------------------------------------------------------------------ Pre-Auth Quarantine
    def _read_single_pre_auth_packet(
        self,
        chan: SocketChannel,
        parser: FrameParser,
        deadline: float,
    ) -> Packet | None:
        while self._running and time.monotonic() < deadline:
            remaining = max(0.05, min(0.5, deadline - time.monotonic()))
            chan.settimeout(remaining)
            try:
                chunk = chan.recv(16384)
            except TimeoutError:
                continue
            except OSError:
                return None
            if not chunk:
                return None
            pkts = parser.feed(chunk)
            if pkts:
                return pkts[0]
        return None

    def _send_auth_result(self, chan: SocketChannel, body: dict[str, object]) -> None:
        payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
        chan.sendall(pack_frame(MsgType.AUTH_RESULT, payload))

    def _pre_auth_worker(
        self,
        sock: socket.socket | UdpReliableSocket,
        peer: str,
        peer_ip: str,
        *,
        transport_kind: str = "tcp",
    ) -> None:
        sec = self._security
        assert sec is not None
        chan: SocketChannel | None = None
        promoted = False
        try:
            sock.settimeout(PRE_AUTH_HANDSHAKE_TIMEOUT_SEC)
            first = sock.recv(16384)
            if not first:
                return

            # Detect TLS ClientHello (0x16 0x03 ...) vs plaintext attempt
            is_tls_hello = len(first) >= 2 and first[0] == 0x16 and first[1] == 0x03
            if not is_tls_hello:
                if not sec.is_plaintext_allowed_for_ip(peer_ip):
                    self._pre_auth_rejected_count += 1
                    logger.warning("Rejected unencrypted connection from %s (encryption is active)", peer)
                    try:
                        sock.settimeout(0.3)
                        sock.sendall(
                            pack_frame(
                                MsgType.AUTH_RESULT,
                                b'{"status":"encryption_required","encrypted":true}',
                            )
                        )
                    except OSError:
                        pass
                    return
                # Temporary plaintext mode explicitly allowed by user (loopback-only or global)
                chan = PlainSocketChannel(sock, initial_bytes=first)
                chan.settimeout(1.0)
                sec_info: dict[str, object] = {
                    "encrypted": False,
                    "mode": "loopback_plain" if sec.encryption_enabled else "global_plain",
                    "tls_version": "",
                    "tls_cipher": "",
                    "media_cipher": "plain",
                    "auth_mode": "plaintext",
                    "control_transport": transport_kind,
                }
                if isinstance(sock, UdpReliableSocket):
                    sock.promote_post_auth()
                gen = self._promote_authenticated_client(chan, peer, peer_ip, peer, sec_info)
                promoted = True
                self._pre_auth_sem.release()
                self._client_loop(chan, peer, peer_ip, gen, sec_info, None)
                return

            # Drive TLS 1.3 mTLS handshake via Rust `rustls` engine
            tls_sess = sec.new_tls_session()
            initial_plain = bytearray()
            deadline = time.monotonic() + PRE_AUTH_HANDSHAKE_TIMEOUT_SEC
            try:
                p0 = tls_sess.feed_ciphertext(first)
                if p0:
                    initial_plain.extend(p0)
                while self._running and time.monotonic() < deadline:
                    out = tls_sess.drain_ciphertext()
                    if out:
                        sock.sendall(out)
                    if not tls_sess.is_handshaking:
                        break
                    sock.settimeout(max(0.1, min(1.0, deadline - time.monotonic())))
                    chunk = sock.recv(16384)
                    if not chunk:
                        return
                    p = tls_sess.feed_ciphertext(chunk)
                    if p:
                        initial_plain.extend(p)
                if tls_sess.is_handshaking:
                    self._pre_auth_rejected_count += 1
                    return
                out_fin = tls_sess.drain_ciphertext()
                if out_fin:
                    sock.sendall(out_fin)
            except Exception as exc:
                self._pre_auth_rejected_count += 1
                logger.info("TLS 1.3 mTLS handshake failed from %s: %s", peer, exc)
                return

            chan = RustTlsSocketChannel(sock, tls_sess, bytes(initial_plain))
            _spki_raw, client_short_fp, client_spki_hex = tls_sess.peer_spki_sha256()
            ekm_auth = bytes(tls_sess.export_auth_ekm())
            sas_code = str(tls_sess.export_sas_code())
            tls_version = str(tls_sess.protocol_version)
            tls_cipher = str(tls_sess.cipher_suite)

            # Bounded pre-auth parser (16 KiB safety cap)
            pre_parser = FrameParser(max_payload_size=MAX_PRE_AUTH_PAYLOAD)
            auth_deadline = time.monotonic() + PRE_AUTH_HANDSHAKE_TIMEOUT_SEC
            pkt = self._read_single_pre_auth_packet(chan, pre_parser, auth_deadline)
            if pkt is None or pkt.msg_type != MsgType.AUTH_HELLO:
                self._pre_auth_rejected_count += 1
                return

            try:
                hello_obj = json.loads(pkt.payload.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._pre_auth_rejected_count += 1
                return

            mode = str(hello_obj.get("mode", "approve")).strip().lower()
            device_name = str(hello_obj.get("device", "Android")).strip() or "Android"
            client_hw_aes = bool(hello_obj.get("hw_aes", False))
            dialed_port = int(hello_obj.get("dialed_port", 0) or 0)
            # If a local transparent KCP/QUIC/FRP proxy rewrote TCP peer_ip to 127.0.0.1 while
            # the phone actually dialed a remote tunnel/LAN host, client_target_loopback is False.
            raw_loop_flag = hello_obj.get("client_target_loopback", None)
            effective_loopback_peer = (
                is_loopback_ip(peer_ip)
                and (True if raw_loop_flag is None else bool(raw_loop_flag))
            )
            proxied_loopback = is_loopback_ip(peer_ip) and (raw_loop_flag is False)
            trusted_persisted = False
            resolved_auth_mode = mode

            # If Desktop explicitly enabled temporary plaintext for this peer IP, notify the client
            # inside the authenticated TLS 1.3 channel so it can safely sync without MITM spoofing.
            plaintext_allowed_for_session = (
                (not sec.encryption_enabled)
                or (sec.loopback_plaintext_allowed and effective_loopback_peer)
            )
            if plaintext_allowed_for_session:
                scope = "global" if not sec.encryption_enabled else "loopback"
                self._send_auth_result(
                    chan,
                    {"status": "sync_plaintext", "encrypted": False, "scope": scope},
                )
                return

            # Path 1: Already-trusted mTLS client fingerprint always passes regardless of code expiry
            if sec.is_trusted_client(client_spki_hex):
                sec.touch_trusted_client(client_spki_hex, device_name)
                trusted_persisted = True
                resolved_auth_mode = "trusted"
            elif mode == "trusted":
                self._pre_auth_rejected_count += 1
                self._send_auth_result(chan, {"status": "rejected", "reason": "device_not_trusted"})
                return
            elif mode == "qr":
                qr_tok = str(hello_obj.get("qr_token", "")).strip()
                outcome, rem = sec.verify_qr_token(qr_tok, consume_on_success=True)
                if outcome == "accepted":
                    sec.trust_client(client_spki_hex, device_name)
                    trusted_persisted = True
                    resolved_auth_mode = "qr"
                elif outcome in ("expired", "invalidated"):
                    self._pre_auth_rejected_count += 1
                    self._send_auth_result(chan, {"status": "code_expired", "reason": outcome})
                    return
                else:
                    self._pre_auth_rejected_count += 1
                    self._send_auth_result(
                        chan,
                        {"status": "rejected", "reason": "invalid_qr_token", "remaining_attempts": rem},
                    )
                    return
            elif mode == "code_spake2":
                active_code = sec.active_pairing_code()
                if not active_code:
                    self._pre_auth_rejected_count += 1
                    self._send_auth_result(chan, {"status": "code_expired", "reason": "no_active_code"})
                    return
                pa_b64 = str(hello_obj.get("pa", "")).strip()
                if not pa_b64:
                    self._pre_auth_rejected_count += 1
                    self._send_auth_result(chan, {"status": "rejected", "reason": "missing_spake2_pa"})
                    return
                rc = get_rust_core()
                try:
                    pa_bytes = b64url_decode(pa_b64)
                    spake_srv = rc.RustSpake2Server(active_code.encode("utf-8"), ekm_auth)
                    pb_bytes = bytes(spake_srv.public_message())
                    cb_bytes = bytes(spake_srv.receive_client_share(pa_bytes))
                except Exception:
                    outcome, rem = sec.record_spake2_result(False, consume_on_success=True)
                    self._pre_auth_rejected_count += 1
                    st = "code_expired" if outcome in ("invalidated", "expired") else "rejected"
                    self._send_auth_result(chan, {"status": st, "reason": "invalid_spake2_share", "remaining_attempts": rem})
                    return

                step_payload = json.dumps(
                    {"pb": b64url_encode(pb_bytes), "cb": b64url_encode(cb_bytes)},
                    separators=(",", ":"),
                ).encode("utf-8")
                chan.sendall(pack_frame(MsgType.AUTH_STEP, step_payload))

                step_pkt = self._read_single_pre_auth_packet(
                    chan,
                    pre_parser,
                    time.monotonic() + PRE_AUTH_HANDSHAKE_TIMEOUT_SEC,
                )
                matched = False
                if step_pkt is not None and step_pkt.msg_type == MsgType.AUTH_STEP:
                    try:
                        step_obj = json.loads(step_pkt.payload.decode("utf-8"))
                        ca_bytes = b64url_decode(str(step_obj.get("ca", "")))
                        _ = spake_srv.verify_client_confirm(ca_bytes)
                        matched = True
                    except Exception:
                        matched = False
                outcome, rem = sec.record_spake2_result(matched, consume_on_success=True)
                if outcome == "accepted":
                    sec.trust_client(client_spki_hex, device_name)
                    trusted_persisted = True
                    resolved_auth_mode = "code_spake2"
                elif outcome in ("invalidated", "expired"):
                    self._pre_auth_rejected_count += 1
                    self._send_auth_result(chan, {"status": "code_expired", "reason": outcome})
                    return
                else:
                    self._pre_auth_rejected_count += 1
                    self._send_auth_result(
                        chan,
                        {"status": "rejected", "reason": "invalid_code", "remaining_attempts": rem},
                    )
                    return
            elif mode == "approve":
                will_replace = self.active_device_name if self.connected_peer else ""
                display_peer_ip = f"{peer_ip} (proxy)" if proxied_loopback else peer_ip
                req = sec.create_pending_approval(
                    device_name=device_name,
                    peer_ip=display_peer_ip,
                    client_spki_hex=client_spki_hex,
                    client_short_fp=client_short_fp,
                    sas_code=sas_code,
                    will_replace_device=will_replace,
                )
                try:
                    self._send_auth_result(
                        chan,
                        {"status": "pending_approval", "sas": sas_code, "request_id": req.request_id},
                    )
                    wait_end = time.monotonic() + self._approval_timeout
                    decision = ""
                    while self._running and time.monotonic() < wait_end:
                        decision = req.wait(timeout=0.25)
                        if decision:
                            break
                finally:
                    sec.finish_pending_approval(req.request_id)

                if decision == "trust":
                    sec.trust_client(client_spki_hex, device_name)
                    trusted_persisted = True
                    resolved_auth_mode = "approve_trust"
                elif decision == "once":
                    trusted_persisted = False
                    resolved_auth_mode = "approve_once"
                else:
                    self._pre_auth_rejected_count += 1
                    try:
                        self._send_auth_result(
                            chan,
                            {"status": "rejected", "reason": "denied" if decision == "reject" else "approval_timeout"},
                        )
                    except OSError:
                        pass
                    return
            else:
                self._pre_auth_rejected_count += 1
                self._send_auth_result(chan, {"status": "rejected", "reason": "unsupported_auth_mode"})
                return

            # Authorization SUCCEEDED! Derive VU2 media keys from TLS 1.3 EKM_MEDIA & atomically promote session
            session_id, server_salt = new_random_session_material()
            media_cipher = sec.negotiate_media_cipher(client_hw_aes)
            cipher_id = 0 if media_cipher == "aes128gcm" else 1
            ekm_media44 = bytes(tls_sess.export_media_key_material(session_id, cipher_id, server_salt))

            udp_port = 0
            if self._udp_server.is_running and self._udp_server.bound_port > 0:
                if self._external_udp_port is not None:
                    udp_port = self._external_udp_port
                elif transport_kind == "udp_vc":
                    # Control already arrived via UDP on this exact port (or UDP port-forward)
                    udp_port = dialed_port if 1 <= dialed_port <= 65535 else self._udp_server.bound_port
                elif dialed_port <= 0 or dialed_port == self.bound_port:
                    udp_port = self._udp_server.bound_port
                else:
                    # Port-forwarded TCP tunnel (e.g., FRP 23456 -> local 9000): stay cleanly on encrypted TLS-TCP
                    udp_port = 0

            sec_info = {
                "encrypted": True,
                "mode": "tls13_mtls",
                "auth_mode": resolved_auth_mode,
                "control_transport": transport_kind,
                "tls_version": tls_version,
                "tls_cipher": tls_cipher,
                "media_cipher": media_cipher,
                "hw_aes_server": sec.has_hardware_aes,
                "hw_aes_client": client_hw_aes,
                "sas": sas_code,
                "client_short_fp": client_short_fp,
                "client_spki_hex": client_spki_hex,
                "trusted_persisted": trusted_persisted,
            }
            vu2_cfg = (session_id, media_cipher, ekm_media44)

            if isinstance(sock, UdpReliableSocket):
                sock.promote_post_auth()
            chan.settimeout(1.0)
            gen = self._promote_authenticated_client(
                chan,
                peer,
                peer_ip,
                device_name,
                sec_info,
                effective_loopback=effective_loopback_peer,
            )
            if udp_port > 0:
                self._udp_server.set_vu2_session(session_id, media_cipher, ekm_media44, peer_ip=peer_ip)
            else:
                self._udp_server.clear_session()

            self._send_auth_result(
                chan,
                {
                    "status": "ok",
                    "session_id": str(session_id),
                    "media_cipher": media_cipher,
                    "server_salt": b64url_encode(server_salt),
                    "udp_port": udp_port,
                    "max_frag_payload": DEFAULT_MAX_FRAG_PAYLOAD,
                    "tls_version": tls_version,
                    "tls_cipher": tls_cipher,
                    "hw_aes": sec.has_hardware_aes,
                    "trusted_persisted": trusted_persisted,
                },
            )
            promoted = True
            self._pre_auth_sem.release()
            self._client_loop(chan, peer, peer_ip, gen, sec_info, vu2_cfg)
        except OSError:
            pass
        except Exception as exc:
            logger.debug("Pre-auth worker error (%s): %s", peer, exc)
        finally:
            if not promoted:
                self._pre_auth_sem.release()
                if chan is not None:
                    chan.close()
                else:
                    try:
                        sock.close()
                    except OSError:
                        pass

    def _client_loop(
        self,
        chan: SocketChannel,
        peer: str,
        peer_ip: str,
        gen: int,
        sec_info: dict[str, object] | None,
        vu2_cfg: tuple[int, str, bytes] | None,
    ) -> None:
        parser = FrameParser()
        last_activity = time.monotonic()

        # Legacy plaintext UDP announcement (encrypted v2 announces VU2 via AUTH_RESULT)
        if vu2_cfg is None and self._udp_server.is_running and self._udp_server.bound_port > 0:
            session_id = random.randint(1, 0xFFFE)
            udp_token = random.randint(1, 0xFFFFFFFE)
            self._udp_server.set_session(session_id, peer_ip=peer_ip, probe_token=udp_token)
            self.send_control(ControlCommand.udp_ready(self._udp_server.bound_port, session_id, udp_token=udp_token))

        if sec_info is not None and self._callbacks.on_security_changed:
            self._callbacks.on_security_changed(dict(sec_info))
        if self._callbacks.on_connected:
            self._callbacks.on_connected(peer)

        try:
            while self._running:
                try:
                    chunk = chan.recv(65536)
                except TimeoutError:
                    if time.monotonic() - last_activity > self._heartbeat_timeout:
                        logger.info("Client %s timed out", peer)
                        break
                    continue
                except OSError:
                    break

                if not chunk:
                    break

                last_activity = time.monotonic()
                for pkt in parser.feed(chunk):
                    self._handle_packet(pkt)
        finally:
            chan.close()

            is_current = False
            with self._client_lock:
                if self._client_gen == gen:
                    self._client_chan = None
                    self._client_addr = ""
                    self._client_peer_ip = ""
                    self._client_device_name = ""
                    self._active_security_info = {}
                    is_current = True

            if is_current:
                self._udp_server.clear_session()
                if self._callbacks.on_security_changed:
                    self._callbacks.on_security_changed({})
                if self._callbacks.on_disconnected:
                    self._callbacks.on_disconnected(peer)

    def _handle_packet(self, pkt: Packet) -> None:
        if pkt.msg_type == MsgType.HELLO:
            try:
                msg = HelloMessage.from_bytes(pkt.payload)
                with self._client_lock:
                    if msg.device:
                        self._client_device_name = msg.device
                if self._callbacks.on_hello:
                    self._callbacks.on_hello(msg)
            except (ValueError, UnicodeDecodeError) as exc:
                if self._callbacks.on_error:
                    self._callbacks.on_error(f"Invalid HELLO packet: {exc}")
        elif pkt.msg_type == MsgType.VIDEO_CONFIG:
            if self._callbacks.on_video_config:
                self._callbacks.on_video_config(pkt.payload)
        elif pkt.msg_type == MsgType.VIDEO_FRAME:
            with self._rx_bytes_lock:
                self._rx_video_bytes += len(pkt.payload)
            if self._callbacks.on_video_frame:
                self._callbacks.on_video_frame(pkt.payload, pkt.rotation_deg, pkt.is_keyframe)
        elif pkt.msg_type == MsgType.HEARTBEAT:
            rx_fps = float(self._rx_fps_provider()) if self._rx_fps_provider else 0.0
            self._send_raw(pack_heartbeat_echo(pkt.payload, rx_loss_pct=self.udp_loss_pct, rx_fps=rx_fps))
        elif pkt.msg_type == MsgType.STATUS:
            try:
                status = StatusMessage.from_bytes(pkt.payload)
                if status.rtt_ms > 0:
                    self._udp_server.update_rtt_ms(status.rtt_ms)
                if self._callbacks.on_status:
                    self._callbacks.on_status(status)
            except (ValueError, UnicodeDecodeError):
                pass
