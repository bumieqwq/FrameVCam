"""Threaded TCP server accepting wireless Android VCAM v1 streams."""

from __future__ import annotations

import logging
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from vcam_desktop.protocol import (
    ControlCommand,
    FrameParser,
    HelloMessage,
    MsgType,
    Packet,
    StatusMessage,
    pack_frame,
)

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


class VcamTcpServer:
    """Single-active-client TCP server with preemption on reconnect and control channel."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 9000,
        callbacks: ClientCallbacks | None = None,
        heartbeat_timeout_sec: float = 10.0,
    ) -> None:
        self._host = host
        self._port = port
        self._callbacks = callbacks or ClientCallbacks()
        self._heartbeat_timeout = heartbeat_timeout_sec

        self._running = False
        self._server_sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None

        self._client_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._client_sock: socket.socket | None = None
        self._client_addr: str = ""
        self._client_gen = 0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def bound_port(self) -> int:
        if self._server_sock is not None:
            return int(self._server_sock.getsockname()[1])
        return self._port

    @property
    def connected_peer(self) -> str:
        with self._client_lock:
            return self._client_addr

    def start(self, port: int | None = None) -> int:
        if self._running:
            return self.bound_port
        if port is not None:
            self._port = port

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self._host, self._port))
        sock.listen(4)
        sock.settimeout(0.5)

        self._server_sock = sock
        self._running = True
        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            name="vcam-tcp-accept",
            daemon=True,
        )
        self._accept_thread.start()
        return self.bound_port

    def stop(self) -> None:
        self._running = False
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

    def _send_raw(self, data: bytes) -> bool:
        with self._client_lock:
            sock = self._client_sock
        if sock is None:
            return False
        with self._send_lock:
            try:
                sock.sendall(data)
                return True
            except OSError as exc:
                logger.warning("Failed sending to client: %s", exc)
                return False

    def _close_active_client(self) -> None:
        with self._client_lock:
            sock = self._client_sock
            self._client_sock = None
            self._client_addr = ""
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass

    def _accept_loop(self) -> None:
        while self._running and self._server_sock is not None:
            try:
                client_sock, addr = self._server_sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break

            peer = f"{addr[0]}:{addr[1]}"
            try:
                client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                client_sock.settimeout(1.0)
            except OSError:
                pass

            with self._client_lock:
                old_sock = self._client_sock
                self._client_gen += 1
                gen = self._client_gen
                self._client_sock = client_sock
                self._client_addr = peer

            if old_sock is not None:
                try:
                    old_sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    old_sock.close()
                except OSError:
                    pass

            reader = threading.Thread(
                target=self._client_loop,
                args=(client_sock, peer, gen),
                name=f"vcam-client-{gen}",
                daemon=True,
            )
            reader.start()

    def _client_loop(self, sock: socket.socket, peer: str, gen: int) -> None:
        parser = FrameParser()
        last_activity = time.monotonic()

        if self._callbacks.on_connected:
            self._callbacks.on_connected(peer)

        try:
            while self._running:
                try:
                    chunk = sock.recv(65536)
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
                    self._handle_packet(pkt, sock)
        finally:
            try:
                sock.close()
            except OSError:
                pass

            is_current = False
            with self._client_lock:
                if self._client_gen == gen:
                    self._client_sock = None
                    self._client_addr = ""
                    is_current = True

            if is_current and self._callbacks.on_disconnected:
                self._callbacks.on_disconnected(peer)

    def _handle_packet(self, pkt: Packet, sock: socket.socket) -> None:
        if pkt.msg_type == MsgType.HELLO:
            try:
                msg = HelloMessage.from_bytes(pkt.payload)
                if self._callbacks.on_hello:
                    self._callbacks.on_hello(msg)
            except (ValueError, UnicodeDecodeError) as exc:
                if self._callbacks.on_error:
                    self._callbacks.on_error(f"Invalid HELLO packet: {exc}")
        elif pkt.msg_type == MsgType.VIDEO_CONFIG:
            if self._callbacks.on_video_config:
                self._callbacks.on_video_config(pkt.payload)
        elif pkt.msg_type == MsgType.VIDEO_FRAME:
            if self._callbacks.on_video_frame:
                self._callbacks.on_video_frame(pkt.payload, pkt.rotation_deg, pkt.is_keyframe)
        elif pkt.msg_type == MsgType.HEARTBEAT:
            # Always serialize outbound writes through _send_raw to prevent interleaving with CONTROL frames
            self._send_raw(pack_frame(MsgType.HEARTBEAT, pkt.payload))
        elif pkt.msg_type == MsgType.STATUS:
            try:
                status = StatusMessage.from_bytes(pkt.payload)
                if self._callbacks.on_status:
                    self._callbacks.on_status(status)
            except (ValueError, UnicodeDecodeError):
                pass
