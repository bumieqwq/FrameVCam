"""M3 Critical Security Protocol Gate (Desktop E2E Loopback Tests).

Covers every mandatory security invariant of VCAM v2:
1. All 4 TLS 1.3 mTLS authorization paths (QR pin+token, 6-digit SPAKE2-P256, Desktop click-to-approve,
   and trusted paired-device auto-reconnect).
2. Pre-Auth Quarantine: unauthenticated / wrong-PIN / rejected peers NEVER evict or disrupt an active stream.
3. MITM rejection: QR fingerprint mismatch, SPAKE2 EKM mismatch, and SAS divergence.
4. User-revised anti-bruteforce lifecycle (NO IP ban): default inactive, TTL auto-expiry, permanent
   invalidation on 5 failures without auto-rotation, manual refresh recovery, and same-IP trusted immunity.
5. VU2 AEAD encrypted UDP media plane: probe echo, fragmented video delivery, 1-bit AAD/tag tamper drop,
   plaintext VU injection drop, and replay drop.
6. Ephemeral plaintext guardrails: default encrypted ON, loopback-only plaintext isolation, and automatic
   restoration to encrypted ON upon restart (never persisted to config.json).
7. Port-forwarded tunnel detection (`dialed_port != bound_port` -> `udp_port == 0`).
8. OBS local HTTP server DNS-rebinding & cross-origin `403` protection.
"""

from __future__ import annotations

import http.client
import json
from pathlib import Path
import random
import socket
import struct
import threading
import time

import pytest

from vcam_desktop.config import AppConfig, load_config, save_config
from vcam_desktop.net import (
    ClientCallbacks,
    PendingApproval,
    SecurityManager,
    VcamTcpServer,
    b64url_decode,
    b64url_encode,
    drive_client_tls_handshake,
    generate_ephemeral_client_identity,
)
from vcam_desktop.net.obs_stream_server import ObsStreamServer
from vcam_desktop.protocol import (
    FrameParser,
    HelloMessage,
    MsgType,
    encode_rotation_flags,
    pack_frame,
)
from vcam_desktop.rust_bridge import get_rust_core

rc = get_rust_core()
pytestmark = pytest.mark.skipif(
    rc is None or not hasattr(rc, "RustTlsServerEngine"),
    reason="vcam_core security bindings not built",
)


def _pick_free_tcp_udp_port(host: str = "127.0.0.1") -> int:
    """Pick a port free on both TCP and UDP (avoids Windows Hyper-V/WinNAT UDP exclusions)."""
    candidates = [0] * 12 + [random.randint(20000, 44000) for _ in range(48)]
    for cand in candidates:
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            u.bind((host, cand))
            port = int(u.getsockname()[1])
        except OSError:
            continue
        finally:
            u.close()
        t = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            t.bind((host, port))
            return port
        except OSError:
            continue
        finally:
            t.close()
    raise RuntimeError("Could not find a port free on both TCP and UDP")


def _recv_packet(chan, parser: FrameParser, pending: list, timeout: float = 4.0):
    if pending:
        return pending.pop(0)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        chan.settimeout(min(0.4, max(0.05, deadline - time.monotonic())))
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


def _connect_tls_client(
    port: int,
    ident: tuple[bytes, bytes, bytes, str, str],
    *,
    expected_fp: str | None = None,
):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(4.0)
    sock.connect(("127.0.0.1", port))
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        return drive_client_tls_handshake(
            sock,
            ident[0],
            ident[1],
            expected_server_fingerprint=expected_fp,
        )
    except Exception:
        sock.close()
        raise


def _auth_qr(chan, qr_token: str, device: str = "Phone-QR", dialed_port: int = 0) -> dict:
    parser = FrameParser()
    pending: list = []
    hello = {
        "mode": "qr",
        "device": device,
        "hw_aes": True,
        "dialed_port": dialed_port,
        "qr_token": qr_token,
    }
    chan.sendall(pack_frame(MsgType.AUTH_HELLO, json.dumps(hello).encode("utf-8")))
    pkt = _recv_packet(chan, parser, pending)
    assert pkt is not None and pkt.msg_type == MsgType.AUTH_RESULT
    return json.loads(pkt.payload.decode("utf-8"))


