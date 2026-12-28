"""VCAM v2 Desktop Security Manager, TLS 1.3 mTLS Socket Channel, and Paired Device Store.

Security guarantees:
- Encryption is ALWAYS ON by default on every app start / restart.
- Ephemeral plaintext toggles (loopback-only or global) are strictly memory-only and NEVER
  persisted to disk, so exiting or restarting automatically restores encrypted mode.
- Pairing codes and QR tokens are inactive by default, expire automatically after TTL (300s),
  and permanently invalidate on 5 failures (zero IP banning, zero auto-rotation; manual refresh).
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import sys
import threading
import time
import uuid

from vcam_desktop.config import get_config_path
from vcam_desktop.protocol.messages import build_connect_uri
from vcam_desktop.rust_bridge import get_rust_core

logger = logging.getLogger(__name__)

DEFAULT_PAIRING_TTL_SEC = 300.0
DEFAULT_PAIRING_MAX_FAILURES = 5
MAX_PRE_AUTH_CONCURRENT = 3
MAX_PRE_AUTH_PAYLOAD = 16 * 1024  # 16 KiB cap before auth succeeds
PRE_AUTH_HANDSHAKE_TIMEOUT_SEC = 10.0  # Accommodates WAN / tunnel cold hole-punch RTT spikes
APPROVAL_WAIT_TIMEOUT_SEC = 30.0


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    cleaned = text.strip()
    pad = "=" * ((4 - (len(cleaned) % 4)) % 4)
    return base64.urlsafe_b64decode((cleaned + pad).encode("ascii"))


def _chmod_owner_only(path: Path) -> None:
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def is_loopback_ip(ip: str) -> bool:
    cleaned = ip.strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if cleaned.startswith("::ffff:"):
        cleaned = cleaned[7:]
    return cleaned == "127.0.0.1" or cleaned == "::1" or cleaned.startswith("127.")


@dataclass(slots=True)
class PairedDevice:
    client_spki_hex: str
    device_name: str
    added_at: float
    last_seen_at: float

    @property
    def short_fp(self) -> str:
        raw = bytes.fromhex(self.client_spki_hex[:32])
        return b64url_encode(raw)

    def to_dict(self) -> dict[str, object]:
        return {
            "client_spki_hex": self.client_spki_hex,
            "device_name": self.device_name,
            "added_at": self.added_at,
            "last_seen_at": self.last_seen_at,
        }

    @classmethod
    def from_dict(cls, obj: dict[str, object]) -> PairedDevice | None:
        fp = str(obj.get("client_spki_hex", "")).strip().lower()
        if len(fp) != 64 or any(c not in "0123456789abcdef" for c in fp):
            return None
        name = str(obj.get("device_name", "Android")).strip() or "Android"
        now = time.time()
        return cls(
            client_spki_hex=fp,
            device_name=name,
            added_at=float(obj.get("added_at", now)),
            last_seen_at=float(obj.get("last_seen_at", now)),
        )


@dataclass
class PendingApproval:
    request_id: str
    device_name: str
    peer_ip: str
    client_spki_hex: str
    client_short_fp: str
    sas_code: str
    will_replace_device: str = ""
    created_at: float = field(default_factory=time.monotonic)
    _event: threading.Event = field(default_factory=threading.Event, repr=False)
    _decision: str = field(default="", repr=False)

    def resolve(self, decision: str) -> None:
        if decision not in ("once", "trust", "reject"):
            decision = "reject"
        self._decision = decision
        self._event.set()

    @property
    def decision(self) -> str:
        return self._decision

    def wait(self, timeout: float) -> str:
        self._event.wait(timeout=timeout)
        return self._decision


class SocketChannel:
    """Uniform byte stream interface abstracting plain TCP and Rust TLS 1.3 mTLS channels."""

    is_encrypted: bool = False
    tls_version: str = ""
    tls_cipher: str = ""

    def recv(self, max_bytes: int = 65536) -> bytes:
        raise NotImplementedError

    def sendall(self, data: bytes) -> None:
        raise NotImplementedError

    def settimeout(self, timeout: float | None) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class PlainSocketChannel(SocketChannel):
    """Plaintext TCP socket wrapper (used only when user explicitly enables temporary plaintext)."""

    is_encrypted = False

    def __init__(self, sock: socket.socket, initial_bytes: bytes = b"") -> None:
        self._sock = sock
        self._initial = bytearray(initial_bytes)
        self._send_lock = threading.Lock()

    def recv(self, max_bytes: int = 65536) -> bytes:
        if self._initial:
            take = bytes(self._initial[:max_bytes])
            del self._initial[: len(take)]
            return take
        return self._sock.recv(max_bytes)

    def sendall(self, data: bytes) -> None:
        with self._send_lock:
            self._sock.sendall(data)

    def settimeout(self, timeout: float | None) -> None:
        self._sock.settimeout(timeout)

    def close(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass


class RustTlsSocketChannel(SocketChannel):
    """GIL-free Rust `rustls` TLS 1.3 mTLS session driven over a Python TCP socket."""

    is_encrypted = True

    def __init__(self, sock: socket.socket, tls_session: object, initial_plaintext: bytes = b"") -> None:
        self._sock = sock
        self._tls = tls_session
        self._plain_buf = bytearray(initial_plaintext)
        self._io_lock = threading.Lock()
        self.tls_version = str(getattr(tls_session, "protocol_version", "TLSv1_3"))
        self.tls_cipher = str(getattr(tls_session, "cipher_suite", ""))

    @property
    def tls_session(self) -> object:
        return self._tls

    def recv(self, max_bytes: int = 65536) -> bytes:
        if self._plain_buf:
            take = bytes(self._plain_buf[:max_bytes])
            del self._plain_buf[: len(take)]
            return take

        while True:
            raw = self._sock.recv(65536)
            if not raw:
                return b""
            try:
                plain = self._tls.feed_ciphertext(raw)
                # Flush any TLS control replies (e.g., KeyUpdate / NewSessionTicket acks)
                out = self._tls.drain_ciphertext()
            except Exception as exc:
                raise OSError(f"TLS decrypt error: {exc}") from exc
            if out:
                with self._io_lock:
                    self._sock.sendall(out)
            if plain:
                if len(plain) <= max_bytes:
                    return bytes(plain)
                self._plain_buf.extend(plain[max_bytes:])
                return bytes(plain[:max_bytes])

    def sendall(self, data: bytes) -> None:
        if not data:
            return
        with self._io_lock:
            try:
                self._tls.write_plaintext(data)
                out = self._tls.drain_ciphertext()
            except Exception as exc:
                raise OSError(f"TLS encrypt error: {exc}") from exc
            if out:
                self._sock.sendall(out)

    def settimeout(self, timeout: float | None) -> None:
        self._sock.settimeout(timeout)

    def close(self) -> None:
        with self._io_lock:
            try:
                if hasattr(self._tls, "send_close_notify"):
                    self._tls.send_close_notify()
                    out = self._tls.drain_ciphertext()
                    if out:
                        self._sock.sendall(out)
            except Exception:
                pass
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass


class SecurityManager:
    """Central Desktop security coordinator: identity cert, mTLS engine, pairing codes,
    trusted devices DB, click-to-approve queue, and ephemeral encryption policy."""

    def __init__(
        self,
        *,
        identity_dir: Path | None = None,
        pairing_ttl_sec: float = DEFAULT_PAIRING_TTL_SEC,
        pairing_max_failures: int = DEFAULT_PAIRING_MAX_FAILURES,
        on_approval_requested: Callable[[PendingApproval], None] | None = None,
        on_pairing_state_changed: Callable[[], None] | None = None,
    ) -> None:
        rc = get_rust_core()
        if rc is None or not hasattr(rc, "RustTlsServerEngine"):
            raise RuntimeError("vcam_core security bindings are required for SecurityManager")
        self._rc = rc
        self._lock = threading.RLock()
        self._identity_dir = identity_dir or (get_config_path().parent / "identity")
        self._on_approval_requested = on_approval_requested
        self._on_pairing_state_changed = on_pairing_state_changed

        # Ephemeral policy (NEVER persisted to config.json; resets to encrypted ON every launch!)
        self._encryption_enabled: bool = True
        self._loopback_plaintext_allowed: bool = False

        self._cert_der, self._key_der, self._spki_sha256, self._short_fp, self._hex_fp = (
            self._load_or_create_identity()
        )
        self._tls_engine = rc.RustTlsServerEngine(self._cert_der, self._key_der)
        self._pairing_mgr = rc.RustPairingCodeManager(float(pairing_ttl_sec), int(pairing_max_failures))
        self._paired: dict[str, PairedDevice] = {}
        self._load_paired_devices()
        self._pending_approvals: dict[str, PendingApproval] = {}

    @property
    def identity_dir(self) -> Path:
        return self._identity_dir

    @property
    def cert_der(self) -> bytes:
        return self._cert_der

    @property
    def server_spki_sha256(self) -> bytes:
        return self._spki_sha256

    @property
    def server_short_fingerprint(self) -> str:
        return self._short_fp

    @property
    def server_hex_fingerprint(self) -> str:
        return self._hex_fp

    @property
    def has_hardware_aes(self) -> bool:
        return bool(self._rc.rust_has_hardware_aes())

    def set_approval_callback(self, cb: Callable[[PendingApproval], None] | None) -> None:
        self._on_approval_requested = cb

    def set_pairing_state_callback(self, cb: Callable[[], None] | None) -> None:
        self._on_pairing_state_changed = cb

    # ------------------------------------------------------------------ Ephemeral Encryption Policy
    @property
    def encryption_enabled(self) -> bool:
        with self._lock:
            return self._encryption_enabled

    @property
    def loopback_plaintext_allowed(self) -> bool:
        with self._lock:
            return self._loopback_plaintext_allowed

    def set_encryption_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._encryption_enabled = bool(enabled)

    def set_loopback_plaintext_allowed(self, allowed: bool) -> None:
        with self._lock:
            self._loopback_plaintext_allowed = bool(allowed)

    def reset_ephemeral_policy(self) -> None:
        """Restore default encrypted mode (called on app restart or explicit reset)."""
        with self._lock:
            self._encryption_enabled = True
            self._loopback_plaintext_allowed = False

    def is_plaintext_allowed_for_ip(self, peer_ip: str) -> bool:
        with self._lock:
            if not self._encryption_enabled:
                return True
            if self._loopback_plaintext_allowed and is_loopback_ip(peer_ip):
                return True
            return False

    # ------------------------------------------------------------------ Identity & TLS Engine
    def _load_or_create_identity(self) -> tuple[bytes, bytes, bytes, str, str]:
        cert_path = self._identity_dir / "server_cert.der"
        key_path = self._identity_dir / "server_key.pk8"
        if cert_path.is_file() and key_path.is_file():
            try:
                cert_der = cert_path.read_bytes()
                key_der = key_path.read_bytes()
                spki, short_fp, hex_fp = self._rc.rust_extract_spki_sha256(cert_der)
                # Verify cert + key pair loads cleanly into rustls
                _ = self._rc.RustTlsServerEngine(cert_der, key_der)
                return cert_der, key_der, bytes(spki), str(short_fp), str(hex_fp)
            except Exception as exc:
                logger.warning("Regenerating desktop identity certificate after load error: %s", exc)

        cert_der, key_der, spki, short_fp, hex_fp = self._rc.rust_generate_identity_cert(
            "FrameVCam Desktop", False
        )
        try:
            self._identity_dir.mkdir(parents=True, exist_ok=True)
            key_path.write_bytes(bytes(key_der))
            _chmod_owner_only(key_path)
            cert_path.write_bytes(bytes(cert_der))
        except OSError as exc:
            logger.warning("Could not persist desktop identity certificate: %s", exc)
        return bytes(cert_der), bytes(key_der), bytes(spki), str(short_fp), str(hex_fp)

    def new_tls_session(self) -> object:
        return self._tls_engine.new_session()

    def negotiate_media_cipher(self, client_hw_aes: bool) -> str:
        return str(self._rc.rust_negotiate_media_cipher(self.has_hardware_aes, bool(client_hw_aes)))

    # ------------------------------------------------------------------ Pairing Code Lifecycle
    def generate_pairing_code(self, now_sec: float | None = None) -> tuple[str, str]:
        ts = time.monotonic() if now_sec is None else float(now_sec)
        with self._lock:
            code, tok = self._pairing_mgr.generate(ts)
        if self._on_pairing_state_changed:
            try:
                self._on_pairing_state_changed()
            except Exception:
                pass
        return str(code), str(tok)

    def revoke_pairing_code(self) -> None:
        with self._lock:
            self._pairing_mgr.revoke()
        if self._on_pairing_state_changed:
            try:
                self._on_pairing_state_changed()
            except Exception:
                pass

    def pairing_code_status(self, now_sec: float | None = None) -> dict[str, object]:
        ts = time.monotonic() if now_sec is None else float(now_sec)
        with self._lock:
            return dict(self._pairing_mgr.status(ts))

    def active_pairing_code(self, now_sec: float | None = None) -> str | None:
        ts = time.monotonic() if now_sec is None else float(now_sec)
        with self._lock:
            val = self._pairing_mgr.active_code(ts)
            return str(val) if val is not None else None

    def verify_qr_token(
        self,
        candidate: str,
        *,
        now_sec: float | None = None,
        consume_on_success: bool = True,
    ) -> tuple[str, int]:
        ts = time.monotonic() if now_sec is None else float(now_sec)
        with self._lock:
            outcome, rem = self._pairing_mgr.verify_qr_token(candidate, ts, consume_on_success)
        if self._on_pairing_state_changed:
            try:
                self._on_pairing_state_changed()
            except Exception:
                pass
        return str(outcome), int(rem)

    def record_spake2_result(
        self,
        matched: bool,
        *,
        now_sec: float | None = None,
        consume_on_success: bool = True,
    ) -> tuple[str, int]:
        ts = time.monotonic() if now_sec is None else float(now_sec)
        with self._lock:
            outcome, rem = self._pairing_mgr.record_code_result(matched, ts, consume_on_success)
        if self._on_pairing_state_changed:
            try:
                self._on_pairing_state_changed()
            except Exception:
                pass
        return str(outcome), int(rem)

    def build_v2_connect_uri(self, host: str, port: int, *, ensure_active_token: bool = False) -> str:
        if self.is_plaintext_allowed_for_ip(host):
            return build_connect_uri(host, port, version=2, encrypted=False)
        st = self.pairing_code_status()
        tok = str(st.get("qr_token", "")) if st.get("state") == "active" else ""
        if not tok and ensure_active_token:
            _, tok = self.generate_pairing_code()
        return build_connect_uri(
            host,
            port,
            version=2,
            fingerprint=self._short_fp,
            token=tok,
            encrypted=True,
        )

    # ------------------------------------------------------------------ Paired Trusted Devices
    def _paired_path(self) -> Path:
        return self._identity_dir / "paired_devices.json"

    def _load_paired_devices(self) -> None:
        path = self._paired_path()
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict):
                        dev = PairedDevice.from_dict(item)
                        if dev is not None:
                            self._paired[dev.client_spki_hex] = dev
        except (OSError, ValueError, TypeError):
            pass

    def _save_paired_devices_locked(self) -> None:
        try:
            self._identity_dir.mkdir(parents=True, exist_ok=True)
            path = self._paired_path()
            payload = [d.to_dict() for d in self._paired.values()]
            path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            _chmod_owner_only(path)
        except OSError as exc:
            logger.warning("Failed saving paired_devices.json: %s", exc)

    def is_trusted_client(self, client_spki_hex: str) -> bool:
        norm = client_spki_hex.strip().lower()
        with self._lock:
            return norm in self._paired

    def touch_trusted_client(self, client_spki_hex: str, device_name: str = "") -> None:
        norm = client_spki_hex.strip().lower()
        with self._lock:
            dev = self._paired.get(norm)
            if dev is not None:
                dev.last_seen_at = time.time()
                if device_name.strip():
                    dev.device_name = device_name.strip()
                self._save_paired_devices_locked()

    def trust_client(self, client_spki_hex: str, device_name: str) -> PairedDevice:
        norm = client_spki_hex.strip().lower()
        now = time.time()
        with self._lock:
            existing = self._paired.get(norm)
            dev = PairedDevice(
                client_spki_hex=norm,
                device_name=device_name.strip() or (existing.device_name if existing else "Android"),
                added_at=existing.added_at if existing else now,
                last_seen_at=now,
            )
            self._paired[norm] = dev
            self._save_paired_devices_locked()
            return dev

    def revoke_client(self, client_spki_hex: str) -> bool:
        norm = client_spki_hex.strip().lower()
        with self._lock:
            removed = self._paired.pop(norm, None) is not None
            if removed:
                self._save_paired_devices_locked()
            return removed

    def clear_trusted_clients(self) -> None:
        with self._lock:
            self._paired.clear()
            self._save_paired_devices_locked()

    def list_trusted_clients(self) -> list[PairedDevice]:
        with self._lock:
            return list(self._paired.values())

    # ------------------------------------------------------------------ Interactive Approval Queue
    def create_pending_approval(
        self,
        *,
        device_name: str,
        peer_ip: str,
        client_spki_hex: str,
        client_short_fp: str,
        sas_code: str,
        will_replace_device: str = "",
    ) -> PendingApproval:
        req = PendingApproval(
            request_id=uuid.uuid4().hex[:12],
            device_name=device_name.strip() or "Android",
            peer_ip=peer_ip,
            client_spki_hex=client_spki_hex.lower(),
            client_short_fp=client_short_fp,
            sas_code=sas_code,
            will_replace_device=will_replace_device,
        )
        with self._lock:
            self._pending_approvals[req.request_id] = req
        cb = self._on_approval_requested
        if cb is not None:
            try:
                cb(req)
            except Exception as exc:
                logger.warning("Approval callback failed: %s", exc)
        return req

    def resolve_approval(self, request_id: str, decision: str) -> bool:
        with self._lock:
            req = self._pending_approvals.get(request_id)
        if req is None:
            return False
        req.resolve(decision)
        return True

    def finish_pending_approval(self, request_id: str) -> None:
        with self._lock:
            self._pending_approvals.pop(request_id, None)


def generate_ephemeral_client_identity(common_name: str = "VCam Test Client") -> tuple[bytes, bytes, bytes, str, str]:
    """Helper for unit tests, synthetic streamer, and M5 traffic/stress tools."""
    rc = get_rust_core()
    if rc is None or not hasattr(rc, "rust_generate_identity_cert"):
        raise RuntimeError("vcam_core security bindings unavailable")
    cert_der, key_der, spki, short_fp, hex_fp = rc.rust_generate_identity_cert(common_name, True)
    return bytes(cert_der), bytes(key_der), bytes(spki), str(short_fp), str(hex_fp)


def drive_client_tls_handshake(
    sock: socket.socket,
    client_cert_der: bytes,
    client_key_der: bytes,
    *,
    expected_server_fingerprint: str | None = None,
    server_name: str = "localhost",
) -> RustTlsSocketChannel:
    """Perform a live TLS 1.3 mTLS client handshake over a connected TCP socket via Rust `rustls`."""
    rc = get_rust_core()
    if rc is None or not hasattr(rc, "RustTlsClientSession"):
        raise RuntimeError("vcam_core security bindings unavailable")
    cli = rc.RustTlsClientSession(
        client_cert_der,
        client_key_der,
        expected_server_fingerprint,
        server_name,
    )
    initial_plain = bytearray()
    for _ in range(32):
        out = cli.drain_ciphertext()
        if out:
            sock.sendall(out)
        if not cli.is_handshaking:
            break
        chunk = sock.recv(16384)
        if not chunk:
            raise OSError("TLS handshake aborted by peer")
        plain = cli.feed_ciphertext(chunk)
        if plain:
            initial_plain.extend(plain)
    if cli.is_handshaking:
        raise OSError("TLS handshake did not complete")
    # Flush final Finished flight if queued
    out = cli.drain_ciphertext()
    if out:
        sock.sendall(out)
    return RustTlsSocketChannel(sock, cli, bytes(initial_plain))


def new_random_session_material() -> tuple[int, bytes]:
    """Return `(session_id_u64_nonzero, server_salt_16B)` from OS CSPRNG."""
    sid = secrets.randbits(64)
    if sid == 0:
        sid = 1
    return sid, secrets.token_bytes(16)
