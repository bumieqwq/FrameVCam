//! True TLS 1.3 mTLS Server & Client state machines backed by `rustls` 0.23 (`ring`)
//! with custom X.509 SPKI verification and RFC 5705 / RFC 8446 Keying Material Exporters.

use std::io::{Cursor, Read, Write};
use std::sync::Arc;

use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::crypto::{verify_tls12_signature, verify_tls13_signature, CryptoProvider};
use rustls::pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer, ServerName, UnixTime};
use rustls::server::danger::{ClientCertVerified, ClientCertVerifier};
use rustls::{
    ClientConfig, ClientConnection, DigitallySignedStruct, DistinguishedName, Error as TlsError,
    ServerConfig, ServerConnection, SignatureScheme,
};

use crate::security::cert::{extract_spki_sha256, verify_fingerprint_match};
use crate::security::{
    derive_sas_code, SecurityError, EKM_LABEL_AUTH, EKM_LABEL_MEDIA, EKM_LABEL_SAS,
};

/// Accepts any syntactically valid self-signed client certificate whose private key possession
/// is proven during TLS 1.3 CertificateVerify; higher-level trust (paired DB / QR / SPAKE2 /
/// Desktop click-to-approve) is enforced in the Pre-Auth quarantine state machine.
#[derive(Debug)]
struct MtlsAnyValidClientCertVerifier {
    provider: Arc<CryptoProvider>,
}

impl MtlsAnyValidClientCertVerifier {
    fn new(provider: Arc<CryptoProvider>) -> Self {
        Self { provider }
    }
}

impl ClientCertVerifier for MtlsAnyValidClientCertVerifier {
    fn root_hint_subjects(&self) -> &[DistinguishedName] {
        &[]
    }

