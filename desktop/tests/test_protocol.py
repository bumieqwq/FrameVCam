"""Unit tests for VCAM v1 binary framing and message serialization."""

from __future__ import annotations

import struct

import pytest

from vcam_desktop.protocol import (
    HEADER_FMT,
    MAGIC,
    PROTOCOL_VERSION,
    ControlCommand,
    DeviceCapabilities,
    FrameParser,
    HelloMessage,
    MsgType,
    StatusMessage,
    build_connect_uri,
    decode_rotation_flags,
    encode_rotation_flags,
    pack_frame,
    parse_connect_uri,
)


def test_pack_and_parse_roundtrip() -> None:
    hello = HelloMessage(device="Pixel 8", width=1920, height=1080, fps=30, codec="h264", rotation=90)
    raw = pack_frame(MsgType.HELLO, hello.to_bytes(), flags=encode_rotation_flags(90, keyframe=True))

    parser = FrameParser()
    packets = parser.feed(raw)
    assert len(packets) == 1
    pkt = packets[0]
    assert pkt.msg_type == MsgType.HELLO
    assert pkt.is_keyframe is True
    assert pkt.rotation_deg == 90

    parsed = HelloMessage.from_bytes(pkt.payload)
    assert parsed.device == "Pixel 8"
    assert (parsed.width, parsed.height, parsed.fps) == (1920, 1080, 30)


def test_fragmented_and_coalesced_stream() -> None:
    f1 = pack_frame(MsgType.VIDEO_CONFIG, b"\x00\x00\x00\x01\x67\x42")
    f2 = pack_frame(MsgType.VIDEO_FRAME, b"\x00\x00\x00\x01\x65\x88\x84", flags=encode_rotation_flags(270, True))
    f3 = pack_frame(MsgType.HEARTBEAT, b"\x00" * 8)
    blob = f1 + f2 + f3

    parser = FrameParser()
    collected = []
    # Feed in tiny awkward chunks (3 bytes at a time)
    for i in range(0, len(blob), 3):
        collected.extend(parser.feed(blob[i : i + 3]))

    assert [p.msg_type for p in collected] == [
        MsgType.VIDEO_CONFIG,
        MsgType.VIDEO_FRAME,
        MsgType.HEARTBEAT,
    ]
    assert collected[1].rotation_deg == 270
    assert collected[1].is_keyframe is True
    assert parser.dropped_bytes == 0


def test_resync_after_corrupted_prefix_and_bad_header() -> None:
    garbage = b"\xff\x11junk_bytes"
    bad_ver = struct.pack(HEADER_FMT, MAGIC, 99, MsgType.HEARTBEAT, 0, 0)
    oversize = struct.pack(HEADER_FMT, MAGIC, PROTOCOL_VERSION, MsgType.VIDEO_FRAME, 0, 99_000_000)
    valid = pack_frame(
        MsgType.STATUS,
        StatusMessage(fps=29.5, target_fps=30, bitrate_kbps=3200, facing="front", torch=True, rtt_ms=16, loss_pct=0.4).to_bytes(),
    )

    parser = FrameParser()
    packets = parser.feed(garbage + bad_ver + oversize + valid)
    assert len(packets) == 1
    assert packets[0].msg_type == MsgType.STATUS
    status = StatusMessage.from_bytes(packets[0].payload)
    assert status.facing == "front"
    assert status.torch is True
    assert status.rtt_ms == 16
    assert abs(status.loss_pct - 0.4) < 1e-6
    assert parser.dropped_bytes > 0


def test_rotation_flags_and_connect_uri() -> None:
    for deg in (0, 90, 180, 270):
        for kf in (False, True):
            fl = encode_rotation_flags(deg, kf)
            got_deg, got_kf = decode_rotation_flags(fl)
            assert (got_deg, got_kf) == (deg, kf)

    uri = build_connect_uri("192.168.1.42", 9000)
    assert uri == "vcam://connect?host=192.168.1.42&port=9000"
    assert parse_connect_uri(uri) == ("192.168.1.42", 9000)
    assert parse_connect_uri("10.0.0.8:9100") == ("10.0.0.8", 9100)
    assert parse_connect_uri("invalid") is None


def test_control_commands_and_max_payload_guard() -> None:
    cmd = ControlCommand.set_torch(True)
    assert b'"set_torch"' in cmd.to_bytes()

    cfg_cmd = ControlCommand.set_stream_config(2560, 1440, 60, 12000)
    assert b'"set_stream_config"' in cfg_cmd.to_bytes()
    assert b'2560' in cfg_cmd.to_bytes()

    rot_cmd = ControlCommand.set_rotation_mode("manual", 90)
    assert b'"manual"' in rot_cmd.to_bytes() and b'90' in rot_cmd.to_bytes()

    caps = DeviceCapabilities(
        resolutions=[(1280, 720), (1920, 1080), (3840, 2160)],
        fps=[24, 30, 60],
        bitrates_kbps=[4000, 10000, 20000],
        zoom_min=0.6,
        zoom_max=10.0,
        zoom_presets=[0.6, 1.0, 2.0, 3.2],
        has_flash=True,
    )
    hello = HelloMessage(
        device="Android Phone",
        width=1920,
        height=1080,
        fps=60,
        bitrate_kbps=10000,
        rotation_mode="auto",
        zoom=0.6,
        capabilities=caps,
    )
    parsed = HelloMessage.from_bytes(hello.to_bytes())
    assert parsed.capabilities is not None
    assert (3840, 2160) in parsed.capabilities.resolutions
    assert 60 in parsed.capabilities.fps
    assert parsed.capabilities.zoom_min == 0.6

    with pytest.raises(ValueError):
        pack_frame(MsgType.VIDEO_FRAME, b"\x00" * (9 * 1024 * 1024))


def test_connect_uri_v2_and_ipv6_parsing() -> None:
    from vcam_desktop.protocol import format_host_port, parse_connect_uri_v2

    # IPv6 bracketed host:port and URI roundtrip
    assert format_host_port("fd7a:115c:a1e0::10", 9000) == "[fd7a:115c:a1e0::10]:9000"
    assert format_host_port("192.0.2.10", 9000) == "192.0.2.10:9000"
    assert parse_connect_uri("[fd7a:115c:a1e0::10]:9000") == ("fd7a:115c:a1e0::10", 9000)
    assert parse_connect_uri("fd7a:115c:a1e0::10") is None  # bare IPv6 without port

    v2_uri = build_connect_uri(
        "fd7a:115c:a1e0::10",
        9443,
        version=2,
        fingerprint="AbCdEf0123456789_-ab",
        token="TokEn9876543210_-xy",
    )
    assert v2_uri.startswith("vcam://connect?v=2&")
    parsed = parse_connect_uri_v2(v2_uri)
    assert parsed is not None
    assert parsed.host == "fd7a:115c:a1e0::10"
    assert parsed.port == 9443
    assert parsed.version == 2
    assert parsed.fingerprint == "AbCdEf0123456789_-ab"
    assert parsed.token == "TokEn9876543210_-xy"

