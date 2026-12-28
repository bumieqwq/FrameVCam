"""M2 Hard Unit-Test Gate: VCAM-UDP Reliable Control Channel (`VC`) + TLS 1.3 mTLS + DoS & Loss Guards."""

from __future__ import annotations

import json
from pathlib import Path
import random
import socket
import struct
import threading
import time

import pytest

from vcam_desktop.net.security import (
    MAX_PRE_AUTH_CONCURRENT,
    RustTlsSocketChannel,
    SecurityManager,
    b64url_decode,
    b64url_encode,
    drive_client_tls_handshake,
    generate_ephemeral_client_identity,
)
from vcam_desktop.net.server import ClientCallbacks, VcamTcpServer
from vcam_desktop.net.udp_control import (
    FLAG_HAS_COOKIE,
    MAX_VC_PAYLOAD,
    PKT_ACK,
    PKT_COOKIE,
    PKT_DATA,
    PKT_RST,
    PKT_SYN,
    PKT_SYN_ACK,
    VC_COOKIE_LEN,
    VC_HEADER_SIZE,
    VC_NONCE_LEN,
    VC_SYN_MIN_LEN,
    UdpReliableClient,
    pack_vc_packet,
    parse_vc_packet,
)
from vcam_desktop.protocol import (
    FrameParser,
    HelloMessage,
    MsgType,
    encode_rotation_flags,
    pack_frame,
)
from vcam_desktop.rust_bridge import get_rust_core

rc = get_rust_core()
assert rc is not None, "vcam_core Rust security extension must be built"


def _pick_free_tcp_udp_port() -> int:
    candidates = [0] * 16 + [random.randint(24000, 44000) for _ in range(48)]
    for cand in candidates:
        tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                tcp.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                udp.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            udp.bind(("127.0.0.1", cand))
            port = udp.getsockname()[1]
            tcp.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
        finally:
            tcp.close()
            udp.close()
    raise RuntimeError("Unable to find free TCP+UDP port")


def _tls_handshake_over_vc(
    vc_sock,
    ident: tuple[bytes, bytes, bytes, str, str],
    expected_fp: str | None = None,
) -> RustTlsSocketChannel:
    return drive_client_tls_handshake(
        vc_sock,
        ident[0],
        ident[1],
        expected_server_fingerprint=expected_fp,
    )


def _recv_packet(chan: RustTlsSocketChannel, parser: FrameParser, pending: list, timeout: float = 5.0):
    if pending:
        return pending.pop(0)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        chan.settimeout(max(0.1, min(0.5, deadline - time.monotonic())))
        try:
            chunk = chan.recv(16384)
        except TimeoutError:
            continue
        if not chunk:
            return None
        pkts = parser.feed(chunk)
        if pkts:
            pending.extend(pkts[1:])
            return pkts[0]
    return None


def test_vc_wire_format_golden_vector_and_mtu_cap() -> None:
    """Golden 20-byte big-endian wire vector mirrored byte-for-byte in Android Kotlin tests."""
    pkt = pack_vc_packet(
        PKT_DATA,
        0x11223344,
        flags=FLAG_HAS_COOKIE,
        seq=7,
        ack=5,
        sack_mask=0x00000005,
        payload=b"VCAM",
    )
    assert len(pkt) == VC_HEADER_SIZE + 4 == 24
    expected_hex = "56430401112233440000000700000005000000055643414d"
    assert pkt.hex() == expected_hex

    parsed = parse_vc_packet(pkt)
    assert parsed is not None
    assert parsed.pkt_type == PKT_DATA
    assert parsed.flags == FLAG_HAS_COOKIE
    assert parsed.conn_id == 0x11223344
    assert parsed.seq == 7
    assert parsed.ack == 5
    assert parsed.sack_mask == 0x00000005
    assert parsed.payload == b"VCAM"

    # MTU cap enforcement (20 + 1060 = 1080 B UDP payload < 1280 B IPv6/tunnel MTU)
    max_pkt = pack_vc_packet(PKT_DATA, 1, seq=1, payload=b"\xAA" * MAX_VC_PAYLOAD)
    assert len(max_pkt) == 1080
    with pytest.raises(ValueError):
        pack_vc_packet(PKT_DATA, 1, seq=1, payload=b"\xAA" * (MAX_VC_PAYLOAD + 1))

    assert parse_vc_packet(b"VU" + b"\x00" * 24) is None
    assert parse_vc_packet(b"VC" + b"\x00" * 10) is None