def _auth_spake2(
    chan,
    code: str,
    device: str = "Phone-PIN",
    *,
    dialed_port: int = 0,
    tamper_ekm: bool = False,
) -> dict:
    parser = FrameParser()
    pending: list = []
    ekm_auth = bytes(chan.tls_session.export_auth_ekm())
    if tamper_ekm:
        ekm_auth = bytes(b ^ 0xFF for b in ekm_auth)
    cli = rc.RustSpake2Client(code.encode("utf-8"), ekm_auth)
    hello = {
        "mode": "code_spake2",
        "device": device,
        "hw_aes": False,
        "dialed_port": dialed_port,
        "pa": b64url_encode(bytes(cli.public_message())),
    }
    chan.sendall(pack_frame(MsgType.AUTH_HELLO, json.dumps(hello).encode("utf-8")))
    pkt = _recv_packet(chan, parser, pending)
    assert pkt is not None
    if pkt.msg_type == MsgType.AUTH_RESULT:
        return json.loads(pkt.payload.decode("utf-8"))
    assert pkt.msg_type == MsgType.AUTH_STEP
    step = json.loads(pkt.payload.decode("utf-8"))
    try:
        ca, _k = cli.finish(b64url_decode(step["pb"]), b64url_decode(step["cb"]))
    except Exception:
        # Wrong PIN or MITM EKM mismatch: send zeroed confirm so server cleanly records failure
        ca = bytes(32)
    chan.sendall(pack_frame(MsgType.AUTH_STEP, json.dumps({"ca": b64url_encode(bytes(ca))}).encode("utf-8")))
    res_pkt = _recv_packet(chan, parser, pending)
    assert res_pkt is not None and res_pkt.msg_type == MsgType.AUTH_RESULT
    return json.loads(res_pkt.payload.decode("utf-8"))


def test_all_four_auth_flows_and_port_forward_udp_guard(tmp_path: Path):
    approvals: list[PendingApproval] = []
    approval_ev = threading.Event()
    sec_events: list[dict] = []

    def on_approval(req: PendingApproval) -> None:
        approvals.append(req)
        approval_ev.set()

    sec = SecurityManager(identity_dir=tmp_path / "id", on_approval_requested=on_approval)
    srv = VcamTcpServer(
        host="127.0.0.1",
        port=_pick_free_tcp_udp_port(),
        callbacks=ClientCallbacks(on_security_changed=lambda info: sec_events.append(info)),
        security_manager=sec,
        approval_timeout_sec=4.0,
    )
    port = srv.start()
    try:
        # 1. QR direct connect (pinned server FP + active QR token)
        _code, qr_tok = sec.generate_pairing_code()
        ident_qr = generate_ephemeral_client_identity("Phone-QR")
        c_qr = _connect_tls_client(port, ident_qr, expected_fp=sec.server_short_fingerprint)
        try:
            res_qr = _auth_qr(c_qr, qr_tok, device="Phone-QR", dialed_port=port)
            assert res_qr["status"] == "ok"
            assert res_qr["trusted_persisted"] is True
            assert res_qr["udp_port"] == srv.udp_port
            assert sec.is_trusted_client(ident_qr[4])
        finally:
            c_qr.close()

        # 2. Trusted reconnect works even after pairing code is revoked/inactive, and port-forward disables UDP
        sec.revoke_pairing_code()
        c_trust = _connect_tls_client(port, ident_qr, expected_fp=sec.server_short_fingerprint)
        try:
            # Simulate FRP port forward where client dials 23456 -> local `port`
            hello = {"mode": "approve", "device": "Phone-QR", "hw_aes": True, "dialed_port": port + 1000}
            c_trust.sendall(pack_frame(MsgType.AUTH_HELLO, json.dumps(hello).encode("utf-8")))
            pkt = _recv_packet(c_trust, FrameParser(), [])
            assert pkt is not None and pkt.msg_type == MsgType.AUTH_RESULT
            res_t = json.loads(pkt.payload.decode("utf-8"))
            assert res_t["status"] == "ok"
            assert res_t["udp_port"] == 0  # Port-forwarded TCP tunnel safely skips UDP
        finally:
            c_trust.close()

        # 3. 6-digit Connect Code via SPAKE2-P256 bound to TLS 1.3 EKM
        code, _tok = sec.generate_pairing_code()
        ident_pin = generate_ephemeral_client_identity("Phone-PIN")
        c_pin = _connect_tls_client(port, ident_pin)
        try:
            res_pin = _auth_spake2(c_pin, code, device="Phone-PIN", dialed_port=port)
            assert res_pin["status"] == "ok"
            assert res_pin["media_cipher"] == "chacha20poly1305"  # hw_aes=False forced ChaCha20 fallback
            assert sec.is_trusted_client(ident_pin[4])
        finally:
            c_pin.close()

        # 4a. Desktop Click-to-Approve ("once" does NOT persist trust)
        ident_once = generate_ephemeral_client_identity("Phone-Once")
        c_once = _connect_tls_client(port, ident_once)
        try:
            approval_ev.clear()
            parser = FrameParser()
            pending: list = []
            c_once.sendall(
                pack_frame(
                    MsgType.AUTH_HELLO,
                    json.dumps({"mode": "approve", "device": "Guest-Phone", "hw_aes": True}).encode("utf-8"),
                )
            )
            p_wait = _recv_packet(c_once, parser, pending)
            assert p_wait is not None and p_wait.msg_type == MsgType.AUTH_RESULT
            wait_obj = json.loads(p_wait.payload.decode("utf-8"))
            assert wait_obj["status"] == "pending_approval"
            assert approval_ev.wait(timeout=3.0)
            req = approvals[-1]
            # SAS on client & server MUST match verbatim
            assert req.sas_code == str(c_once.tls_session.export_sas_code())
            sec.resolve_approval(req.request_id, "once")

            p_ok = _recv_packet(c_once, parser, pending)
            assert p_ok is not None and p_ok.msg_type == MsgType.AUTH_RESULT
            ok_obj = json.loads(p_ok.payload.decode("utf-8"))
            assert ok_obj["status"] == "ok"
            assert ok_obj["trusted_persisted"] is False
            assert not sec.is_trusted_client(ident_once[4])
        finally:
            c_once.close()

        # 4b. Desktop Click-to-Approve ("reject" denies without trusting)
        ident_rej = generate_ephemeral_client_identity("Phone-Rej")
        c_rej = _connect_tls_client(port, ident_rej)
        try:
            approval_ev.clear()
            parser = FrameParser()
            pending = []
            c_rej.sendall(
                pack_frame(
                    MsgType.AUTH_HELLO,
                    json.dumps({"mode": "approve", "device": "Stranger", "hw_aes": False}).encode("utf-8"),
                )
            )
            _ = _recv_packet(c_rej, parser, pending)
            assert approval_ev.wait(timeout=3.0)
            sec.resolve_approval(approvals[-1].request_id, "reject")
            p_den = _recv_packet(c_rej, parser, pending)
            assert p_den is not None and p_den.msg_type == MsgType.AUTH_RESULT
            assert json.loads(p_den.payload.decode("utf-8"))["status"] == "rejected"
            assert not sec.is_trusted_client(ident_rej[4])
        finally:
            c_rej.close()
    finally:
        srv.stop()


