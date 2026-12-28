"""VCAM v1 binary TCP framing encoder and cursor-based zero-copy streaming parser."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import struct

from vcam_desktop.rust_bridge import get_rust_core

MAGIC = b"VCAM"
PROTOCOL_VERSION = 1
HEADER_FMT = "!4sBBHI"
HEADER_SIZE = struct.calcsize(HEADER_FMT)  # 12 bytes
MAX_PAYLOAD_SIZE = 8 * 1024 * 1024  # 8 MiB safety cap (accommodates 4K keyframes)

FLAG_KEYFRAME = 0x0001
ROTATION_MASK = 0x0006
ROTATION_SHIFT = 1

_COMPACT_THRESHOLD = 65536


class MsgType(IntEnum):
    HELLO = 0x01
    VIDEO_CONFIG = 0x02
    VIDEO_FRAME = 0x03
    HEARTBEAT = 0x04
    CONTROL = 0x05
    STATUS = 0x06
    AUTH_HELLO = 0x07
    AUTH_STEP = 0x08
    AUTH_RESULT = 0x09


def encode_rotation_flags(rotation_deg: int, keyframe: bool = False) -> int:
    normalized = (rotation_deg // 90) % 4
    flags = (normalized << ROTATION_SHIFT) & ROTATION_MASK
    if keyframe:
        flags |= FLAG_KEYFRAME
    return flags


def decode_rotation_flags(flags: int) -> tuple[int, bool]:
    rotation_deg = ((flags & ROTATION_MASK) >> ROTATION_SHIFT) * 90
    keyframe = bool(flags & FLAG_KEYFRAME)
    return rotation_deg, keyframe


def pack_heartbeat_echo(client_payload: bytes, rx_loss_pct: float = 0.0, rx_fps: float = 0.0) -> bytes:
    """Echo 8B client timestamp plus 4B receiver telemetry (`!HH`: rx_loss_x10, rx_fps_x10).

    100% backwards-compatible with legacy v1 clients that only read the leading 8 bytes.
    """
    if len(client_payload) >= 8:
        loss_x10 = max(0, min(1000, int(round(rx_loss_pct * 10.0))))
        fps_x10 = max(0, min(65535, int(round(rx_fps * 10.0))))
        body = client_payload[:8] + struct.pack("!HH", loss_x10, fps_x10)
        return pack_frame(MsgType.HEARTBEAT, body)
    return pack_frame(MsgType.HEARTBEAT, client_payload)


def parse_heartbeat_echo(payload: bytes) -> tuple[int | None, float | None, float | None]:
    """Parse heartbeat echo returning `(sent_ts_ms, rx_loss_pct_or_None, rx_fps_or_None)`."""
    if len(payload) < 8:
        return None, None, None
    (sent_ts,) = struct.unpack_from("!Q", payload, 0)
    if len(payload) >= 12:
        loss_x10, fps_x10 = struct.unpack_from("!HH", payload, 8)
        return int(sent_ts), loss_x10 / 10.0, fps_x10 / 10.0
    return int(sent_ts), None, None


@dataclass(slots=True, frozen=True)
class Packet:
    msg_type: MsgType
    flags: int
    payload: bytes

    @property
    def is_keyframe(self) -> bool:
        return bool(self.flags & FLAG_KEYFRAME)

    @property
    def rotation_deg(self) -> int:
        return ((self.flags & ROTATION_MASK) >> ROTATION_SHIFT) * 90


def pack_frame(msg_type: MsgType | int, payload: bytes = b"", flags: int = 0) -> bytes:
    if len(payload) > MAX_PAYLOAD_SIZE:
        raise ValueError(f"Payload too large: {len(payload)} > {MAX_PAYLOAD_SIZE}")
    header = struct.pack(
        HEADER_FMT,
        MAGIC,
        PROTOCOL_VERSION,
        int(msg_type),
        flags & 0xFFFF,
        len(payload),
    )
    return header + payload


class FrameParser:
    """Cursor-based streaming parser resilient to TCP fragmentation, coalescing, and noise.

    Uses a read cursor with amortized compaction instead of O(N) `del self._buf[:n]` per packet.
    """

    def __init__(self, max_payload_size: int = MAX_PAYLOAD_SIZE) -> None:
        self._buf = bytearray()
        self._pos = 0
        self._max_payload_size = max_payload_size
        self.dropped_bytes = 0
        rc = get_rust_core()
        self._rust = rc.RustFrameParser(max_payload_size) if rc is not None else None

    def reset(self) -> None:
        if self._rust is not None:
            self._rust.reset()
        self._buf.clear()
        self._pos = 0

    def _compact_if_needed(self) -> None:
        if self._pos == 0:
            return
        if self._pos >= len(self._buf):
            self._buf.clear()
            self._pos = 0
        elif self._pos >= _COMPACT_THRESHOLD and self._pos * 2 >= len(self._buf):
            del self._buf[: self._pos]
            self._pos = 0

    def feed(self, chunk: bytes | bytearray | memoryview) -> list[Packet]:
        if self._rust is not None:
            raw_list = self._rust.feed(bytes(chunk) if not isinstance(chunk, bytes) else chunk)
            self.dropped_bytes = int(self._rust.dropped_bytes)
            return [Packet(msg_type=MsgType(mt), flags=fl, payload=pl) for mt, fl, pl in raw_list]
        if chunk:
            self._buf.extend(chunk)

        buf = self._buf
        pos = self._pos
        buf_len = len(buf)
        valid_types = MsgType._value2member_map_
        packets: list[Packet] = []

        while buf_len - pos >= HEADER_SIZE:
            # Synchronize to MAGIC header if corrupted prefix exists
            if buf[pos : pos + 4] != MAGIC:
                idx = buf.find(MAGIC, pos + 1)
                if idx == -1:
                    # Keep at most 3 trailing bytes in case MAGIC spans chunk boundary
                    keep_from = max(pos, buf_len - 3)
                    self.dropped_bytes += keep_from - pos
                    pos = keep_from
                    break
                self.dropped_bytes += idx - pos
                pos = idx
                if buf_len - pos < HEADER_SIZE:
                    break

            _, version, raw_type, flags, payload_len = struct.unpack_from(HEADER_FMT, buf, pos)
            if (
                version != PROTOCOL_VERSION
                or payload_len > self._max_payload_size
                or raw_type not in valid_types
            ):
                pos += 1
                self.dropped_bytes += 1
                continue

            total_len = HEADER_SIZE + payload_len
            if buf_len - pos < total_len:
                break

            start = pos + HEADER_SIZE
            end = pos + total_len
            payload = bytes(memoryview(buf)[start:end])
            pos = end
            packets.append(Packet(msg_type=MsgType(raw_type), flags=flags, payload=payload))

        self._pos = pos
        self._compact_if_needed()
        return packets