def test_vc_stateless_cookie_anti_amplification_and_quarantine_isolation(tmp_path: Path) -> None:
    sec = SecurityManager(identity_dir=tmp_path / "id")
    srv = VcamTcpServer(
        host="127.0.0.1",
        port=_pick_free_tcp_udp_port(),
        security_manager=sec,
        enable_udp=True,
    )
    port = srv.start()
    try:
        assert srv._vc_mux is not None
        raw = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        raw.settimeout(0.35)
        try:
            # 1. Undersized SYN (<128 B) MUST be silently dropped (anti-amplification)
            short_syn = pack_vc_packet(PKT_SYN, 0x1001, flags=0, payload=b"12345678")
            assert len(short_syn) < VC_SYN_MIN_LEN
            raw.sendto(short_syn, ("127.0.0.1", port))
            with pytest.raises(TimeoutError):
                raw.recvfrom(512)
            assert srv._vc_mux.active_connection_count == 0

            # 2. Properly padded 128B SYN receives 44B stateless COOKIE (0.34x amplification, 0 memory allocated)
            nonce = b"ABCDEFGH"
            good_syn = pack_vc_packet(
                PKT_SYN,
                0x1002,
                flags=0,
                payload=nonce + b"\x00" * (VC_SYN_MIN_LEN - VC_HEADER_SIZE - VC_NONCE_LEN),
            )
            assert len(good_syn) == VC_SYN_MIN_LEN
            raw.sendto(good_syn, ("127.0.0.1", port))
            reply, _ = raw.recvfrom(512)
            assert len(reply) == VC_HEADER_SIZE + VC_NONCE_LEN + VC_COOKIE_LEN == 44
            assert len(reply) < len(good_syn)  # Strictly anti-amplifying (< 1.0x)
            parsed = parse_vc_packet(reply)
            assert parsed is not None and parsed.pkt_type == PKT_COOKIE
            assert parsed.payload[:VC_NONCE_LEN] == nonce
            assert srv._vc_mux.active_connection_count == 0

            # 3. Forged cookie MUST be rejected with 0 connection allocation
            bad_syn2 = pack_vc_packet(
                PKT_SYN,
                0x1002,
                flags=FLAG_HAS_COOKIE,
                payload=nonce + (b"\x00" * VC_COOKIE_LEN),
            )
            raw.sendto(bad_syn2, ("127.0.0.1", port))
            with pytest.raises(TimeoutError):
                raw.recvfrom(512)
            assert srv._vc_mux.active_connection_count == 0
        finally:
            raw.close()

        # 4. Pre-Auth semaphore saturation (> MAX_PRE_AUTH_CONCURRENT) rejects overflow via RST
        held_clients: list[UdpReliableClient] = []
        try:
            for _ in range(MAX_PRE_AUTH_CONCURRENT):
                c = UdpReliableClient("127.0.0.1", port, timeout=3.0)
                c.connect()
                held_clients.append(c)

            overflow = UdpReliableClient("127.0.0.1", port, timeout=2.0)
            with pytest.raises(ConnectionRefusedError):
                overflow.connect()
            assert srv.pre_auth_rejected_count >= 1
        finally:
            for c in held_clients:
                c.close()
    finally:
        srv.stop()