def test_active_stream_never_preempted_by_unauthenticated_attackers(tmp_path: Path):
    frames_rx: list[bytes] = []
    frame_ev = threading.Event()
    disconnected_ev = threading.Event()
    approvals: list[PendingApproval] = []

    def on_approval(req: PendingApproval) -> None:
        approvals.append(req)
        req.resolve("reject")

    sec = SecurityManager(identity_dir=tmp_path / "id", on_approval_requested=on_approval)
    ident_legit = generate_ephemeral_client_identity("Legit-Phone")
    sec.trust_client(ident_legit[4], "Legit-Phone")

    def on_frame(payload: bytes, _rot: int, _kf: bool) -> None:
        frames_rx.append(payload)
        if len(frames_rx) >= 2:
            frame_ev.set()

    srv = VcamTcpServer(
        host="127.0.0.1",
        port=0,
        callbacks=ClientCallbacks(
            on_video_frame=on_frame,
            on_disconnected=lambda _peer: disconnected_ev.set(),
        ),
        security_manager=sec,
    )
    port = srv.start()
    try:
        # Establish legitimate encrypted stream
        legit = _connect_tls_client(port, ident_legit)
        try:
            legit.sendall(
                pack_frame(
                    MsgType.AUTH_HELLO,
                    json.dumps({"mode": "trusted", "device": "Legit-Phone", "hw_aes": True}).encode("utf-8"),
                )
            )
            pkt = _recv_packet(legit, FrameParser(), [])
            assert pkt is not None and json.loads(pkt.payload.decode("utf-8"))["status"] == "ok"
            legit.sendall(pack_frame(MsgType.HELLO, HelloMessage(device="Legit-Phone").to_bytes()))
            legit.sendall(pack_frame(MsgType.VIDEO_FRAME, b"\x00\x00\x00\x01\x65frame1", flags=1))

            # Attack 1: Raw plaintext VCAM frame attempt
            raw_s = socket.create_connection(("127.0.0.1", port), timeout=2.0)
            raw_s.sendall(pack_frame(MsgType.HELLO, HelloMessage(device="Plain-Attacker").to_bytes()))
            raw_s.close()

            # Attack 2: TLS client with wrong SPAKE2 PIN
            sec.generate_pairing_code()
            bad_pin_id = generate_ephemeral_client_identity("Pin-Attacker")
            c_bad = _connect_tls_client(port, bad_pin_id)
            res_bad = _auth_spake2(c_bad, "000000", device="Pin-Attacker")
            assert res_bad["status"] in ("rejected", "code_expired")
            c_bad.close()

            # Attack 3: Stranger requesting approval -> Desktop rejects (and sees will_replace_device!)
            stranger_id = generate_ephemeral_client_identity("Stranger")
            c_str = _connect_tls_client(port, stranger_id)
            p_str = FrameParser()
            pend_str: list = []
            c_str.sendall(
                pack_frame(
                    MsgType.AUTH_HELLO,
                    json.dumps({"mode": "approve", "device": "Stranger", "hw_aes": False}).encode("utf-8"),
                )
            )
            _ = _recv_packet(c_str, p_str, pend_str)
            p_den = _recv_packet(c_str, p_str, pend_str)
            assert p_den is not None and json.loads(p_den.payload.decode("utf-8"))["status"] == "rejected"
            c_str.close()

            # Verify approval prompt explicitly warned it would replace Legit-Phone
            assert approvals and approvals[-1].will_replace_device

            # Legitimate client MUST STILL BE CONNECTED and able to deliver frame #2!
            assert not disconnected_ev.is_set()
            legit.sendall(pack_frame(MsgType.VIDEO_FRAME, b"\x00\x00\x00\x01\x41frame2", flags=0))
            assert frame_ev.wait(timeout=3.0)
            assert len(frames_rx) == 2
            assert not disconnected_ev.is_set()
        finally:
            legit.close()
    finally:
        srv.stop()


