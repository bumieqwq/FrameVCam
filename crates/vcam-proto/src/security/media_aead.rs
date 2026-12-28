//! VU2 hardware-adaptive AEAD UDP media datagram encryption (AES-128-GCM <-> ChaCha20-Poly1305)
//! with 20-byte AAD header integrity protection and anti-replay sliding window.

use std::collections::{BTreeMap, HashSet, VecDeque};

use aes_gcm::aead::{Aead, KeyInit, Payload};
use aes_gcm::{Aes128Gcm, Nonce as AesNonce};
use chacha20poly1305::{ChaCha20Poly1305, Nonce as ChaChaNonce};
use zeroize::Zeroize;

use crate::framing::decode_rotation_flags;
use crate::security::SecurityError;
use crate::udp::ReassembledFrame;

pub const VU2_MAGIC: [u8; 2] = *b"V2";
pub const VU2_HEADER_SIZE: usize = 20;
pub const VU2_TAG_SIZE: usize = 16;
pub const VU2_MAX_FRAG_PAYLOAD: usize = 1080; // Tunnel-safe MTU <= 1280B

pub const FLAG_CIPHER_CHACHA20: u16 = 0x0008;
pub const DIR_CLIENT_TO_SERVER: u16 = 0x0001;
pub const DIR_SERVER_TO_CLIENT: u16 = 0x0002;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum MediaCipher {
    Aes128Gcm = 0,
    ChaCha20Poly1305 = 1,
}

