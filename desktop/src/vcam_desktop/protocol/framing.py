"""VCAM v1 binary TCP framing encoder and streaming parser."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import IntEnum

MAGIC = b"VCAM"
PROTOCOL_VERSION = 1
HEADER_FMT = "!4sBBHI"
HEADER_SIZE = struct.calcsize(HEADER_FMT)  # 12 bytes
MAX_PAYLOAD_SIZE = 8 * 1024 * 1024  # 8 MiB safety cap (accommodates 4K H.264 keyframes)

FLAG_KEYFRAME = 0x0001
ROTATION_MASK = 0x0006
ROTATION_SHIFT = 1


class MsgType(IntEnum):
    HELLO = 0x01
    VIDEO_CONFIG = 0x02
    VIDEO_FRAME = 0x03
    HEARTBEAT = 0x04
    CONTROL = 0x05
    STATUS = 0x06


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
    """Stateful streaming parser resilient to TCP fragmentation, coalescing, and noise."""

    def __init__(self, max_payload_size: int = MAX_PAYLOAD_SIZE) -> None:
        self._buf = bytearray()
        self._max_payload_size = max_payload_size
        self.dropped_bytes = 0

    def reset(self) -> None:
        self._buf.clear()

    def feed(self, chunk: bytes) -> list[Packet]:
        if chunk:
            self._buf.extend(chunk)

        packets: list[Packet] = []
        while len(self._buf) >= HEADER_SIZE:
            # Synchronize to MAGIC header if corrupted prefix exists
            if self._buf[:4] != MAGIC:
                idx = self._buf.find(MAGIC, 1)
                if idx == -1:
                    # Keep at most 3 trailing bytes in case MAGIC starts across boundary
                    drop = max(0, len(self._buf) - 3)
                    del self._buf[:drop]
                    self.dropped_bytes += drop
                    break
                del self._buf[:idx]
                self.dropped_bytes += idx
                if len(self._buf) < HEADER_SIZE:
                    break

            _, version, raw_type, flags, payload_len = struct.unpack_from(HEADER_FMT, self._buf, 0)
            if (
                version != PROTOCOL_VERSION
                or payload_len > self._max_payload_size
                or raw_type not in MsgType._value2member_map_
            ):
                # Invalid header: advance past first byte and resynchronize
                del self._buf[:1]
                self.dropped_bytes += 1
                continue

            total_len = HEADER_SIZE + payload_len
            if len(self._buf) < total_len:
                break

            payload = bytes(self._buf[HEADER_SIZE:total_len])
            del self._buf[:total_len]
            packets.append(Packet(msg_type=MsgType(raw_type), flags=flags, payload=payload))

        return packets