def test_mitm_pin_spake2_ekm_and_sas_divergence(tmp_path: Path):
    sec = SecurityManager(identity_dir=tmp_path / "id")
    srv = VcamTcpServer(host="127.0.0.1", port=0, security_manager=sec)
    port = srv.start()
    try:
        # 1. QR fingerprint mismatch aborts TLS handshake
        other_srv = generate_ephemeral_client_identity("Other-PC")
        cli_id = generate_ephemeral_client_identity("Phone")
        with pytest.raises(Exception):
            _connect_tls_client(port, cli_id, expected_fp=other_srv[3])

        # 2. SPAKE2 with mismatched TLS EKM context (simulating active MITM proxy) fails even with EXACT code
        code, _tok = sec.generate_pairing_code()
        c = _connect_tls_client(port, cli_id)
        try:
            res = _auth_spake2(c, code, tamper_ekm=True)
            assert res["status"] == "rejected"
        finally:
            c.close()

        # 3. SAS divergence between two independent TLS sessions (MITM leg A vs leg B)
        mitm_sec = SecurityManager(identity_dir=tmp_path / "mitm")
        mitm_srv = VcamTcpServer(host="127.0.0.1", port=0, security_manager=mitm_sec)
        mitm_port = mitm_srv.start()
        try:
            c_real = _connect_tls_client(port, cli_id)
            c_mitm = _connect_tls_client(mitm_port, cli_id)
            try:
                assert c_real.tls_session.export_sas_code() != c_mitm.tls_session.export_sas_code()
            finally:
                c_real.close()
                c_mitm.close()
        finally:
            mitm_srv.stop()
    finally:
        srv.stop()


def test_pairing_code_five_fail_invalidation_ttl_expiry_and_no_ip_ban(tmp_path: Path):
    # Short TTL check + 5-failure permanent invalidation without IP banning
    sec = SecurityManager(identity_dir=tmp_path / "id", pairing_ttl_sec=300.0, pairing_max_failures=5)
    trusted_id = generate_ephemeral_client_identity("Trusted-Same-IP")
    sec.trust_client(trusted_id[4], "Trusted-Same-IP")

    srv = VcamTcpServer(host="127.0.0.1", port=0, security_manager=sec)
    port = srv.start()
    try:
        # Default state MUST be inactive -> rejects SPAKE2 with code_expired
        assert sec.pairing_code_status()["state"] == "inactive"
        att_id = generate_ephemeral_client_identity("Attacker")
        c0 = _connect_tls_client(port, att_id)
        try:
            assert _auth_spake2(c0, "123456")["status"] == "code_expired"
        finally:
            c0.close()

        # Generate code and check TTL auto-expiry at t + 301s
        code, _tok = sec.generate_pairing_code(now_sec=100.0)
        assert sec.pairing_code_status(now_sec=100.0)["state"] == "active"
        assert sec.pairing_code_status(now_sec=401.0)["state"] == "expired"

        # Generate fresh live code and hammer 5 wrong PINs from 127.0.0.1
        live_code, _ = sec.generate_pairing_code()
        wrong_code = "000000" if live_code != "000000" else "999999"
        for attempt in range(1, 6):
            c = _connect_tls_client(port, att_id)
            try:
                res = _auth_spake2(c, wrong_code)
                if attempt < 5:
                    assert res["status"] == "rejected"
                    assert res["remaining_attempts"] == 5 - attempt
                else:
                    assert res["status"] == "code_expired"
            finally:
                c.close()

        assert sec.pairing_code_status()["state"] == "invalidated"
        assert sec.active_pairing_code() is None

        # Even sending the PREVIOUSLY CORRECT code MUST fail until user manually clicks Refresh
        c_late = _connect_tls_client(port, att_id)
        try:
            assert _auth_spake2(c_late, live_code)["status"] == "code_expired"
        finally:
            c_late.close()

        # NO IP BAN: trusted device from the SAME IP 127.0.0.1 still connects immediately!
        c_trust = _connect_tls_client(port, trusted_id)
        try:
            c_trust.sendall(
                pack_frame(MsgType.AUTH_HELLO, json.dumps({"mode": "trusted", "device": "Trusted"}).encode("utf-8"))
            )
            pkt = _recv_packet(c_trust, FrameParser(), [])
            assert pkt is not None and json.loads(pkt.payload.decode("utf-8"))["status"] == "ok"
        finally:
            c_trust.close()

        # Manual refresh immediately restores code auth from the SAME IP 127.0.0.1!
        fresh_code, _ = sec.generate_pairing_code()
        c_new = _connect_tls_client(port, generate_ephemeral_client_identity("New-Phone"))
        try:
            assert _auth_spake2(c_new, fresh_code)["status"] == "ok"
        finally:
            c_new.close()
    finally:
        srv.stop()