def test_vc_udp_tls13_mtls_spake2_auth_and_shared_socket_vu2_media(tmp_path: Path) -> None:
    """Full end-to-end TLS 1.3 mTLS + 6-digit SPAKE2 + HELLO + shared-socket VU2 video over VC UDP."""
    hellos: list[HelloMessage] = []
    frames_rx: list[tuple[bytes, int, bool]] = []
    hello_ev = threading.Event()
    frame_ev = threading.Event()

    sec = SecurityManager(identity_dir=tmp_path / "id")
    code, _qr_tok = sec.generate_pairing_code()
    ident = generate_ephemeral_client_identity("Phone-VC-SPAKE2")

    srv = VcamTcpServer(
        host="127.0.0.1",
        port=_pick_free_tcp_udp_port(),
        callbacks=ClientCallbacks(
            on_hello=lambda m: (hellos.append(m), hello_ev.set()),
            on_video_frame=lambda pl, rot, kf: (frames_rx.append((pl, rot, kf)), frame_ev.set()),
        ),
        security_manager=sec,
        enable_udp=True,
    )
    port = srv.start()
    try:
        cli = UdpReliableClient("127.0.0.1", port, timeout=5.0)
        vu2_echoes: list[bytes] = []
        echo_ev = threading.Event()
        cli.set_non_vc_handler(lambda data, _addr: (vu2_echoes.append(data), echo_ev.set()))

        vc_sock = cli.connect()
        try:
            chan = _tls_handshake_over_vc(vc_sock, ident, expected_fp=sec.server_short_fingerprint)
            try:
                ekm_auth = bytes(chan.tls_session.export_auth_ekm())
                spake_cli = rc.RustSpake2Client(code.encode("utf-8"), ekm_auth)
                pa = bytes(spake_cli.public_message())
                chan.sendall(
                    pack_frame(
                        MsgType.AUTH_HELLO,
                        json.dumps(
                            {
                                "mode": "code_spake2",
                                "device": "Phone-VC-SPAKE2",
                                "hw_aes": True,
                                "dialed_port": port,
                                "client_target_loopback": False,
                                "pa": b64url_encode(pa),
                            }
                        ).encode("utf-8"),
                    )
                )

                parser = FrameParser()
                pending: list = []
                step_pkt = _recv_packet(chan, parser, pending)
                assert step_pkt is not None and step_pkt.msg_type == MsgType.AUTH_STEP
                step_obj = json.loads(step_pkt.payload.decode("utf-8"))
                ca = bytes(
                    spake_cli.finish(
                        b64url_decode(step_obj["pb"]),
                        b64url_decode(step_obj["cb"]),
                    )[0]
                )
                chan.sendall(
                    pack_frame(
                        MsgType.AUTH_STEP,
                        json.dumps({"ca": b64url_encode(ca)}).encode("utf-8"),
                    )
                )

                ok_pkt = _recv_packet(chan, parser, pending)
                assert ok_pkt is not None and ok_pkt.msg_type == MsgType.AUTH_RESULT
                ok = json.loads(ok_pkt.payload.decode("utf-8"))
                assert ok["status"] == "ok"
                assert ok["udp_port"] == port
                assert srv.active_security_info.get("control_transport") == "udp_vc"

                # Send HELLO over VC TLS control channel
                chan.sendall(pack_frame(MsgType.HELLO, HelloMessage(device="Phone-VC-SPAKE2", width=1920, height=1080, fps=60).to_bytes()))
                assert hello_ev.wait(timeout=3.0)
                assert hellos[0].device == "Phone-VC-SPAKE2"

                # Send VU2 encrypted probe + fragmented video frame over the EXACT SAME DatagramSocket!
                sid = int(ok["session_id"])
                cipher_name = str(ok["media_cipher"])
                cipher_id = 0 if cipher_name == "aes128gcm" else 1
                salt16 = b64url_decode(str(ok["server_salt"]))
                ekm_media = bytes(chan.tls_session.export_media_key_material(sid, cipher_id, salt16))
                vu2 = rc.RustVu2Cipher(sid, cipher_name, ekm_media)

                probe_tok = 0xCAFEBABE12345678
                cli.raw_udp_socket.sendto(bytes(vu2.encrypt_probe(1, probe_tok, 1)), ("127.0.0.1", port))
                assert echo_ev.wait(timeout=2.0)
                _sid_e, _seq_e, _fidx_e, fcnt_e, _flags_e, pl_e = vu2.decrypt_datagram(vu2_echoes[0], 2)
                assert fcnt_e == 0 and struct.unpack(">Q", bytes(pl_e))[0] == probe_tok

                frame_bytes = bytes(((i * 53 + 7) & 0xFF) for i in range(3200))
                for f in vu2.encrypt_frame(1, encode_rotation_flags(180, keyframe=True), frame_bytes, 1080):
                    cli.raw_udp_socket.sendto(bytes(f), ("127.0.0.1", port))
                assert frame_ev.wait(timeout=3.0)
                assert frames_rx[0] == (frame_bytes, 180, True)
            finally:
                chan.close()
        finally:
            cli.close()
    finally:
        srv.stop()


