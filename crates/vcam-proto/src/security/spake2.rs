//! RFC 9382 SPAKE2 over NIST P-256 (SHA-256 + HKDF-SHA256 + HMAC-SHA256)
//! bound to the TLS 1.3 RFC 5705 channel binding (`EKM_AUTH`).
//!
//! Designed for exact byte-for-byte interoperability with Android `Spake2P256.kt`.

use hkdf::Hkdf;
use hmac::{Hmac, Mac};
use p256::elliptic_curve::ff::Field;
use p256::elliptic_curve::sec1::{FromEncodedPoint, ToEncodedPoint};
use p256::elliptic_curve::Group;
use p256::{EncodedPoint, ProjectivePoint, Scalar};
use rand::rngs::OsRng;
use sha2::{Digest, Sha256};

use crate::security::SecurityError;

type HmacSha256 = Hmac<Sha256>;

pub const SPAKE2_SALT: &[u8] = b"vcam-spake2-p256-v2";
pub const SPAKE2_ID_CLIENT: &[u8] = b"vcam-client";
pub const SPAKE2_ID_SERVER: &[u8] = b"vcam-server";

// Official RFC 9382 Section 4 compressed SEC1 generator points for P-256
const M_COMPRESSED: [u8; 33] = [
    0x02, 0x88, 0x6e, 0x2f, 0x97, 0xac, 0xe4, 0x6e, 0x55, 0xba, 0x9d, 0xd7, 0x24, 0x25, 0x79,
    0xf2, 0x99, 0x3b, 0x64, 0xe1, 0x6e, 0xf3, 0xdc, 0xab, 0x95, 0xaf, 0xd4, 0x97, 0x33, 0x3d,
    0x8f, 0xa1, 0x2f,
];

const N_COMPRESSED: [u8; 33] = [
    0x03, 0xd8, 0xbb, 0xd6, 0xc6, 0x39, 0xc6, 0x29, 0x37, 0xb0, 0x4d, 0x99, 0x7f, 0x38, 0xc3,
    0x77, 0x07, 0x19, 0xc6, 0x29, 0xd7, 0x01, 0x4d, 0x49, 0xa2, 0x4b, 0x4f, 0x98, 0xba, 0xa1,
    0x29, 0x2b, 0x49,
];

fn point_m() -> ProjectivePoint {
    let ep = EncodedPoint::from_bytes(M_COMPRESSED).expect("valid RFC 9382 M");
    ProjectivePoint::from_encoded_point(&ep).expect("M on P-256")
}

fn point_n() -> ProjectivePoint {
    let ep = EncodedPoint::from_bytes(N_COMPRESSED).expect("valid RFC 9382 N");
    ProjectivePoint::from_encoded_point(&ep).expect("N on P-256")
}

fn encode_uncompressed(p: &ProjectivePoint) -> Result<[u8; 65], SecurityError> {
    if bool::from(p.is_identity()) {
        return Err(SecurityError::Spake2("point is identity".into()));
    }
    let ep = p.to_affine().to_encoded_point(false);
    let bytes = ep.as_bytes();
    if bytes.len() != 65 {
        return Err(SecurityError::Spake2("unexpected SEC1 length".into()));
    }
    let mut out = [0u8; 65];
    out.copy_from_slice(bytes);
    Ok(out)
}

fn decode_point(bytes: &[u8]) -> Result<ProjectivePoint, SecurityError> {
    if bytes.len() != 65 || bytes[0] != 0x04 {
        return Err(SecurityError::Spake2("expected 65-byte uncompressed P-256 point".into()));
    }
    let ep = EncodedPoint::from_bytes(bytes)
        .map_err(|_| SecurityError::Spake2("malformed SEC1 point".into()))?;
    let opt = ProjectivePoint::from_encoded_point(&ep);
    if bool::from(opt.is_none()) {
        return Err(SecurityError::Spake2("point not on P-256 curve".into()));
    }
    let p = opt.unwrap();
    if bool::from(p.is_identity()) {
        return Err(SecurityError::Spake2("identity point rejected".into()));
    }
    Ok(p)
}