def test_vu2_encrypted_udp_probe_delivery_tamper_plaintext_and_replay_rejection(tmp_path: Path):
    frames_rx: list[tuple[bytes, int, bool]] = []
    frame_ev = threading.Event()

    sec = SecurityManager(identity_dir=tmp_path / "id")
    ident = generate_ephemeral_client_identity("Phone-VU2")
    sec.trust_client(ident[4], "Phone-VU2")

    def on_frame(payload: bytes, rot: int, kf: bool) -> None:
        frames_rx.append((payload, rot, kf))
        frame_ev.set()

    srv = VcamTcpServer(
        host="127.0.0.1",
        port=_pick_free_tcp_udp_port(),
        callbacks=ClientCallbacks(on_video_frame=on_frame),
        security_manager=sec,
        enable_udp=True,
    )
    port = srv.start()
    try:
        chan = _connect_tls_client(port, ident)
        try:
            chan.sendall(
                pack_frame(
                    MsgType.AUTH_HELLO,
                    json.dumps({"mode": "trusted", "device": "Phone-VU2", "hw_aes": True, "dialed_port": port}).encode("utf-8"),
                )
            )
            pkt = _recv_packet(chan, FrameParser(), [])
            assert pkt is not None
            ok = json.loads(pkt.payload.decode("utf-8"))
            assert ok["status"] == "ok"
            udp_port = int(ok["udp_port"])
            assert udp_port > 0
            sid = int(ok["session_id"])
            cipher_name = str(ok["media_cipher"])
            cipher_id = 0 if cipher_name == "aes128gcm" else 1
            salt16 = b64url_decode(str(ok["server_salt"]))
            ekm_media = bytes(chan.tls_session.export_media_key_material(sid, cipher_id, salt16))
            vu2 = rc.RustVu2Cipher(sid, cipher_name, ekm_media)

            udp_cli = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            udp_cli.settimeout(2.0)
            try:
                # 1. Encrypted VU2 probe roundtrip
                probe_tok = 0x1122334455667788
                probe_pkt = bytes(vu2.encrypt_probe(1, probe_tok, 1))
                udp_cli.sendto(probe_pkt, ("127.0.0.1", udp_port))
                echo_raw, _ = udp_cli.recvfrom(256)
                sid_e, _seq_e, _fidx_e, fcnt_e, _flags_e, pl_e = vu2.decrypt_datagram(echo_raw, 2)
                assert sid_e == sid
                assert fcnt_e == 0
                assert struct.unpack(">Q", bytes(pl_e))[0] == probe_tok

                # 2. Tampered AAD + tampered tag + legacy plaintext "VU" injection MUST ALL drop
                payload = bytes(((i * 37 + 13) & 0xFF) for i in range(2800))
                flags = encode_rotation_flags(90, keyframe=True)
                frags = [bytes(f) for f in vu2.encrypt_frame(10, flags, payload, 1080)]
                assert len(frags) == 3

                bad_aad = bytearray(frags[0])
                bad_aad[3] ^= 0x01
                udp_cli.sendto(bytes(bad_aad), ("127.0.0.1", udp_port))

                bad_tag = bytearray(frags[0])
                bad_tag[-1] ^= 0x80
                udp_cli.sendto(bytes(bad_tag), ("127.0.0.1", udp_port))

                legacy_plain = b"VU" + struct.pack(">HHIHHH", 1, 1, 99, 0, 1, 4) + b"EVIL"
                udp_cli.sendto(legacy_plain, ("127.0.0.1", udp_port))

                # 3. Genuine VU2 fragmented frame delivers intact
                for f in frags:
                    udp_cli.sendto(f, ("127.0.0.1", udp_port))
                assert frame_ev.wait(timeout=3.0)
                assert len(frames_rx) == 1
                assert frames_rx[0] == (payload, 90, True)
                assert srv.udp_server.vu2_auth_failures >= 2

                # 4. Replay of exact same frame seq=10 MUST be silently dropped
                frame_ev.clear()
                for f in frags:
                    udp_cli.sendto(f, ("127.0.0.1", udp_port))
                # Send seq=11 to synchronize receipt and prove seq=10 was NOT re-delivered
                payload2 = b"\x00\x00\x00\x01\x41second-frame"
                for f in vu2.encrypt_frame(11, 0, payload2, 1080):
                    udp_cli.sendto(bytes(f), ("127.0.0.1", udp_port))
                assert frame_ev.wait(timeout=3.0)
                assert len(frames_rx) == 2
                assert frames_rx[1][0] == payload2
            finally:
                udp_cli.close()
        finally:
            chan.close()
    finally:
        srv.stop()


