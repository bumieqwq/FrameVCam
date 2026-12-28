//! ECDSA P-256 self-signed X.509v3 identity certificate generation and SPKI SHA-256 fingerprinting.

use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine as _};
use rcgen::{
    date_time_ymd, CertificateParams, DnType, ExtendedKeyUsagePurpose, IsCa, KeyPair,
    KeyUsagePurpose, PKCS_ECDSA_P256_SHA256,
};
use sha2::{Digest, Sha256};
use x509_parser::prelude::FromDer;
use zeroize::Zeroizing;

use crate::security::SecurityError;

#[derive(Clone)]
pub struct IdentityCert {
    pub cert_der: Vec<u8>,
    pub key_der: Zeroizing<Vec<u8>>,
    pub spki_sha256: [u8; 32],
}

impl IdentityCert {
    /// Compact 128-bit URL-safe Base64 fingerprint prefix (22 chars) for QR URIs (`fp=...`).
    pub fn short_fingerprint(&self) -> String {
        fingerprint_short_b64url(&self.spki_sha256)
    }

    /// Full 64-char lowercase hex SHA-256 of SubjectPublicKeyInfo for persistence & comparison.
    pub fn hex_fingerprint(&self) -> String {
        fingerprint_hex(&self.spki_sha256)
    }
}

/// Generate a self-signed ECDSA P-256 X.509v3 certificate suitable for TLS 1.3 mTLS.
pub fn generate_identity_cert(common_name: &str, is_client: bool) -> Result<IdentityCert, SecurityError> {
    let san = if is_client {
        vec!["vcam-client.local".to_string()]
    } else {
        vec![
            "localhost".to_string(),
            "127.0.0.1".to_string(),
            "::1".to_string(),
            "vcam-desktop.local".to_string(),
        ]
    };
    let mut params = CertificateParams::new(san).map_err(|e| SecurityError::Cert(e.to_string()))?;
    params.distinguished_name.push(DnType::CommonName, common_name);
    params.is_ca = IsCa::NoCa;
    params.key_usages = vec![KeyUsagePurpose::DigitalSignature];
    params.extended_key_usages = vec![if is_client {
        ExtendedKeyUsagePurpose::ClientAuth
    } else {
        ExtendedKeyUsagePurpose::ServerAuth
    }];
    params.not_before = date_time_ymd(2024, 1, 1);
    params.not_after = date_time_ymd(2045, 1, 1);

    let key_pair =
        KeyPair::generate_for(&PKCS_ECDSA_P256_SHA256).map_err(|e| SecurityError::Cert(e.to_string()))?;
    let cert = params
        .self_signed(&key_pair)
        .map_err(|e| SecurityError::Cert(e.to_string()))?;

    let cert_der = cert.der().to_vec();
    let key_der = Zeroizing::new(key_pair.serialize_der());
    let spki_sha256 = extract_spki_sha256(&cert_der)?;
    Ok(IdentityCert {
        cert_der,
        key_der,
        spki_sha256,
    })
}

/// Extract exact DER-encoded SubjectPublicKeyInfo (matching Android `cert.publicKey.encoded`)
/// and return its SHA-256 digest.
pub fn extract_spki_sha256(cert_der: &[u8]) -> Result<[u8; 32], SecurityError> {
    let (_, parsed) = x509_parser::certificate::X509Certificate::from_der(cert_der)
        .map_err(|e| SecurityError::Cert(format!("invalid X.509 DER: {e}")))?;
    let spki_raw = parsed.public_key().raw;
    let digest = Sha256::digest(spki_raw);
    let mut out = [0u8; 32];
    out.copy_from_slice(&digest);
    Ok(out)
}

pub fn fingerprint_short_b64url(spki_sha256: &[u8; 32]) -> String {
    URL_SAFE_NO_PAD.encode(&spki_sha256[..16])
}

pub fn fingerprint_hex(spki_sha256: &[u8; 32]) -> String {
    let mut s = String::with_capacity(64);
    for b in spki_sha256 {
        use std::fmt::Write as _;
        let _ = write!(&mut s, "{b:02x}");
    }
    s
}

/// Verify whether a candidate short (22-char base64url 128-bit) or full (64-char hex) fingerprint matches.
pub fn verify_fingerprint_match(expected_spki_sha256: &[u8; 32], candidate: &str) -> bool {
    let trimmed = candidate.trim();
    if trimmed.is_empty() {
        return false;
    }
    if trimmed.len() == 64 {
        let full = fingerprint_hex(expected_spki_sha256);
        return ct_eq(full.as_bytes(), trimmed.to_ascii_lowercase().as_bytes());
    }
    if let Ok(decoded) = URL_SAFE_NO_PAD.decode(trimmed) {
        if decoded.len() == 16 {
            return ct_eq(&expected_spki_sha256[..16], &decoded);
        }
        if decoded.len() == 32 {
            return ct_eq(expected_spki_sha256, &decoded);
        }
    }
    false
}

#[inline]
fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (&x, &y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}
