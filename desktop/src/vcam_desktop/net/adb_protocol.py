"""Zero-dependency pure-Python ADB server wire protocol client (TCP 127.0.0.1:5037).

Communicating directly with the ADB daemon over port 5037 eliminates Windows/macOS
`adb server version mismatch -> killing...` conflicts caused by spawning mismatched
`adb` binaries alongside Android Studio, scrcpy, or emulators.
"""

from __future__ import annotations

from collections.abc import Iterator
import socket
import threading


DEFAULT_ADB_HOST = "127.0.0.1"
DEFAULT_ADB_PORT = 5037


class AdbProtocolError(RuntimeError):
    """Raised when the ADB server rejects a command or drops the connection."""


def encode_adb_command(cmd: str) -> bytes:
    """Encode an ADB wire command with 4-hex-digit ASCII length prefix."""
    payload = cmd.encode("utf-8")
    return f"{len(payload):04x}".encode("ascii") + payload


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise AdbProtocolError("ADB server closed connection unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _read_status(sock: socket.socket) -> None:
    status = _recv_exact(sock, 4)
    if status == b"OKAY":
        return
    if status == b"FAIL":
        err_len = int(_recv_exact(sock, 4).decode("ascii"), 16)
        err_msg = _recv_exact(sock, err_len).decode("utf-8", errors="replace") if err_len > 0 else "unknown error"
        raise AdbProtocolError(err_msg)
    raise AdbProtocolError(f"Unexpected ADB status token: {status!r}")


def _read_length_prefixed(sock: socket.socket) -> str:
    length = int(_recv_exact(sock, 4).decode("ascii"), 16)
    if length <= 0:
        return ""
    return _recv_exact(sock, length).decode("utf-8", errors="replace")


def _read_until_eof(sock: socket.socket, max_bytes: int = 262144) -> str:
    chunks: list[bytes] = []
    total = 0
    while total < max_bytes:
        chunk = sock.recv(4096)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace")


class AdbSocketClient:
    """Thread-safe stateless helper speaking the ADB host/transport wire protocol."""

    def __init__(
        self,
        host: str = DEFAULT_ADB_HOST,
        port: int = DEFAULT_ADB_PORT,
        timeout: float = 5.0,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)

    def _connect(self, timeout: float | None = None) -> socket.socket:
        sock = socket.create_connection((self.host, self.port), timeout=timeout or self.timeout)
        sock.settimeout(timeout or self.timeout)
        return sock

    def is_server_running(self, timeout: float = 0.6) -> bool:
        try:
            with self._connect(timeout=timeout) as sock:
                sock.sendall(encode_adb_command("host:version"))
                _read_status(sock)
                _read_length_prefixed(sock)
                return True
        except (OSError, AdbProtocolError, ValueError):
            return False

    def server_version(self) -> int:
        with self._connect() as sock:
            sock.sendall(encode_adb_command("host:version"))
            _read_status(sock)
            raw = _read_length_prefixed(sock).strip()
            return int(raw, 16)

    def list_devices_raw(self) -> str:
        with self._connect() as sock:
            sock.sendall(encode_adb_command("host:devices-l"))
            _read_status(sock)
            return _read_length_prefixed(sock)

    def _select_transport(self, sock: socket.socket, serial: str) -> None:
        sock.sendall(encode_adb_command(f"host:transport:{serial}"))
        _read_status(sock)

    def reverse_forward(self, serial: str, remote_spec: str, local_spec: str) -> None:
        with self._connect() as sock:
            self._select_transport(sock, serial)
            sock.sendall(encode_adb_command(f"reverse:forward:{remote_spec};{local_spec}"))
            # ADB reverse returns OKAY (service accepted) then OKAY (daemon applied) or FAIL
            _read_status(sock)
            _read_status(sock)

    def reverse_remove(self, serial: str, remote_spec: str) -> None:
        with self._connect() as sock:
            self._select_transport(sock, serial)
            sock.sendall(encode_adb_command(f"reverse:killforward:{remote_spec}"))
            _read_status(sock)
            _read_status(sock)

    def shell(self, serial: str, command: str, timeout: float = 2.5) -> str:
        with self._connect(timeout=timeout) as sock:
            self._select_transport(sock, serial)
            sock.sendall(encode_adb_command(f"shell:{command}"))
            _read_status(sock)
            return _read_until_eof(sock)

    def track_devices_raw(
        self,
        stop_event: threading.Event,
        poll_timeout: float = 1.0,
    ) -> Iterator[str]:
        """Stream `host:track-devices-l` snapshots whenever USB devices attach/detach."""
        sock = self._connect(timeout=max(2.0, self.timeout))
        try:
            sock.sendall(encode_adb_command("host:track-devices-l"))
            _read_status(sock)
            sock.settimeout(poll_timeout)
            while not stop_event.is_set():
                try:
                    len_hex = _recv_exact(sock, 4)
                except TimeoutError:
                    continue
                payload_len = int(len_hex.decode("ascii"), 16)
                if payload_len == 0:
                    yield ""
                    continue
                # Temporarily raise timeout while draining known payload length
                sock.settimeout(max(2.0, poll_timeout))
                payload = _recv_exact(sock, payload_len).decode("utf-8", errors="replace")
                sock.settimeout(poll_timeout)
                yield payload
        finally:
            try:
                sock.close()
            except OSError:
                pass