def test_ephemeral_plaintext_policy_resets_on_restart_and_isolates_loopback(tmp_path: Path):
    id_dir = tmp_path / "id"
    sec = SecurityManager(identity_dir=id_dir)
    assert sec.encryption_enabled is True
    assert sec.loopback_plaintext_allowed is False
    assert sec.is_plaintext_allowed_for_ip("127.0.0.1") is False
    assert sec.is_plaintext_allowed_for_ip("192.0.2.10") is False

    # Enable loopback-only plaintext: 127.0.0.1 & ::1 allowed, LAN/WAN IP STILL blocked!
    sec.set_loopback_plaintext_allowed(True)
    assert sec.is_plaintext_allowed_for_ip("127.0.0.1") is True
    assert sec.is_plaintext_allowed_for_ip("::1") is True
    assert sec.is_plaintext_allowed_for_ip("192.0.2.10") is False

    # Verify live loopback plaintext accepted when loopback toggle is ON
    hello_ev = threading.Event()
    srv = VcamTcpServer(
        host="127.0.0.1",
        port=0,
        callbacks=ClientCallbacks(on_hello=lambda _m: hello_ev.set()),
        security_manager=sec,
    )
    port = srv.start()
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        try:
            s.sendall(pack_frame(MsgType.HELLO, HelloMessage(device="USB-Plain").to_bytes()))
            assert hello_ev.wait(timeout=3.0)
        finally:
            s.close()
    finally:
        srv.stop()

    # Enable global plaintext, then simulate software restart (new SecurityManager on same identity_dir)
    sec.set_encryption_enabled(False)
    assert sec.is_plaintext_allowed_for_ip("192.0.2.10") is True

    restarted = SecurityManager(identity_dir=id_dir)
    assert restarted.encryption_enabled is True
    assert restarted.loopback_plaintext_allowed is False
    assert restarted.is_plaintext_allowed_for_ip("127.0.0.1") is False
    assert restarted.is_plaintext_allowed_for_ip("192.0.2.10") is False
    assert restarted.server_hex_fingerprint == sec.server_hex_fingerprint  # Identity persisted, plaintext DID NOT

    # Also verify AppConfig serialization contains NO plaintext persistence field
    cfg_path = tmp_path / "config.json"
    save_config(AppConfig(), cfg_path)
    raw_cfg = cfg_path.read_text(encoding="utf-8")
    assert "encryption_enabled" not in raw_cfg
    assert "loopback_plaintext" not in raw_cfg
    _ = load_config(cfg_path)