impl MediaCipher {
    pub fn from_u8(v: u8) -> Option<Self> {
        match v {
            0 => Some(Self::Aes128Gcm),
            1 => Some(Self::ChaCha20Poly1305),
            _ => None,
        }
    }

    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Aes128Gcm => "aes128gcm",
            Self::ChaCha20Poly1305 => "chacha20poly1305",
        }
    }

    pub fn parse(s: &str) -> Option<Self> {
        match s.trim().to_ascii_lowercase().as_str() {
            "aes128gcm" | "aes-128-gcm" => Some(Self::Aes128Gcm),
            "chacha20poly1305" | "chacha20-poly1305" => Some(Self::ChaCha20Poly1305),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DecryptedVu2Datagram {
    pub session_id: u64,
    pub frame_seq: u32,
    pub frag_idx: u16,
    pub frag_cnt: u16,
    pub flags: u16,
    pub cipher: MediaCipher,
    pub payload: Vec<u8>,
}

impl DecryptedVu2Datagram {
    #[inline]
    pub fn is_probe(&self) -> bool {
        self.frag_cnt == 0
    }
}

enum CipherBackend {
    Aes128(Aes128Gcm),
    ChaCha20(ChaCha20Poly1305),
}

pub struct Vu2MediaCipher {
    session_id: u64,
    cipher_kind: MediaCipher,
    backend: CipherBackend,
    salt: [u8; 12],
    // Anti-replay state
    highest_media_seq: u32,
    seen_media: BTreeMap<u32, HashSet<u16>>,
    seen_probe_seqs: HashSet<u32>,
}

impl Drop for Vu2MediaCipher {
    fn drop(&mut self) {
        self.salt.zeroize();
    }
}

impl Vu2MediaCipher {
    /// Construct from 44-byte TLS EKM_MEDIA output: `[0..32]` key material, `[32..44]` 12B nonce salt.
    pub fn from_ekm(session_id: u64, cipher_kind: MediaCipher, ekm_media: &[u8; 44]) -> Self {
        let mut salt = [0u8; 12];
        salt.copy_from_slice(&ekm_media[32..44]);
        let backend = match cipher_kind {
            MediaCipher::Aes128Gcm => {
                CipherBackend::Aes128(Aes128Gcm::new_from_slice(&ekm_media[..16]).expect("16B AES key"))
            }
            MediaCipher::ChaCha20Poly1305 => CipherBackend::ChaCha20(
                ChaCha20Poly1305::new_from_slice(&ekm_media[..32]).expect("32B ChaCha20 key"),
            ),
        };
        Self {
            session_id,
            cipher_kind,
            backend,
            salt,
            highest_media_seq: 0,
            seen_media: BTreeMap::new(),
            seen_probe_seqs: HashSet::new(),
        }
    }

    pub fn session_id(&self) -> u64 {
        self.session_id
    }

    pub fn cipher(&self) -> MediaCipher {
        self.cipher_kind
    }

    #[inline]
    fn derive_nonce(&self, frame_seq: u32, frag_idx: u16, direction: u16) -> [u8; 12] {
        let mut nonce = self.salt;
        let sb = frame_seq.to_be_bytes();
        let ib = frag_idx.to_be_bytes();
        let db = direction.to_be_bytes();
        nonce[4] ^= sb[0];
        nonce[5] ^= sb[1];
        nonce[6] ^= sb[2];
        nonce[7] ^= sb[3];
        nonce[8] ^= ib[0];
        nonce[9] ^= ib[1];
        nonce[10] ^= db[0];
        nonce[11] ^= db[1];
        nonce
    }

    fn build_header(
        &self,
        frame_seq: u32,
        frag_idx: u16,
        frag_cnt: u16,
        base_flags: u16,
    ) -> [u8; VU2_HEADER_SIZE] {
        let mut flags = base_flags & !FLAG_CIPHER_CHACHA20;
        if self.cipher_kind == MediaCipher::ChaCha20Poly1305 {
            flags |= FLAG_CIPHER_CHACHA20;
        }
        let mut hdr = [0u8; VU2_HEADER_SIZE];
        hdr[0..2].copy_from_slice(&VU2_MAGIC);
        hdr[2..4].copy_from_slice(&flags.to_be_bytes());
        hdr[4..12].copy_from_slice(&self.session_id.to_be_bytes());
        hdr[12..16].copy_from_slice(&frame_seq.to_be_bytes());
        hdr[16..18].copy_from_slice(&frag_idx.to_be_bytes());
        hdr[18..20].copy_from_slice(&frag_cnt.to_be_bytes());
        hdr
    }

    pub fn encrypt_datagram(
        &self,
        frame_seq: u32,
        frag_idx: u16,
        frag_cnt: u16,
        flags: u16,
        direction: u16,
        plaintext: &[u8],
    ) -> Result<Vec<u8>, SecurityError> {
        let hdr = self.build_header(frame_seq, frag_idx, frag_cnt, flags);
        let nonce_bytes = self.derive_nonce(frame_seq, frag_idx, direction);
        let payload = Payload {
            msg: plaintext,
            aad: &hdr,
        };
        let ct = match &self.backend {
            CipherBackend::Aes128(c) => c
                .encrypt(AesNonce::from_slice(&nonce_bytes), payload)
                .map_err(|_| SecurityError::Aead("AES-128-GCM encrypt failed".into()))?,
            CipherBackend::ChaCha20(c) => c
                .encrypt(ChaChaNonce::from_slice(&nonce_bytes), payload)
                .map_err(|_| SecurityError::Aead("ChaCha20-Poly1305 encrypt failed".into()))?,
        };
        let mut out = Vec::with_capacity(VU2_HEADER_SIZE + ct.len());
        out.extend_from_slice(&hdr);
        out.extend_from_slice(&ct);
        Ok(out)
    }

    /// Fragment and encrypt an entire video frame into tunnel-safe VU2 AEAD datagrams.
    pub fn encrypt_frame(
        &self,
        frame_seq: u32,
        flags: u16,
        frame_bytes: &[u8],
        max_frag_payload: usize,
    ) -> Result<Vec<Vec<u8>>, SecurityError> {
        if frame_bytes.is_empty() || max_frag_payload == 0 {
            return Ok(Vec::new());
        }
        let frag_cnt = frame_bytes.len().div_ceil(max_frag_payload);
        if frag_cnt > u16::MAX as usize {
            return Err(SecurityError::InvalidArg("frame too large for VU2 fragmentation".into()));
        }
        let cnt_u16 = frag_cnt as u16;
        let mut out = Vec::with_capacity(frag_cnt);
        for (idx, chunk) in frame_bytes.chunks(max_frag_payload).enumerate() {
            out.push(self.encrypt_datagram(
                frame_seq,
                idx as u16,
                cnt_u16,
                flags,
                DIR_CLIENT_TO_SERVER,
                chunk,
            )?);
        }
        Ok(out)
    }

    pub fn encrypt_probe(&self, probe_seq: u32, token: u64, direction: u16) -> Result<Vec<u8>, SecurityError> {
        self.encrypt_datagram(probe_seq, 0, 0, 0, direction, &token.to_be_bytes())
    }

    /// Decrypt and verify a VU2 datagram with strict session_id, cipher bit, AEAD tag, and anti-replay checks.
    pub fn decrypt_datagram(
        &mut self,
        data: &[u8],
        expected_direction: u16,
    ) -> Result<DecryptedVu2Datagram, SecurityError> {
        if data.len() < VU2_HEADER_SIZE + VU2_TAG_SIZE || data[0..2] != VU2_MAGIC {
            return Err(SecurityError::Aead("malformed VU2 header".into()));
        }
        let hdr = &data[..VU2_HEADER_SIZE];
        let flags = u16::from_be_bytes([hdr[2], hdr[3]]);
        let sid = u64::from_be_bytes(hdr[4..12].try_into().unwrap());
        let frame_seq = u32::from_be_bytes(hdr[12..16].try_into().unwrap());
        let frag_idx = u16::from_be_bytes(hdr[16..18].try_into().unwrap());
        let frag_cnt = u16::from_be_bytes(hdr[18..20].try_into().unwrap());

        if sid != self.session_id {
            return Err(SecurityError::Aead("session_id mismatch".into()));
        }
        let wire_cipher = if (flags & FLAG_CIPHER_CHACHA20) != 0 {
            MediaCipher::ChaCha20Poly1305
        } else {
            MediaCipher::Aes128Gcm
        };
        if wire_cipher != self.cipher_kind {
            return Err(SecurityError::Aead("cipher mismatch".into()));
        }

        // Anti-replay pre-check before touching AEAD / decoder
        if frag_cnt == 0 {
            if self.seen_probe_seqs.contains(&frame_seq) {
                return Err(SecurityError::Aead("replayed VU2 probe".into()));
            }
        } else {
            if frag_idx >= frag_cnt {
                return Err(SecurityError::Aead("invalid frag_idx".into()));
            }
            if self.highest_media_seq > 64 && frame_seq < self.highest_media_seq - 64 {
                return Err(SecurityError::Aead("replayed/stale VU2 frame_seq".into()));
            }
            if let Some(seen_set) = self.seen_media.get(&frame_seq) {
                if seen_set.contains(&frag_idx) {
                    return Err(SecurityError::Aead("replayed VU2 fragment".into()));
                }
            }
        }

        let nonce_bytes = self.derive_nonce(frame_seq, frag_idx, expected_direction);
        let payload = Payload {
            msg: &data[VU2_HEADER_SIZE..],
            aad: hdr,
        };
        let plaintext = match &self.backend {
            CipherBackend::Aes128(c) => c
                .decrypt(AesNonce::from_slice(&nonce_bytes), payload)
                .map_err(|_| SecurityError::Aead("AES-128-GCM auth failed".into()))?,
            CipherBackend::ChaCha20(c) => c
                .decrypt(ChaChaNonce::from_slice(&nonce_bytes), payload)
                .map_err(|_| SecurityError::Aead("ChaCha20-Poly1305 auth failed".into()))?,
        };

        // Commit to anti-replay state ONLY after cryptographic AEAD verification succeeds
        if frag_cnt == 0 {
            if self.seen_probe_seqs.len() > 256 {
                self.seen_probe_seqs.clear();
            }
            self.seen_probe_seqs.insert(frame_seq);
        } else {
            if frame_seq > self.highest_media_seq {
                self.highest_media_seq = frame_seq;
                let cutoff = self.highest_media_seq.saturating_sub(64);
                self.seen_media.retain(|&s, _| s >= cutoff);
            }
            self.seen_media.entry(frame_seq).or_default().insert(frag_idx);
        }

        Ok(DecryptedVu2Datagram {
            session_id: sid,
            frame_seq,
            frag_idx,
            frag_cnt,
            flags,
            cipher: wire_cipher,
            payload: plaintext,
        })
    }
}

struct PendingVu2Frame {
    frag_cnt: usize,
    flags: u16,
    created_at_sec: f64,
    received: usize,
    parts: Vec<Option<Vec<u8>>>,
}

/// Authenticated + anti-replay VU2 UDP frame reassembler with zero-HoL drop & RTT-adaptive timeout.
pub struct Vu2MediaAssembler {
    cipher: Vu2MediaCipher,
    max_frame_age_sec: f64,
    pli_cooldown_sec: f64,
    pending: BTreeMap<u32, PendingVu2Frame>,
    last_delivered_seq: Option<u32>,
    last_pli_ts: f64,
    recent_outcomes: VecDeque<(f64, bool)>,
    pub auth_failures: u64,
}

impl Vu2MediaAssembler {
    pub fn new(cipher: Vu2MediaCipher, max_frame_age_sec: f64, pli_cooldown_sec: f64) -> Self {
        Self {
            cipher,
            max_frame_age_sec,
            pli_cooldown_sec,
            pending: BTreeMap::new(),
            last_delivered_seq: None,
            last_pli_ts: 0.0,
            recent_outcomes: VecDeque::new(),
            auth_failures: 0,
        }
    }

    pub fn set_max_frame_age(&mut self, age_sec: f64) {
        self.max_frame_age_sec = age_sec.clamp(0.04, 0.25);
    }

    pub fn compute_loss_pct(&mut self, now_sec: f64) -> f64 {
        while let Some(&(ts, _)) = self.recent_outcomes.front() {
            if now_sec - ts > 3.0 {
                self.recent_outcomes.pop_front();
            } else {
                break;
            }
        }
        let total = self.recent_outcomes.len();
        if total == 0 {
            return 0.0;
        }
        let lost = self.recent_outcomes.iter().filter(|&&(_, ok)| !ok).count();
        ((100.0 * lost as f64 / total as f64) * 10.0).round() / 10.0
    }

    /// Handle encrypted probe: returns encrypted PROBE_ACK datagram if valid & non-replayed.
    pub fn handle_probe(&mut self, data: &[u8]) -> Option<Vec<u8>> {
        let dec = match self.cipher.decrypt_datagram(data, DIR_CLIENT_TO_SERVER) {
            Ok(d) => d,
            Err(_) => {
                self.auth_failures += 1;
                return None;
            }
        };
        if !dec.is_probe() || dec.payload.len() < 8 {
            return None;
        }
        let token = u64::from_be_bytes(dec.payload[..8].try_into().ok()?);
        self.cipher
            .encrypt_probe(dec.frame_seq, token, DIR_SERVER_TO_CLIENT)
            .ok()
    }

    /// Decrypt and feed a VU2 media datagram. Returns `(completed_frame, should_request_pli)`.
    pub fn feed_raw(&mut self, data: &[u8], now_sec: f64) -> (Option<ReassembledFrame>, bool) {
        let dgram = match self.cipher.decrypt_datagram(data, DIR_CLIENT_TO_SERVER) {
            Ok(d) => d,
            Err(_) => {
                self.auth_failures += 1;
                return (None, false);
            }
        };
        if dgram.is_probe() {
            return (None, false);
        }
        if let Some(last) = self.last_delivered_seq {
            if dgram.frame_seq <= last {
                return (None, false);
            }
        }

        let frag_cnt = dgram.frag_cnt as usize;
        let frag_idx = dgram.frag_idx as usize;
        let mut need_pli = false;

        let entry = self.pending.entry(dgram.frame_seq).or_insert_with(|| PendingVu2Frame {
            frag_cnt,
            flags: dgram.flags,
            created_at_sec: now_sec,
            received: 0,
            parts: vec![None; frag_cnt],
        });

        if frag_idx < entry.parts.len() && entry.parts[frag_idx].is_none() {
            entry.parts[frag_idx] = Some(dgram.payload);
            entry.received += 1;
        }

        let mut completed = None;
        if entry.received == entry.frag_cnt {
            let done = self.pending.remove(&dgram.frame_seq).unwrap();
            let total_len: usize = done.parts.iter().flatten().map(|p| p.len()).sum();
            let mut payload = Vec::with_capacity(total_len);
            for part in done.parts.into_iter().flatten() {
                payload.extend_from_slice(&part);
            }
            let (rotation_deg, is_keyframe) = decode_rotation_flags(done.flags);
            completed = Some(ReassembledFrame {
                frame_seq: dgram.frame_seq,
                payload,
                rotation_deg,
                is_keyframe,
            });

            let stale: Vec<u32> = self
                .pending
                .keys()
                .copied()
                .take_while(|&s| s < dgram.frame_seq)
                .collect();
            let stale_cnt = stale.len();
            for s in stale {
                self.pending.remove(&s);
                self.recent_outcomes.push_back((now_sec, false));
                need_pli = true;
            }
            if let Some(last) = self.last_delivered_seq {
                if dgram.frame_seq > last + 1 {
                    let gap = (dgram.frame_seq - last - 1)
                        .saturating_sub(stale_cnt as u32)
                        .min(20);
                    for _ in 0..gap {
                        self.recent_outcomes.push_back((now_sec, false));
                        need_pli = true;
                    }
                }
            }
            self.last_delivered_seq = Some(dgram.frame_seq);
            self.recent_outcomes.push_back((now_sec, true));
        }

        let expired: Vec<u32> = self
            .pending
            .iter()
            .filter(|(_, f)| now_sec - f.created_at_sec > self.max_frame_age_sec)
            .map(|(&s, _)| s)
            .collect();
        for s in expired {
            self.pending.remove(&s);
            self.recent_outcomes.push_back((now_sec, false));
            need_pli = true;
        }

        while self.pending.len() > 12 {
            if let Some((&oldest, _)) = self.pending.iter().next() {
                self.pending.remove(&oldest);
                self.recent_outcomes.push_back((now_sec, false));
                need_pli = true;
            }
        }

        let should_pli = if need_pli && (now_sec - self.last_pli_ts) >= self.pli_cooldown_sec {
            self.last_pli_ts = now_sec;
            true
        } else {
            false
        };
        (completed, should_pli)
    }
}
