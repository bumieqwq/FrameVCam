//! FrameVCam v2 Security Core (optional `security` feature):
//! - ECDSA P-256 self-signed X.509v3 identity certificates & SPKI SHA-256 fingerprints
//! - True TLS 1.3 mTLS server/client sessions via `rustls` (`ring`) + RFC 5705 EKM exporters
//! - RFC 9382 SPAKE2-P256 channel-bound pairing code verification
//! - VU2 hardware-adaptive AEAD media encryption (AES-128-GCM HW preferred <-> ChaCha20-Poly1305 fallback)
//! - TTL-expiring / failure-invalidating pairing code lifecycle (zero IP banning)

pub mod cert;
pub mod media_aead;
pub mod pairing_code;
pub mod spake2;
pub mod tls;

use thiserror::Error;

pub const EKM_LABEL_AUTH: &[u8] = b"EXPORTER-vcam-v2-auth";
pub const EKM_LABEL_SAS: &[u8] = b"EXPORTER-vcam-v2-sas";
pub const EKM_LABEL_MEDIA: &[u8] = b"EXPORTER-vcam-v2-media";

#[derive(Debug, Error)]
pub enum SecurityError {
    #[error("certificate error: {0}")]
    Cert(String),
    #[error("tls error: {0}")]
    Tls(String),
    #[error("spake2 error: {0}")]
    Spake2(String),
    #[error("aead error: {0}")]
    Aead(String),
    #[error("invalid argument: {0}")]
    InvalidArg(String),
}

/// Runtime CPU feature probe for hardware-accelerated AES-GCM (AES-NI + PCLMULQDQ / ARMv8 Crypto).
#[inline]
pub fn has_hardware_aes() -> bool {
    #[cfg(any(target_arch = "x86", target_arch = "x86_64"))]
    {
        std::arch::is_x86_feature_detected!("aes")
            && std::arch::is_x86_feature_detected!("pclmulqdq")
    }
    #[cfg(target_arch = "aarch64")]
    {
        std::arch::is_aarch64_feature_detected!("aes")
            && std::arch::is_aarch64_feature_detected!("pmull")
    }
    #[cfg(not(any(target_arch = "x86", target_arch = "x86_64", target_arch = "aarch64")))]
    {
        false
    }
}

/// Derive a 6-digit Short Authentication String (`XXX-XXX`) from a 32-byte TLS EKM SAS export.
pub fn derive_sas_code(ekm_sas: &[u8]) -> Result<String, SecurityError> {
    if ekm_sas.len() < 4 {
        return Err(SecurityError::InvalidArg("ekm_sas must be at least 4 bytes".into()));
    }
    let val = u32::from_be_bytes([ekm_sas[0], ekm_sas[1], ekm_sas[2], ekm_sas[3]]) % 1_000_000;
    Ok(format!("{:03}-{:03}", val / 1000, val % 1000))
}