def test_obs_http_server_blocks_dns_rebinding_and_foreign_origin():
    obs = ObsStreamServer(get_cropped_frame=lambda: None, host="127.0.0.1")
    port = obs.start(port=0)
    try:
        # 1. Legitimate localhost Host -> 200 OK
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
        conn.request("GET", "/view", headers={"Host": f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        assert resp.status == 200
        conn.close()

        # 2. DNS-rebinding attack with foreign Host -> 403 Forbidden
        conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
        conn2.request("GET", "/view", headers={"Host": "attacker.example:19100"})
        resp2 = conn2.getresponse()
        assert resp2.status == 403
        conn2.close()

        # 3. Cross-origin browser request with foreign Origin -> 403 Forbidden
        conn3 = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
        conn3.request(
            "GET",
            "/view",
            headers={"Host": f"127.0.0.1:{port}", "Origin": "https://evil.example"},
        )
        resp3 = conn3.getresponse()
        assert resp3.status == 403
        conn3.close()
    finally:
        obs.stop()


def test_desktop_to_phone_encryption_auto_sync_channels(tmp_path: Path):
    from vcam_desktop.protocol import parse_connect_uri_v2

    sec = SecurityManager(identity_dir=tmp_path / "id")
    ident = generate_ephemeral_client_identity("Sync-Phone")
    sec.trust_client(ident[4], "Sync-Phone")

    # 1. QR v2 URI automatically tracks Desktop's encryption policy per target host
    sec.generate_pairing_code()
    uri_enc = sec.build_v2_connect_uri("192.0.2.10", 9000)
    parsed_enc = parse_connect_uri_v2(uri_enc)
    assert parsed_enc is not None and parsed_enc.encrypted is True and parsed_enc.fingerprint == sec.server_short_fingerprint

    sec.set_loopback_plaintext_allowed(True)
    uri_lb = sec.build_v2_connect_uri("127.0.0.1", 9000)
    parsed_lb = parse_connect_uri_v2(uri_lb)
    assert parsed_lb is not None and parsed_lb.encrypted is False and parsed_lb.fingerprint == ""
    # Non-loopback host stays encrypted in QR even when loopback plaintext is ON
    uri_lan = sec.build_v2_connect_uri("192.0.2.10", 9000)
    parsed_lan = parse_connect_uri_v2(uri_lan)
    assert parsed_lan is not None and parsed_lan.encrypted is True
    sec.set_loopback_plaintext_allowed(False)

    srv = VcamTcpServer(host="127.0.0.1", port=0, security_manager=sec, enable_udp=False)
    port = srv.start()
    try:
        # 2. Plaintext client -> encrypted server receives AUTH_RESULT(encryption_required)
        s_plain = socket.create_connection(("127.0.0.1", port), timeout=3.0)
        try:
            s_plain.settimeout(2.0)
            s_plain.sendall(pack_frame(MsgType.HELLO, HelloMessage(device="Stale-Plain").to_bytes()))
            p_plain = FrameParser()
            got_req = False
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not got_req:
                chunk = s_plain.recv(4096)
                if not chunk:
                    break
                for pkt in p_plain.feed(chunk):
                    if pkt.msg_type == MsgType.AUTH_RESULT:
                        obj = json.loads(pkt.payload.decode("utf-8"))
                        if obj.get("status") == "encryption_required":
                            got_req = True
            assert got_req, "Expected encryption_required sync frame for plaintext client"
        finally:
            s_plain.close()

        # 3. TLS client -> server in loopback plaintext mode receives AUTH_RESULT(sync_plaintext) inside TLS
        sec.set_loopback_plaintext_allowed(True)
        c_tls = _connect_tls_client(port, ident, expected_fp=sec.server_short_fingerprint)
        try:
            c_tls.sendall(pack_frame(MsgType.AUTH_HELLO, json.dumps({"mode": "trusted", "device": "Sync-Phone"}).encode("utf-8")))
            pkt = _recv_packet(c_tls, FrameParser(), [])
            assert pkt is not None and pkt.msg_type == MsgType.AUTH_RESULT
            sync_obj = json.loads(pkt.payload.decode("utf-8"))
            assert sync_obj["status"] == "sync_plaintext"
            assert sync_obj["encrypted"] is False
            assert sync_obj["scope"] == "loopback"
        finally:
            c_tls.close()
        sec.set_loopback_plaintext_allowed(False)

        # 4. Live runtime policy change while streaming pushes CONTROL(set_encryption_mode) to phone
        c_live = _connect_tls_client(port, ident, expected_fp=sec.server_short_fingerprint)
        try:
            c_live.sendall(pack_frame(MsgType.AUTH_HELLO, json.dumps({"mode": "trusted", "device": "Sync-Phone"}).encode("utf-8")))
            ok_pkt = _recv_packet(c_live, FrameParser(), [])
            assert ok_pkt is not None and json.loads(ok_pkt.payload.decode("utf-8"))["status"] == "ok"

            # Wait until server promoted session, then toggle loopback plaintext ON and notify
            sec.set_loopback_plaintext_allowed(True)
            pushed = srv.notify_encryption_policy_changed()
            assert pushed is True
            ctrl_pkt = _recv_packet(c_live, FrameParser(), [])
            assert ctrl_pkt is not None and ctrl_pkt.msg_type == MsgType.CONTROL
            ctrl_obj = json.loads(ctrl_pkt.payload.decode("utf-8"))
            assert ctrl_obj == {"cmd": "set_encryption_mode", "encrypted": False}
        finally:
            c_live.close()
    finally:
        srv.stop()


def test_proxy_rewritten_loopback_peer_never_downgrades_and_vu2_accepts_nat_drift(tmp_path: Path):
    """Guard KCP/QUIC transparent proxy compatibility:
    1) Local proxy rewriting TCP peer_ip to 127.0.0.1 with client_target_loopback=False MUST NOT
       trigger loopback plaintext downgrade (neither during auth nor live policy toggle).
    2) Encrypted VU2 UDP authenticated by 128-bit AEAD MUST succeed even when UDP source IP differs
       from TCP proxy peer IP, while tampered packets still drop.
    """
    frames_rx: list[tuple[bytes, int, bool]] = []
    frame_ev = threading.Event()

    sec = SecurityManager(identity_dir=tmp_path / "id")
    ident = generate_ephemeral_client_identity("Phone-Proxy")
    sec.trust_client(ident[4], "Phone-Proxy")
    sec.set_loopback_plaintext_allowed(True)

    srv = VcamTcpServer(
        host="127.0.0.1",
        port=_pick_free_tcp_udp_port(),
        callbacks=ClientCallbacks(on_video_frame=lambda pl, rot, kf: (frames_rx.append((pl, rot, kf)), frame_ev.set())),
        security_manager=sec,
        enable_udp=True,
    )
    port = srv.start()
    try:
        chan = _connect_tls_client(port, ident, expected_fp=sec.server_short_fingerprint)
        try:
            # TCP arrived from 127.0.0.1, but phone actually dialed a remote tunnel IP!
            chan.sendall(
                pack_frame(
                    MsgType.AUTH_HELLO,
                    json.dumps(
                        {
                            "mode": "trusted",
                            "device": "Phone-Proxy",
                            "hw_aes": True,
                            "dialed_port": port,
                            "client_target_loopback": False,
                        }
                    ).encode("utf-8"),
                )
            )
            pkt = _recv_packet(chan, FrameParser(), [])
            assert pkt is not None and pkt.msg_type == MsgType.AUTH_RESULT
            ok = json.loads(pkt.payload.decode("utf-8"))
            # MUST remain encrypted ("ok"), NEVER "sync_plaintext"!
            assert ok["status"] == "ok", f"Unexpected downgrade over local proxy: {ok}"

            # Live toggle of loopback plaintext must ALSO NOT downgrade proxied remote peer
            assert srv.notify_encryption_policy_changed() is False

            # Simulate NAT/proxy IP mismatch on UDP server by setting an unrelated expected_peer_ip
            srv.udp_server._expected_peer_ip = "203.0.113.99"

            udp_port = int(ok["udp_port"])
            sid = int(ok["session_id"])
            cipher_name = str(ok["media_cipher"])
            cipher_id = 0 if cipher_name == "aes128gcm" else 1
            salt16 = b64url_decode(str(ok["server_salt"]))
            ekm_media = bytes(chan.tls_session.export_media_key_material(sid, cipher_id, salt16))
            vu2 = rc.RustVu2Cipher(sid, cipher_name, ekm_media)

            udp_cli = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            udp_cli.settimeout(2.0)
            try:
                # 1. Valid AEAD probe from 127.0.0.1 != 203.0.113.99 MUST succeed
                probe_tok = 0xAABBCCDDEEFF0011
                udp_cli.sendto(bytes(vu2.encrypt_probe(1, probe_tok, 1)), ("127.0.0.1", udp_port))
                echo_raw, _ = udp_cli.recvfrom(256)
                _sid_e, _seq_e, _fidx_e, fcnt_e, _flags_e, pl_e = vu2.decrypt_datagram(echo_raw, 2)
                assert fcnt_e == 0 and struct.unpack(">Q", bytes(pl_e))[0] == probe_tok

                # 2. Tampered AEAD frame from different IP MUST still drop
                payload = b"\x00\x00\x00\x01\x65nat-drifted-vu2-frame"
                frags = [bytes(f) for f in vu2.encrypt_frame(5, encode_rotation_flags(0, keyframe=True), payload, 1080)]
                bad = bytearray(frags[0])
                bad[-1] ^= 0xFF
                udp_cli.sendto(bytes(bad), ("127.0.0.1", udp_port))

                # 3. Genuine AEAD frame delivers intact despite different source IP
                for f in frags:
                    udp_cli.sendto(f, ("127.0.0.1", udp_port))
                assert frame_ev.wait(timeout=3.0)
                assert frames_rx[0][0] == payload
                assert srv.udp_server.vu2_auth_failures >= 1
            finally:
                udp_cli.close()
        finally:
            chan.close()
    finally:
        srv.stop()