/// Derive non-zero P-256 scalar `w` from password bytes using HKDF-SHA256 -> 40 bytes -> mod n.
pub fn derive_w(password: &[u8]) -> Scalar {
    let hk = Hkdf::<Sha256>::new(Some(SPAKE2_SALT), password);
    let mut w_bytes = [0u8; 40];
    hk.expand(b"w", &mut w_bytes)
        .expect("40-byte HKDF expand always succeeds");
    // Horner reduction mod n (identical to Java/Kotlin BigInteger(1, w_bytes).mod(N))
    let mut w = Scalar::ZERO;
    let base = Scalar::from(256u64);
    for &b in &w_bytes {
        w = w * base + Scalar::from(b as u64);
    }
    if bool::from(w.is_zero()) {
        w = Scalar::ONE;
    }
    w
}

fn append_len_prefixed(buf: &mut Vec<u8>, slice: &[u8]) {
    buf.extend_from_slice(&(slice.len() as u64).to_le_bytes());
    buf.extend_from_slice(slice);
}

fn compute_confirmation_keys(
    context: &[u8],
    pa: &[u8; 65],
    pb: &[u8; 65],
    k_pt: &[u8; 65],
    w: &Scalar,
) -> ([u8; 32], [u8; 32], [u8; 32]) {
    let m_uncomp = encode_uncompressed(&point_m()).unwrap();
    let n_uncomp = encode_uncompressed(&point_n()).unwrap();
    let w_be = w.to_bytes();

    let mut tt = Vec::with_capacity(512);
    append_len_prefixed(&mut tt, context);
    append_len_prefixed(&mut tt, SPAKE2_ID_CLIENT);
    append_len_prefixed(&mut tt, SPAKE2_ID_SERVER);
    append_len_prefixed(&mut tt, &m_uncomp);
    append_len_prefixed(&mut tt, &n_uncomp);
    append_len_prefixed(&mut tt, pa);
    append_len_prefixed(&mut tt, pb);
    append_len_prefixed(&mut tt, k_pt);
    append_len_prefixed(&mut tt, w_be.as_slice());

    let k_main: [u8; 32] = Sha256::digest(&tt).into();
    let hk = Hkdf::<Sha256>::new(Some(&[]), &k_main);
    let mut conf = [0u8; 64];
    hk.expand(b"ConfirmationKeys", &mut conf)
        .expect("64-byte HKDF expand");
    let kc_a = &conf[..32];
    let kc_b = &conf[32..64];

    let mut mac_a = <HmacSha256 as Mac>::new_from_slice(kc_a).expect("HMAC key");
    mac_a.update(&tt);
    let c_a: [u8; 32] = mac_a.finalize().into_bytes().into();

    let mut mac_b = <HmacSha256 as Mac>::new_from_slice(kc_b).expect("HMAC key");
    mac_b.update(&tt);
    let c_b: [u8; 32] = mac_b.finalize().into_bytes().into();

    (k_main, c_a, c_b)
}

#[inline]
fn ct_eq_32(a: &[u8; 32], b: &[u8]) -> bool {
    if b.len() != 32 {
        return false;
    }
    let mut diff = 0u8;
    for i in 0..32 {
        diff |= a[i] ^ b[i];
    }
    diff == 0
}

pub struct Spake2Server {
    w: Scalar,
    y: Scalar,
    pb: [u8; 65],
    context: Vec<u8>,
    expected_ca: Option<[u8; 32]>,
    our_cb: Option<[u8; 32]>,
    shared_key: Option<[u8; 32]>,
}

impl Spake2Server {
    pub fn start(password: &[u8], context: &[u8]) -> Result<Self, SecurityError> {
        let mut y = Scalar::random(&mut OsRng);
        if bool::from(y.is_zero()) {
            y = Scalar::ONE;
        }
        Self::start_with_scalar(password, context, y)
    }

    pub fn start_with_scalar(password: &[u8], context: &[u8], y: Scalar) -> Result<Self, SecurityError> {
        if bool::from(y.is_zero()) {
            return Err(SecurityError::InvalidArg("ephemeral scalar y must be non-zero".into()));
        }
        let w = derive_w(password);
        let pb_pt = ProjectivePoint::GENERATOR * y + point_n() * w;
        let pb = encode_uncompressed(&pb_pt)?;
        Ok(Self {
            w,
            y,
            pb,
            context: context.to_vec(),
            expected_ca: None,
            our_cb: None,
            shared_key: None,
        })
    }

