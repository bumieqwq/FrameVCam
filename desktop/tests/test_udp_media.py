"""Unit tests for VCAM-UDP v1 fragmentation, out-of-order reassembly, PLI throttling, and loopback UDP server."""

from __future__ import annotations

import socket
import threading

from vcam_desktop.net.udp_media import (
    UdpMediaAssembler,
    UdpMediaServer,
    fragment_udp_frame,
    pack_udp_probe,
    parse_udp_datagram,
)
from vcam_desktop.protocol.framing import encode_rotation_flags


def test_udp_fragment_out_of_order_reassembly_and_pli():
    asm = UdpMediaAssembler(max_frame_age_sec=0.05, pli_cooldown_sec=0.2)
    asm.reset(session_id=0x2233)

    payload = bytes((i * 17) & 0xFF for i in range(4200))
    flags = encode_rotation_flags(90, keyframe=True)
    frags = fragment_udp_frame(0x2233, frame_seq=1, flags=flags, payload=payload)
    assert len(frags) == 4

    # Deliver fragments out-of-order: 2, 0, 3, 1
    result = None
    for idx in (2, 0, 3, 1):
        dg = parse_udp_datagram(frags[idx])
        assert dg is not None
        frame, pli = asm.feed(dg, now=1.0)
        if idx != 1:
            assert frame is None
        else:
            result = frame
            assert not pli

    assert result is not None
    assert result.payload == payload
    assert result.rotation_deg == 90
    assert result.is_keyframe is True

    # Frame 2 misses a fragment; Frame 3 completes -> Frame 2 dropped & PLI requested
    f2_frags = fragment_udp_frame(0x2233, frame_seq=2, flags=0, payload=b"B" * 2500)
    f3_frags = fragment_udp_frame(0x2233, frame_seq=3, flags=0, payload=b"C" * 500)
    asm.feed(parse_udp_datagram(f2_frags[0]), now=1.1)  # incomplete
    frame3, pli3 = asm.feed(parse_udp_datagram(f3_frags[0]), now=1.12)
    assert frame3 is not None and frame3.payload == b"C" * 500
    assert pli3 is True
    assert asm.compute_loss_pct(now=1.12) > 0.0


def test_udp_media_server_probe_and_frame_delivery():
    received = []
    ev = threading.Event()

    def on_frame(data: bytes, rot: int, kf: bool) -> None:
        received.append((data, rot, kf))
        ev.set()

    srv = UdpMediaServer(on_video_frame=on_frame)
    port = srv.start("127.0.0.1", 0)
    srv.set_session(777)

    try:
        cli = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        cli.settimeout(1.5)
        try:
            # 1. Verify PROBE / PROBE_ACK roundtrip
            probe = pack_udp_probe(777, 9999)
            cli.sendto(probe, ("127.0.0.1", port))
            ack, _ = cli.recvfrom(256)
            parsed_ack = parse_udp_datagram(ack)
            assert parsed_ack is not None
            assert parsed_ack.is_probe
            assert parsed_ack.session_id == 777

            # 2. Send fragmented frame
            body = b"H264_UDP_PAYLOAD_" * 200
            flags = encode_rotation_flags(270, keyframe=True)
            for pkt in fragment_udp_frame(777, frame_seq=1, flags=flags, payload=body):
                cli.sendto(pkt, ("127.0.0.1", port))

            assert ev.wait(timeout=2.0)
            assert received[0] == (body, 270, True)
        finally:
            cli.close()
    finally:
        srv.stop()
