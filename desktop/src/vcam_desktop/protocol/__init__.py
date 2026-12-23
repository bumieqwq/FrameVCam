"""VCAM v1 binary framing protocol."""

from vcam_desktop.protocol.framing import (
    FLAG_KEYFRAME,
    HEADER_FMT,
    HEADER_SIZE,
    MAGIC,
    MAX_PAYLOAD_SIZE,
    PROTOCOL_VERSION,
    ROTATION_MASK,
    ROTATION_SHIFT,
    FrameParser,
    MsgType,
    Packet,
    decode_rotation_flags,
    encode_rotation_flags,
    pack_frame,
)
from vcam_desktop.protocol.messages import (
    ControlCommand,
    DeviceCapabilities,
    HelloMessage,
    StatusMessage,
    build_connect_uri,
    parse_connect_uri,
)

__all__ = [
    "ControlCommand",
    "DeviceCapabilities",
    "FLAG_KEYFRAME",
    "FrameParser",
    "HEADER_FMT",
    "HEADER_SIZE",
    "HelloMessage",
    "MAGIC",
    "MAX_PAYLOAD_SIZE",
    "MsgType",
    "PROTOCOL_VERSION",
    "Packet",
    "ROTATION_MASK",
    "ROTATION_SHIFT",
    "StatusMessage",
    "build_connect_uri",
    "decode_rotation_flags",
    "encode_rotation_flags",
    "pack_frame",
    "parse_connect_uri",
]
