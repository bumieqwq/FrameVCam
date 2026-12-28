"""M2 Unit Test Gate: Rust vcam_core PyO3 security bindings (TLS 1.3 mTLS, SPAKE2, VU2 AEAD, PairingCode)."""

from __future__ import annotations

import pytest

from vcam_desktop.protocol.framing import encode_rotation_flags
from vcam_desktop.rust_bridge import get_rust_core


def _require_rust_security():
    rc = get_rust_core()
    if rc is None or not hasattr(rc, "RustTlsServerEngine"):
        pytest.skip("vcam_core security bindings not built in this environment")
    return rc


def _drive_tls_handshake(client, server) -> None:
    for _ in range(16):
        c2s = client.drain_ciphertext()
        if c2s:
            server.feed_ciphertext(c2s)
        s2c = server.drain_ciphertext()
        if s2c:
            client.feed_ciphertext(s2c)
        if not client.is_handshaking and not server.is_handshaking:
            c_fin = client.drain_ciphertext()
            if c_fin:
                server.feed_ciphertext(c_fin)
            s_fin = server.drain_ciphertext()
            if s_fin:
                client.feed_ciphertext(s_fin)
            break


def test_rust_py_tls13_mtls_ekm_sas_and_mitm_pin_rejection() -> None:
    rc = _require_rust_security()
    srv_cert, srv_key, srv_spki, srv_short, srv_hex = rc.rust_generate_identity_cert("FrameVCam PC", False)
    cli_cert, cli_key, cli_spki, cli_short, cli_hex = rc.rust_generate_identity_cert("Android Phone", True)

    assert len(srv_spki) == 32 and len(srv_hex) == 64 and len(srv_short) == 22
    assert rc.rust_verify_fingerprint_match(srv_spki, srv_short) is True
    assert rc.rust_verify_fingerprint_match(srv_spki, srv_hex) is True
    assert rc.rust_verify_fingerprint_match(srv_spki, cli_short) is False

    engine = rc.RustTlsServerEngine(srv_cert, srv_key)
    srv = engine.new_session()
    cli = rc.RustTlsClientSession(cli_cert, cli_key, srv_short, "localhost")
    _drive_tls_handshake(cli, srv)

    assert srv.protocol_version == "TLSv1_3"
    assert cli.protocol_version == "TLSv1_3"
    assert srv.peer_spki_sha256()[0] == cli_spki
    assert cli.peer_spki_sha256()[0] == srv_spki
    assert srv.export_auth_ekm() == cli.export_auth_ekm()
    assert srv.export_sas_code() == cli.export_sas_code()
    assert srv.export_media_key_material(42, 0, b"\x11" * 16) == cli.export_media_key_material(42, 0, b"\x11" * 16)

    # Mismatched pinned server fingerprint MUST fail handshake
    other_cert, other_key, _, _, _ = rc.rust_generate_identity_cert("MITM PC", False)
    mitm_engine = rc.RustTlsServerEngine(other_cert, other_key)
    mitm_srv = mitm_engine.new_session()
    pinned_cli = rc.RustTlsClientSession(cli_cert, cli_key, srv_short, "localhost")
    with pytest.raises(RuntimeError):
        _drive_tls_handshake(pinned_cli, mitm_srv)


def test_rust_py_spake2_vu2_aead_and_pairing_code_lifecycle() -> None:
    rc = _require_rust_security()
    ctx = b"\xAB" * 32

    c = rc.RustSpake2Client(b"731409", ctx)
    s = rc.RustSpake2Server(b"731409", ctx)
    cb = s.receive_client_share(c.public_message())
    ca, k_c = c.finish(s.public_message(), cb)
    k_s = s.verify_client_confirm(ca)
    assert k_c == k_s

    # Wrong PIN fails
    c_bad = rc.RustSpake2Client(b"731408", ctx)
    s2 = rc.RustSpake2Server(b"731409", ctx)
    cb2 = s2.receive_client_share(c_bad.public_message())
    with pytest.raises(ValueError):
        c_bad.finish(s2.public_message(), cb2)

    # VU2 AES-128-GCM & ChaCha20-Poly1305 roundtrip + replay rejection
    ekm = b"\x55" * 44
    for cname in ("aes128gcm", "chacha20poly1305"):
        sender = rc.RustVu2Cipher(0x123456789ABCDEF0, cname, ekm)
        asm = rc.RustVu2Assembler(0x123456789ABCDEF0, cname, ekm)
        probe = sender.encrypt_probe(1, 9999, 1)
        ack = asm.handle_probe(probe)
        assert ack is not None
        assert asm.handle_probe(probe) is None  # replay blocked

        payload = b"VCAM_TEST_NALU_" * 200
        frags = sender.encrypt_frame(1, encode_rotation_flags(180, True), payload)
        assert len(frags) >= 3
        done = None
        for pkt in frags:
            f, _ = asm.feed_raw(pkt, 1.0)
            if f is not None:
                done = f
        assert done is not None
        assert done[1] == payload and done[2] == 180 and done[3] is True

    # Pairing code TTL expiry & 5-failure permanent invalidation without IP banning
    mgr = rc.RustPairingCodeManager(300.0, 5)
    assert mgr.status(0.0)["state"] == "inactive"
    code, tok = mgr.generate(10.0)
    assert len(code) == 6 and len(tok) >= 20
    assert mgr.status(310.1)["state"] == "expired"

    mgr.generate(400.0)
    for i in range(4):
        state, rem = mgr.record_code_result(False, 401.0 + i)
        assert state == "invalid" and rem == 4 - i
    state5, _ = mgr.record_code_result(False, 405.0)
    assert state5 == "invalidated"
    assert mgr.status(406.0)["state"] == "invalidated"
    assert mgr.record_code_result(True, 407.0)[0] == "expired"  # stays dead until manual refresh!