def test_vc_reliable_stream_recovers_under_20pct_loss_reorder_and_duplicates(tmp_path: Path) -> None:
    """Impaired UDP proxy injecting 20% packet drops, reordering, and duplicates must still complete TLS 1.3 + 12KB payload."""
    configs_rx: list[bytes] = []
    cfg_ev = threading.Event()

    sec = SecurityManager(identity_dir=tmp_path / "id")
    ident = generate_ephemeral_client_identity("Phone-Lossy-VC")
    sec.trust_client(ident[4], "Phone-Lossy-VC")

    srv = VcamTcpServer(
        host="127.0.0.1",
        port=_pick_free_tcp_udp_port(),
        callbacks=ClientCallbacks(on_video_config=lambda d: (configs_rx.append(d), cfg_ev.set())),
        security_manager=sec,
        enable_udp=True,
    )
    srv_port = srv.start()

    # Deterministic lossy/reordering/duplicating UDP relay sitting between client and server
    rng = random.Random(20261228)
    relay = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    relay.bind(("127.0.0.1", 0))
    relay.settimeout(0.05)
    relay_port = relay.getsockname()[1]
    stop_relay = threading.Event()
    client_addr_box: list[tuple] = []

    def _relay_loop() -> None:
        held: tuple[bytes, tuple] | None = None
        while not stop_relay.is_set():
            try:
                data, src = relay.recvfrom(2048)
            except TimeoutError:
                if held is not None:
                    relay.sendto(held[0], held[1])
                    held = None
                continue
            except OSError:
                break

            if src[1] != srv_port:
                client_addr_box[:] = [src]
                dst = ("127.0.0.1", srv_port)
            else:
                if not client_addr_box:
                    continue
                dst = client_addr_box[0]

            r = rng.random()
            if r < 0.20:
                # 20% drop
                continue
            if r < 0.35 and held is None:
                # Reorder by delaying one packet until next arrival
                held = (data, dst)
                continue
            relay.sendto(data, dst)
            if r > 0.85:
                # 15% duplicate
                relay.sendto(data, dst)
            if held is not None:
                relay.sendto(held[0], held[1])
                held = None

    relay_t = threading.Thread(target=_relay_loop, daemon=True)
    relay_t.start()

    try:
        cli = UdpReliableClient("127.0.0.1", relay_port, timeout=10.0)
        vc_sock = cli.connect()
        try:
            chan = _tls_handshake_over_vc(vc_sock, ident, expected_fp=sec.server_short_fingerprint)
            try:
                chan.sendall(
                    pack_frame(
                        MsgType.AUTH_HELLO,
                        json.dumps({"mode": "trusted", "device": "Phone-Lossy-VC", "dialed_port": relay_port}).encode("utf-8"),
                    )
                )
                ok_pkt = _recv_packet(chan, FrameParser(), [], timeout=8.0)
                assert ok_pkt is not None and json.loads(ok_pkt.payload.decode("utf-8"))["status"] == "ok"

                # Send a 12 KiB VIDEO_CONFIG spanning ~12 VC chunks across 20% loss + reordering
                big_cfg = bytes(((i * 19 + 3) & 0xFF) for i in range(12 * 1024))
                chan.sendall(pack_frame(MsgType.VIDEO_CONFIG, big_cfg))
                assert cfg_ev.wait(timeout=8.0), "12 KiB config failed to arrive under 20% loss"
                assert configs_rx[0] == big_cfg
            finally:
                chan.close()
        finally:
            cli.close()
    finally:
        stop_relay.set()
        relay.close()
        relay_t.join(timeout=1.0)
        srv.stop()