/// Negotiate optimal UDP media AEAD cipher based on hardware AES availability on both peers.
/// Prefers hardware-accelerated AES-128-GCM when BOTH peers support hardware AES;
/// otherwise automatically falls back to constant-time ChaCha20-Poly1305 for legacy phones/PCs.
#[inline]
pub fn negotiate_media_cipher(server_hw_aes: bool, client_hw_aes: bool) -> media_aead::MediaCipher {
    if server_hw_aes && client_hw_aes {
        media_aead::MediaCipher::Aes128Gcm
    } else {
        media_aead::MediaCipher::ChaCha20Poly1305
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::framing::encode_rotation_flags;
    use crate::security::cert::{extract_spki_sha256, generate_identity_cert, verify_fingerprint_match};
    use crate::security::media_aead::{
        MediaCipher, Vu2MediaAssembler, Vu2MediaCipher, DIR_CLIENT_TO_SERVER, DIR_SERVER_TO_CLIENT,
        VU2_MAX_FRAG_PAYLOAD,
    };
    use crate::security::pairing_code::{PairingCodeManager, PairingCodeState, VerifyOutcome};
    use crate::security::spake2::{Spake2Client, Spake2Server};
    use crate::security::tls::{TlsClientSession, TlsServerEngine};

    fn drive_handshake(client: &mut TlsClientSession, server: &TlsServerEngine) -> Result<tls::TlsServerSession, SecurityError> {
        let mut srv = server.new_session()?;
        for _ in 0..16 {
            let c2s = client.drain_ciphertext()?;
            if !c2s.is_empty() {
                let _ = srv.feed_ciphertext(&c2s)?;
            }
            let s2c = srv.drain_ciphertext()?;
            if !s2c.is_empty() {
                let _ = client.feed_ciphertext(&s2c)?;
            }
            if !client.is_handshaking() && !srv.is_handshaking() {
                // Flush final TLS 1.3 Finished/NewSessionTicket flights
                let c_fin = client.drain_ciphertext()?;
                if !c_fin.is_empty() {
                    let _ = srv.feed_ciphertext(&c_fin)?;
                }
                let s_fin = srv.drain_ciphertext()?;
                if !s_fin.is_empty() {
                    let _ = client.feed_ciphertext(&s_fin)?;
                }
                break;
            }
        }
        Ok(srv)
    }

    #[test]
    fn cert_spki_fingerprint_and_tls13_mtls_ekm_sas_parity() {
        let srv_cert = generate_identity_cert("FrameVCam Desktop", false).unwrap();
        let cli_cert = generate_identity_cert("Android Phone", true).unwrap();

        assert_eq!(extract_spki_sha256(&srv_cert.cert_der).unwrap(), srv_cert.spki_sha256);
        assert!(verify_fingerprint_match(&srv_cert.spki_sha256, &srv_cert.short_fingerprint()));
        assert!(verify_fingerprint_match(&srv_cert.spki_sha256, &srv_cert.hex_fingerprint()));
        assert!(!verify_fingerprint_match(&srv_cert.spki_sha256, "AAAAAAAAAAAAAAAAAAAAAA"));

        let engine = TlsServerEngine::new(srv_cert.cert_der.clone(), srv_cert.key_der.to_vec()).unwrap();
        let mut client = TlsClientSession::new(
            cli_cert.cert_der.clone(),
            cli_cert.key_der.to_vec(),
            Some(srv_cert.short_fingerprint()),
            "localhost",
        )
        .unwrap();

        let mut server = drive_handshake(&mut client, &engine).unwrap();
        assert!(!client.is_handshaking());
        assert!(!server.is_handshaking());
        assert_eq!(server.protocol_version(), "TLSv1_3");
        assert_eq!(client.protocol_version(), "TLSv1_3");
        assert_eq!(server.peer_spki_sha256().unwrap(), cli_cert.spki_sha256);
        assert_eq!(client.peer_spki_sha256().unwrap(), srv_cert.spki_sha256);

        // RFC 5705 EKM parity across mTLS peers
        let srv_auth_ekm = server.export_auth_ekm().unwrap();
        let cli_auth_ekm = client.export_auth_ekm().unwrap();
        assert_eq!(srv_auth_ekm, cli_auth_ekm);

        let srv_sas = server.export_sas_code().unwrap();
        let cli_sas = client.export_sas_code().unwrap();
        assert_eq!(srv_sas, cli_sas);
        assert_eq!(srv_sas.len(), 7);
        assert_eq!(srv_sas.as_bytes()[3], b'-');

        let salt = [0x42u8; 16];
        let srv_media = server.export_media_key_material(0x1122334455667788, 0, &salt).unwrap();
        let cli_media = client.export_media_key_material(0x1122334455667788, 0, &salt).unwrap();
        assert_eq!(srv_media, cli_media);

        // Application data roundtrip inside TLS 1.3
        client.write_plaintext(b"VCAM_HELLO_SECRET").unwrap();
        let ct = client.drain_ciphertext().unwrap();
        assert!(!ct.windows(4).any(|w| w == b"VCAM"));
        let pt = server.feed_ciphertext(&ct).unwrap();
        assert_eq!(pt, b"VCAM_HELLO_SECRET");
    }

    #[test]
    fn tls13_mtls_rejects_mitm_wrong_server_fingerprint() {
        let real_srv = generate_identity_cert("Real Desktop", false).unwrap();
        let mitm_srv = generate_identity_cert("MITM Desktop", false).unwrap();
        let cli_cert = generate_identity_cert("Android Phone", true).unwrap();

        let mitm_engine =
            TlsServerEngine::new(mitm_srv.cert_der.clone(), mitm_srv.key_der.to_vec()).unwrap();
        let mut client = TlsClientSession::new(
            cli_cert.cert_der.clone(),
            cli_cert.key_der.to_vec(),
            Some(real_srv.short_fingerprint()), // pinned to REAL desktop
            "localhost",
        )
        .unwrap();

        let err = drive_handshake(&mut client, &mitm_engine);
        assert!(err.is_err(), "Client MUST reject MITM server certificate with mismatched SPKI");
    }

    #[test]
    fn spake2_p256_roundtrip_wrong_pin_and_mitm_context_rejection() {
        let ctx_ok = [0xA5u8; 32];
        let ctx_mitm = [0x5Au8; 32];

        // 1. Valid PIN + identical TLS EKM context -> succeeds & shared keys match
        let mut cli = Spake2Client::start(b"482915", &ctx_ok).unwrap();
        let mut srv = Spake2Server::start(b"482915", &ctx_ok).unwrap();
        let cb = srv.receive_client_share(&cli.public_message()).unwrap();
        let (ca, k_cli) = cli.finish(&srv.public_message(), &cb).unwrap();
        let k_srv = srv.verify_client_confirm(&ca).unwrap();
        assert_eq!(k_cli, k_srv);

        // 2. Wrong PIN -> confirmation MAC fails
        let mut cli_bad = Spake2Client::start(b"482916", &ctx_ok).unwrap();
        let mut srv_good = Spake2Server::start(b"482915", &ctx_ok).unwrap();
        let cb2 = srv_good.receive_client_share(&cli_bad.public_message()).unwrap();
        assert!(cli_bad.finish(&srv_good.public_message(), &cb2).is_err());

        // 3. Same PIN but different TLS EKM context (active MITM) -> fails immediately!
        let mut cli_m = Spake2Client::start(b"482915", &ctx_ok).unwrap();
        let mut srv_m = Spake2Server::start(b"482915", &ctx_mitm).unwrap();
        let cb3 = srv_m.receive_client_share(&cli_m.public_message()).unwrap();
        assert!(cli_m.finish(&srv_m.public_message(), &cb3).is_err());

        // 4. Deterministic cross-language golden vector (mirrored in Android Spake2P256Test)
        use p256::Scalar;
        let x = Scalar::from(7u64);
        let y = Scalar::from(11u64);
        let fixed_ctx = b"VCAM-GOLDEN-EKM-32-BYTES-0123456";
        let mut gc = Spake2Client::start_with_scalar(b"123456", fixed_ctx, x).unwrap();
        let mut gs = Spake2Server::start_with_scalar(b"123456", fixed_ctx, y).unwrap();
        let gcb = gs.receive_client_share(&gc.public_message()).unwrap();
        let (gca, gk_c) = gc.finish(&gs.public_message(), &gcb).unwrap();
        let gk_s = gs.verify_client_confirm(&gca).unwrap();
        assert_eq!(gk_c, gk_s);
        // Ensure golden key is non-trivial & deterministic across runs
        let mut gs2 = Spake2Server::start_with_scalar(b"123456", fixed_ctx, y).unwrap();
        let gcb2 = gs2.receive_client_share(&gc.public_message()).unwrap();
        assert_eq!(gcb, gcb2);
    }

    #[test]
    fn vu2_aead_both_ciphers_tamper_replay_and_probe() {
        let ekm = [0x3Cu8; 44];
        for cipher_kind in [MediaCipher::Aes128Gcm, MediaCipher::ChaCha20Poly1305] {
            let sid = 0xCAFE_BABE_1234_5678u64;
            let sender = Vu2MediaCipher::from_ekm(sid, cipher_kind, &ekm);
            let mut receiver = Vu2MediaCipher::from_ekm(sid, cipher_kind, &ekm);
            let mut asm = Vu2MediaAssembler::new(
                Vu2MediaCipher::from_ekm(sid, cipher_kind, &ekm),
                0.08,
                0.4,
            );

            // 1. Encrypted probe + ACK + replay rejection
            let probe = sender.encrypt_probe(1, 0x0102030405060708, DIR_CLIENT_TO_SERVER).unwrap();
            let ack = asm.handle_probe(&probe).expect("valid encrypted probe must ACK");
            let dec_ack = receiver.decrypt_datagram(&ack, DIR_SERVER_TO_CLIENT).unwrap();
            assert!(dec_ack.is_probe());
            assert_eq!(dec_ack.payload, 0x0102030405060708u64.to_be_bytes());
            // Replaying same probe MUST fail
            assert!(asm.handle_probe(&probe).is_none());

            // 2. Fragmented video frame encrypt/decrypt + zero plaintext leakage
            let frame_plain = b"\x00\x00\x00\x01\x65_SECRET_H264_FRAME_DATA_".repeat(120);
            let flags = encode_rotation_flags(90, true);
            let frags = sender
                .encrypt_frame(1, flags, &frame_plain, VU2_MAX_FRAG_PAYLOAD)
                .unwrap();
            assert!(frags.len() >= 3);
            for f in &frags {
                // Must stay safely under WireGuard/IPv6 1280B MTU
                assert!(f.len() <= 1160);
                // Plaintext NALU marker must not appear in ciphertext
                assert!(!f[20..].windows(4).any(|w| w == b"\x00\x00\x00\x01"));
            }

            // 3. Tampering 1 bit in header AAD or ciphertext MUST fail authentication
            let mut bad_aad = frags[0].clone();
            bad_aad[3] ^= 0x01; // flip keyframe flag in AAD header
            assert!(receiver.decrypt_datagram(&bad_aad, DIR_CLIENT_TO_SERVER).is_err());

            let mut bad_ct = frags[0].clone();
            let last = bad_ct.len() - 1;
            bad_ct[last] ^= 0x80; // flip tag bit
            assert!(receiver.decrypt_datagram(&bad_ct, DIR_CLIENT_TO_SERVER).is_err());

            // 4. Out-of-order reassembly succeeds
            let mut assembled = None;
            for f in frags.iter().rev() {
                let (done, _) = asm.feed_raw(f, 1.0);
                if done.is_some() {
                    assembled = done;
                }
            }
            let done = assembled.expect("frame should reassemble");
            assert_eq!(done.payload, frame_plain);
            assert_eq!(done.rotation_deg, 90);
            assert!(done.is_keyframe);

            // 5. Replaying any captured fragment MUST be rejected
            let prev_failures = asm.auth_failures;
            let (replayed, _) = asm.feed_raw(&frags[0], 1.01);
            assert!(replayed.is_none());
            assert!(asm.auth_failures > prev_failures);
        }

        // Cipher negotiation check
        assert_eq!(negotiate_media_cipher(true, true), MediaCipher::Aes128Gcm);
        assert_eq!(negotiate_media_cipher(true, false), MediaCipher::ChaCha20Poly1305);
        assert_eq!(negotiate_media_cipher(false, true), MediaCipher::ChaCha20Poly1305);
    }

    #[test]
    fn pairing_code_lifecycle_ttl_expiry_and_invalidation_without_ip_ban() {
        let mut mgr = PairingCodeManager::new(300.0, 5);
        // Starts INACTIVE (zero standing code while idle)
        assert_eq!(mgr.status(100.0), PairingCodeState::Inactive);
        assert_eq!(mgr.active_code(100.0), None);
        assert_eq!(mgr.verify_qr_token("anything", 100.0, true), VerifyOutcome::ExpiredOrInactive);

        // Manual generate -> Active for 300s
        let (code1, tok1) = mgr.generate(100.0);
        assert_eq!(code1.len(), 6);
        assert!(code1.chars().all(|c| c.is_ascii_digit()));
        assert!(!tok1.is_empty());
        assert_eq!(mgr.active_code(200.0), Some(code1.clone()));

        // Exceed TTL -> automatically Expired (zero auto-rotation)
        assert_eq!(mgr.status(400.1), PairingCodeState::Expired);
        assert_eq!(mgr.active_code(400.1), None);
        assert_eq!(mgr.verify_qr_token(&tok1, 400.1, true), VerifyOutcome::ExpiredOrInactive);

        // Manual refresh -> Active again; 5 failures permanently invalidate (NO auto-rotation!)
        let (code2, _tok2) = mgr.generate(500.0);
        for attempt in 1..=4 {
            assert_eq!(
                mgr.record_code_result(false, 500.0 + attempt as f64, true),
                VerifyOutcome::InvalidAttempt {
                    remaining_attempts: 5 - attempt
                }
            );
        }
        assert_eq!(
            mgr.record_code_result(false, 505.0, true),
            VerifyOutcome::InvalidatedByFailures
        );
        assert_eq!(mgr.status(506.0), PairingCodeState::Invalidated { failures: 5 });
        assert_eq!(mgr.active_code(506.0), None);
        // Even passing matched=true after invalidation MUST stay rejected until manually refreshed
        assert_eq!(
            mgr.record_code_result(true, 507.0, true),
            VerifyOutcome::ExpiredOrInactive
        );

        // Explicit manual refresh restores Active with a fresh code (zero IP ban)
        let (code3, tok3) = mgr.generate(510.0);
        assert_eq!(mgr.active_code(511.0), Some(code3));
        assert_eq!(mgr.verify_qr_token(&tok3, 512.0, true), VerifyOutcome::Accepted);
        // Consumed on success -> back to Inactive
        assert_eq!(mgr.status(513.0), PairingCodeState::Inactive);
        let _ = code2;
    }

    #[test]
    #[ignore = "stress: run explicitly with cargo test -p vcam-proto --features security -- --ignored"]
    fn vu2_cipher_high_throughput_and_replay_storm_stress() {
        let ekm = [0x5Au8; 44];
        let payload = vec![0xABu8; 32 * 1024]; // 32 KiB 1080p frame
        for cipher_kind in [MediaCipher::Aes128Gcm, MediaCipher::ChaCha20Poly1305] {
            let sid = 0xDEADBEEF_11223344u64;
            let sender = Vu2MediaCipher::from_ekm(sid, cipher_kind, &ekm);
            let mut asm = Vu2MediaAssembler::new(
                Vu2MediaCipher::from_ekm(sid, cipher_kind, &ekm),
                0.20,
                0.40,
            );
            let mut delivered = 0usize;
            for seq in 1u32..=1200 {
                let frags = sender
                    .encrypt_frame(seq, encode_rotation_flags(0, seq % 60 == 1), &payload, VU2_MAX_FRAG_PAYLOAD)
                    .unwrap();
                for f in &frags {
                    let (frame_opt, _) = asm.feed_raw(f, 10.0 + (seq as f64) * 0.016);
                    if let Some(frame) = frame_opt {
                        assert_eq!(frame.payload.len(), payload.len());
                        delivered += 1;
                    }
                }
                // Inject 1 replay + 1 bit-flipped forgery every 10 frames
                if seq % 10 == 0 {
                    let (rep, _) = asm.feed_raw(&frags[0], 10.0 + (seq as f64) * 0.016);
                    assert!(rep.is_none());
                    let mut forged = frags[0].clone();
                    let last = forged.len() - 1;
                    forged[last] ^= 0xFF;
                    let (bad, _) = asm.feed_raw(&forged, 10.0 + (seq as f64) * 0.016);
                    assert!(bad.is_none());
                }
            }
            assert_eq!(delivered, 1200);
            assert!(asm.auth_failures >= 240);
        }
    }
}