    fn verify_client_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        _intermediates: &[CertificateDer<'_>],
        _now: UnixTime,
    ) -> Result<ClientCertVerified, TlsError> {
        extract_spki_sha256(end_entity.as_ref())
            .map_err(|_| TlsError::InvalidCertificate(rustls::CertificateError::BadEncoding))?;
        Ok(ClientCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, TlsError> {
        verify_tls12_signature(
            message,
            cert,
            dss,
            &self.provider.signature_verification_algorithms,
        )
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, TlsError> {
        verify_tls13_signature(
            message,
            cert,
            dss,
            &self.provider.signature_verification_algorithms,
        )
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.provider
            .signature_verification_algorithms
            .supported_schemes()
    }

    fn client_auth_mandatory(&self) -> bool {
        true
    }
}

/// Verifies a self-signed server certificate via optional SPKI SHA-256 pin plus mandatory
/// cryptographic TLS 1.3 handshake signature verification.
#[derive(Debug)]
struct PinnedSelfSignedServerVerifier {
    provider: Arc<CryptoProvider>,
    expected_fingerprint: Option<String>,
}

impl ServerCertVerifier for PinnedSelfSignedServerVerifier {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        _intermediates: &[CertificateDer<'_>],
        _server_name: &ServerName<'_>,
        _ocsp_response: &[u8],
        _now: UnixTime,
    ) -> Result<ServerCertVerified, TlsError> {
        let spki = extract_spki_sha256(end_entity.as_ref())
            .map_err(|_| TlsError::InvalidCertificate(rustls::CertificateError::BadEncoding))?;
        if let Some(ref expected) = self.expected_fingerprint {
            if !verify_fingerprint_match(&spki, expected) {
                return Err(TlsError::InvalidCertificate(
                    rustls::CertificateError::NotValidForName,
                ));
            }
        }
        Ok(ServerCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, TlsError> {
        verify_tls12_signature(
            message,
            cert,
            dss,
            &self.provider.signature_verification_algorithms,
        )
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, TlsError> {
        verify_tls13_signature(
            message,
            cert,
            dss,
            &self.provider.signature_verification_algorithms,
        )
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.provider
            .signature_verification_algorithms
            .supported_schemes()
    }
}

/// Reusable TLS 1.3 mTLS ServerConfig factory bound to Desktop's persistent identity certificate.
pub struct TlsServerEngine {
    config: Arc<ServerConfig>,
    server_spki_sha256: [u8; 32],
}

impl TlsServerEngine {
    pub fn new(cert_der: Vec<u8>, key_der: Vec<u8>) -> Result<Self, SecurityError> {
        let server_spki_sha256 = extract_spki_sha256(&cert_der)?;
        #[allow(deprecated)]
        let provider = Arc::new(rustls::crypto::ring::default_provider());
        let verifier = Arc::new(MtlsAnyValidClientCertVerifier::new(Arc::clone(&provider)));
        let config = ServerConfig::builder_with_provider(provider)
            .with_protocol_versions(&[&rustls::version::TLS13])
            .map_err(|e| SecurityError::Tls(e.to_string()))?
            .with_client_cert_verifier(verifier)
            .with_single_cert(
                vec![CertificateDer::from(cert_der)],
                PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(key_der)),
            )
            .map_err(|e| SecurityError::Tls(e.to_string()))?;

        Ok(Self {
            config: Arc::new(config),
            server_spki_sha256,
        })
    }

    pub fn server_spki_sha256(&self) -> [u8; 32] {
        self.server_spki_sha256
    }

    pub fn new_session(&self) -> Result<TlsServerSession, SecurityError> {
        let conn = ServerConnection::new(Arc::clone(&self.config))
            .map_err(|e| SecurityError::Tls(e.to_string()))?;
        Ok(TlsServerSession {
            conn,
            server_spki_sha256: self.server_spki_sha256,
        })
    }
}

/// Byte-slice driven GIL-free TLS 1.3 mTLS server session (transport-agnostic).
pub struct TlsServerSession {
    conn: ServerConnection,
    server_spki_sha256: [u8; 32],
}

impl TlsServerSession {
    /// Feed incoming encrypted TCP bytes from the socket and return any newly decrypted plaintext.
    pub fn feed_ciphertext(&mut self, data: &[u8]) -> Result<Vec<u8>, SecurityError> {
        let mut cursor = Cursor::new(data);
        while (cursor.position() as usize) < data.len() {
            let n = self
                .conn
                .read_tls(&mut cursor)
                .map_err(|e| SecurityError::Tls(e.to_string()))?;
            if n == 0 {
                break;
            }
            self.conn
                .process_new_packets()
                .map_err(|e| SecurityError::Tls(e.to_string()))?;
        }
        let mut plain = Vec::new();
        let mut tmp = [0u8; 16384];
        loop {
            match self.conn.reader().read(&mut tmp) {
                Ok(0) => break,
                Ok(n) => plain.extend_from_slice(&tmp[..n]),
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => break,
                Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => break,
                Err(e) => return Err(SecurityError::Tls(e.to_string())),
            }
        }
        Ok(plain)
    }

    /// Encrypt application plaintext and queue it for socket transmission.
    pub fn write_plaintext(&mut self, data: &[u8]) -> Result<(), SecurityError> {
        self.conn
            .writer()
            .write_all(data)
            .map_err(|e| SecurityError::Tls(e.to_string()))
    }

    /// Drain all pending outgoing TLS ciphertext (handshake records + encrypted app records).
    pub fn drain_ciphertext(&mut self) -> Result<Vec<u8>, SecurityError> {
        let mut out = Vec::new();
        while self.conn.wants_write() {
            let n = self
                .conn
                .write_tls(&mut out)
                .map_err(|e| SecurityError::Tls(e.to_string()))?;
            if n == 0 {
                break;
            }
        }
        Ok(out)
    }

    pub fn send_close_notify(&mut self) {
        self.conn.send_close_notify();
    }

    pub fn is_handshaking(&self) -> bool {
        self.conn.is_handshaking()
    }

    pub fn protocol_version(&self) -> String {
        self.conn
            .protocol_version()
            .map(|v| format!("{v:?}"))
            .unwrap_or_default()
    }

    pub fn cipher_suite(&self) -> String {
        self.conn
            .negotiated_cipher_suite()
            .map(|cs| format!("{:?}", cs.suite()))
            .unwrap_or_default()
    }

    pub fn peer_cert_der(&self) -> Option<Vec<u8>> {
        self.conn
            .peer_certificates()
            .and_then(|chain| chain.first())
            .map(|c| c.as_ref().to_vec())
    }

    pub fn peer_spki_sha256(&self) -> Result<[u8; 32], SecurityError> {
        let der = self
            .peer_cert_der()
            .ok_or_else(|| SecurityError::Tls("peer did not present mTLS client certificate".into()))?;
        extract_spki_sha256(&der)
    }

    pub fn export_keying_material(&self, label: &[u8], context: &[u8], len: usize) -> Result<Vec<u8>, SecurityError> {
        let mut out = vec![0u8; len];
        self.conn
            .export_keying_material(&mut out, label, Some(context))
            .map_err(|e| SecurityError::Tls(e.to_string()))?;
        Ok(out)
    }

    /// Export 32-byte RFC 5705 channel binding bound to `server_spki || client_spki`.
    pub fn export_auth_ekm(&self) -> Result<[u8; 32], SecurityError> {
        let client_spki = self.peer_spki_sha256()?;
        let mut ctx = [0u8; 64];
        ctx[..32].copy_from_slice(&self.server_spki_sha256);
        ctx[32..64].copy_from_slice(&client_spki);
        let raw = self.export_keying_material(EKM_LABEL_AUTH, &ctx, 32)?;
        let mut out = [0u8; 32];
        out.copy_from_slice(&raw);
        Ok(out)
    }

    /// Export 6-digit human-verifiable SAS (`XXX-XXX`) bound to `server_spki || client_spki`.
    pub fn export_sas_code(&self) -> Result<String, SecurityError> {
        let client_spki = self.peer_spki_sha256()?;
        let mut ctx = [0u8; 64];
        ctx[..32].copy_from_slice(&self.server_spki_sha256);
        ctx[32..64].copy_from_slice(&client_spki);
        let raw = self.export_keying_material(EKM_LABEL_SAS, &ctx, 32)?;
        derive_sas_code(&raw)
    }

    /// Export 44 bytes of VU2 media key material (32B key buffer + 12B nonce salt).
    pub fn export_media_key_material(
        &self,
        session_id: u64,
        cipher_id: u8,
        server_salt: &[u8; 16],
    ) -> Result<[u8; 44], SecurityError> {
        let mut ctx = [0u8; 25];
        ctx[0..8].copy_from_slice(&session_id.to_be_bytes());
        ctx[8] = cipher_id;
        ctx[9..25].copy_from_slice(server_salt);
        let raw = self.export_keying_material(EKM_LABEL_MEDIA, &ctx, 44)?;
        let mut out = [0u8; 44];
        out.copy_from_slice(&raw);
        Ok(out)
    }
}

/// Companion TLS 1.3 mTLS Client session (for Rust/Python unit gates, synthetic streamer & M5 audit).
pub struct TlsClientSession {
    conn: ClientConnection,
    client_spki_sha256: [u8; 32],
}

impl TlsClientSession {
    pub fn new(
        client_cert_der: Vec<u8>,
        client_key_der: Vec<u8>,
        expected_server_fingerprint: Option<String>,
        server_name: &str,
    ) -> Result<Self, SecurityError> {
        let client_spki_sha256 = extract_spki_sha256(&client_cert_der)?;
        #[allow(deprecated)]
        let provider = Arc::new(rustls::crypto::ring::default_provider());
        let verifier = Arc::new(PinnedSelfSignedServerVerifier {
            provider: Arc::clone(&provider),
            expected_fingerprint: expected_server_fingerprint,
        });
        let config = ClientConfig::builder_with_provider(provider)
            .with_protocol_versions(&[&rustls::version::TLS13])
            .map_err(|e| SecurityError::Tls(e.to_string()))?
            .dangerous()
            .with_custom_certificate_verifier(verifier)
            .with_client_auth_cert(
                vec![CertificateDer::from(client_cert_der)],
                PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(client_key_der)),
            )
            .map_err(|e| SecurityError::Tls(e.to_string()))?;

        let sni = ServerName::try_from(server_name.to_string())
            .unwrap_or_else(|_| ServerName::try_from("vcam-desktop.local".to_string()).unwrap());
        let conn = ClientConnection::new(Arc::new(config), sni)
            .map_err(|e| SecurityError::Tls(e.to_string()))?;
        Ok(Self {
            conn,
            client_spki_sha256,
        })
    }

    pub fn feed_ciphertext(&mut self, data: &[u8]) -> Result<Vec<u8>, SecurityError> {
        let mut cursor = Cursor::new(data);
        while (cursor.position() as usize) < data.len() {
            let n = self
                .conn
                .read_tls(&mut cursor)
                .map_err(|e| SecurityError::Tls(e.to_string()))?;
            if n == 0 {
                break;
            }
            self.conn
                .process_new_packets()
                .map_err(|e| SecurityError::Tls(e.to_string()))?;
        }
        let mut plain = Vec::new();
        let mut tmp = [0u8; 16384];
        loop {
            match self.conn.reader().read(&mut tmp) {
                Ok(0) => break,
                Ok(n) => plain.extend_from_slice(&tmp[..n]),
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => break,
                Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => break,
                Err(e) => return Err(SecurityError::Tls(e.to_string())),
            }
        }
        Ok(plain)
    }

    pub fn write_plaintext(&mut self, data: &[u8]) -> Result<(), SecurityError> {
        self.conn
            .writer()
            .write_all(data)
            .map_err(|e| SecurityError::Tls(e.to_string()))
    }

    pub fn drain_ciphertext(&mut self) -> Result<Vec<u8>, SecurityError> {
        let mut out = Vec::new();
        while self.conn.wants_write() {
            let n = self
                .conn
                .write_tls(&mut out)
                .map_err(|e| SecurityError::Tls(e.to_string()))?;
            if n == 0 {
                break;
            }
        }
        Ok(out)
    }

    pub fn is_handshaking(&self) -> bool {
        self.conn.is_handshaking()
    }

    pub fn protocol_version(&self) -> String {
        self.conn
            .protocol_version()
            .map(|v| format!("{v:?}"))
            .unwrap_or_default()
    }

    pub fn cipher_suite(&self) -> String {
        self.conn
            .negotiated_cipher_suite()
            .map(|cs| format!("{:?}", cs.suite()))
            .unwrap_or_default()
    }

    pub fn peer_spki_sha256(&self) -> Result<[u8; 32], SecurityError> {
        let der = self
            .conn
            .peer_certificates()
            .and_then(|chain| chain.first())
            .ok_or_else(|| SecurityError::Tls("server certificate missing".into()))?;
        extract_spki_sha256(der.as_ref())
    }

    pub fn export_keying_material(&self, label: &[u8], context: &[u8], len: usize) -> Result<Vec<u8>, SecurityError> {
        let mut out = vec![0u8; len];
        self.conn
            .export_keying_material(&mut out, label, Some(context))
            .map_err(|e| SecurityError::Tls(e.to_string()))?;
        Ok(out)
    }

    pub fn export_auth_ekm(&self) -> Result<[u8; 32], SecurityError> {
        let server_spki = self.peer_spki_sha256()?;
        let mut ctx = [0u8; 64];
        ctx[..32].copy_from_slice(&server_spki);
        ctx[32..64].copy_from_slice(&self.client_spki_sha256);
        let raw = self.export_keying_material(EKM_LABEL_AUTH, &ctx, 32)?;
        let mut out = [0u8; 32];
        out.copy_from_slice(&raw);
        Ok(out)
    }

    pub fn export_sas_code(&self) -> Result<String, SecurityError> {
        let server_spki = self.peer_spki_sha256()?;
        let mut ctx = [0u8; 64];
        ctx[..32].copy_from_slice(&server_spki);
        ctx[32..64].copy_from_slice(&self.client_spki_sha256);
        let raw = self.export_keying_material(EKM_LABEL_SAS, &ctx, 32)?;
        derive_sas_code(&raw)
    }

    pub fn export_media_key_material(
        &self,
        session_id: u64,
        cipher_id: u8,
        server_salt: &[u8; 16],
    ) -> Result<[u8; 44], SecurityError> {
        let mut ctx = [0u8; 25];
        ctx[0..8].copy_from_slice(&session_id.to_be_bytes());
        ctx[8] = cipher_id;
        ctx[9..25].copy_from_slice(server_salt);
        let raw = self.export_keying_material(EKM_LABEL_MEDIA, &ctx, 44)?;
        let mut out = [0u8; 44];
        out.copy_from_slice(&raw);
        Ok(out)
    }
}