    pub fn public_message(&self) -> [u8; 65] {
        self.pb
    }

    /// Process client's `pA` (65B) and compute server confirmation `cB` (32B).
    pub fn receive_client_share(&mut self, pa_bytes: &[u8]) -> Result<[u8; 32], SecurityError> {
        let pa_pt = decode_point(pa_bytes)?;
        let mut pa = [0u8; 65];
        pa.copy_from_slice(pa_bytes);

        let unblinded = pa_pt - point_m() * self.w;
        let k_pt = unblinded * self.y;
        let k_bytes = encode_uncompressed(&k_pt)?;
        let (k_main, c_a, c_b) =
            compute_confirmation_keys(&self.context, &pa, &self.pb, &k_bytes, &self.w);
        self.expected_ca = Some(c_a);
        self.our_cb = Some(c_b);
        self.shared_key = Some(k_main);
        Ok(c_b)
    }

    /// Constant-time verify client confirmation tag `cA` (32B). Returns shared session key on success.
    pub fn verify_client_confirm(&self, ca_bytes: &[u8]) -> Result<[u8; 32], SecurityError> {
        let expected = self
            .expected_ca
            .ok_or_else(|| SecurityError::Spake2("receive_client_share not called".into()))?;
        if !ct_eq_32(&expected, ca_bytes) {
            return Err(SecurityError::Spake2("client confirmation MAC mismatch".into()));
        }
        Ok(self.shared_key.unwrap())
    }
}

pub struct Spake2Client {
    w: Scalar,
    x: Scalar,
    pa: [u8; 65],
    context: Vec<u8>,
    expected_cb: Option<[u8; 32]>,
    our_ca: Option<[u8; 32]>,
    shared_key: Option<[u8; 32]>,
}

impl Spake2Client {
    pub fn start(password: &[u8], context: &[u8]) -> Result<Self, SecurityError> {
        let mut x = Scalar::random(&mut OsRng);
        if bool::from(x.is_zero()) {
            x = Scalar::ONE;
        }
        Self::start_with_scalar(password, context, x)
    }

    pub fn start_with_scalar(password: &[u8], context: &[u8], x: Scalar) -> Result<Self, SecurityError> {
        if bool::from(x.is_zero()) {
            return Err(SecurityError::InvalidArg("ephemeral scalar x must be non-zero".into()));
        }
        let w = derive_w(password);
        let pa_pt = ProjectivePoint::GENERATOR * x + point_m() * w;
        let pa = encode_uncompressed(&pa_pt)?;
        Ok(Self {
            w,
            x,
            pa,
            context: context.to_vec(),
            expected_cb: None,
            our_ca: None,
            shared_key: None,
        })
    }

    pub fn public_message(&self) -> [u8; 65] {
        self.pa
    }

    /// Process server's `pB` (65B) and server confirmation `cB` (32B); returns client confirmation `cA` (32B).
    pub fn finish(&mut self, pb_bytes: &[u8], cb_bytes: &[u8]) -> Result<([u8; 32], [u8; 32]), SecurityError> {
        let pb_pt = decode_point(pb_bytes)?;
        let mut pb = [0u8; 65];
        pb.copy_from_slice(pb_bytes);

        let unblinded = pb_pt - point_n() * self.w;
        let k_pt = unblinded * self.x;
        let k_bytes = encode_uncompressed(&k_pt)?;
        let (k_main, c_a, c_b) =
            compute_confirmation_keys(&self.context, &self.pa, &pb, &k_bytes, &self.w);
        if !ct_eq_32(&c_b, cb_bytes) {
            return Err(SecurityError::Spake2("server confirmation MAC mismatch".into()));
        }
        self.expected_cb = Some(c_b);
        self.our_ca = Some(c_a);
        self.shared_key = Some(k_main);
        Ok((c_a, k_main))
    }
}
