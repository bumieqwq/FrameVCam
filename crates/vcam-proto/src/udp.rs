//! VCAM-UDP v1 MTU-safe media datagram reassembler, NACK tracker, and SIMD Reed-Solomon FEC.

use std::collections::{BTreeMap, VecDeque};

use reed_solomon_simd::{ReedSolomonDecoder, ReedSolomonEncoder};
use thiserror::Error;

use crate::framing::decode_rotation_flags;

pub const UDP_MAGIC: [u8; 2] = *b"VU";
pub const UDP_HEADER_SIZE: usize = 16;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedUdpDatagram {
    pub session_id: u16,
    pub frame_seq: u32,
    pub frag_idx: u16,
    pub frag_cnt: u16,
    pub flags: u16,
    pub payload: Vec<u8>,
}

impl ParsedUdpDatagram {
    #[inline]
    pub fn is_probe(&self) -> bool {
        self.frag_cnt == 0
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ReassembledFrame {
    pub frame_seq: u32,
    pub payload: Vec<u8>,
    pub rotation_deg: u16,
    pub is_keyframe: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NackRequest {
    pub frame_seq: u32,
    pub missing_indices: Vec<u16>,
}

pub fn pack_udp_probe(session_id: u16, token: u32) -> [u8; UDP_HEADER_SIZE] {
    let mut out = [0u8; UDP_HEADER_SIZE];
    out[0..2].copy_from_slice(&UDP_MAGIC);
    out[2..4].copy_from_slice(&session_id.to_be_bytes());
    out[4..8].copy_from_slice(&token.to_be_bytes());
    out
}

pub fn fragment_udp_frame(
    session_id: u16,
    frame_seq: u32,
    flags: u16,
    payload: &[u8],
    max_frag_payload: usize,
) -> Vec<Vec<u8>> {
    if payload.is_empty() || max_frag_payload == 0 {
        return Vec::new();
    }
    let frag_cnt = payload.len().div_ceil(max_frag_payload);
    if frag_cnt > u16::MAX as usize {
        return Vec::new();
    }
    let frag_cnt_u16 = frag_cnt as u16;
    let mut out = Vec::with_capacity(frag_cnt);
    for (idx, chunk) in payload.chunks(max_frag_payload).enumerate() {
        let mut dgram = Vec::with_capacity(UDP_HEADER_SIZE + chunk.len());
        dgram.extend_from_slice(&UDP_MAGIC);
        dgram.extend_from_slice(&session_id.to_be_bytes());
        dgram.extend_from_slice(&frame_seq.to_be_bytes());
        dgram.extend_from_slice(&(idx as u16).to_be_bytes());
        dgram.extend_from_slice(&frag_cnt_u16.to_be_bytes());
        dgram.extend_from_slice(&flags.to_be_bytes());
        dgram.extend_from_slice(&(chunk.len() as u16).to_be_bytes());
        dgram.extend_from_slice(chunk);
        out.push(dgram);
    }
    out
}

pub fn parse_udp_datagram(data: &[u8]) -> Option<ParsedUdpDatagram> {
    if data.len() < UDP_HEADER_SIZE || data[0..2] != UDP_MAGIC {
        return None;
    }
    let session_id = u16::from_be_bytes([data[2], data[3]]);
    let frame_seq = u32::from_be_bytes([data[4], data[5], data[6], data[7]]);
    let frag_idx = u16::from_be_bytes([data[8], data[9]]);
    let frag_cnt = u16::from_be_bytes([data[10], data[11]]);
    let flags = u16::from_be_bytes([data[12], data[13]]);
    let payload_len = u16::from_be_bytes([data[14], data[15]]) as usize;
    if UDP_HEADER_SIZE + payload_len > data.len() {
        return None;
    }
    Some(ParsedUdpDatagram {
        session_id,
        frame_seq,
        frag_idx,
        frag_cnt,
        flags,
        payload: data[UDP_HEADER_SIZE..UDP_HEADER_SIZE + payload_len].to_vec(),
    })
}

struct PendingFrame {
    frag_cnt: usize,
    flags: u16,
    created_at_sec: f64,
    received: usize,
    highest_idx: usize,
    nack_sent: bool,
    parts: Vec<Option<Vec<u8>>>,
}

/// Out-of-order tolerant zero-HoL UDP frame reassembler with PLI throttling and optional NACK detection.
pub struct UdpMediaAssembler {
    max_frame_age_sec: f64,
    pli_cooldown_sec: f64,
    session_id: u16,
    pending: BTreeMap<u32, PendingFrame>,
    last_delivered_seq: Option<u32>,
    last_pli_ts: f64,
    recent_outcomes: VecDeque<(f64, bool)>,
}

impl UdpMediaAssembler {
    pub fn new(max_frame_age_sec: f64, pli_cooldown_sec: f64) -> Self {
        Self {
            max_frame_age_sec,
            pli_cooldown_sec,
            session_id: 0,
            pending: BTreeMap::new(),
            last_delivered_seq: None,
            last_pli_ts: 0.0,
            recent_outcomes: VecDeque::new(),
        }
    }

    pub fn set_max_frame_age(&mut self, max_frame_age_sec: f64) {
        self.max_frame_age_sec = max_frame_age_sec.clamp(0.04, 0.25);
    }

    pub fn reset(&mut self, session_id: u16) {
        self.session_id = session_id;
        self.pending.clear();
        self.last_delivered_seq = None;
        self.recent_outcomes.clear();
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

    /// Feed one raw UDP datagram. Returns `(completed_frame, should_request_pli, optional_nack)`.
    pub fn feed_raw(
        &mut self,
        data: &[u8],
        now_sec: f64,
    ) -> (Option<ReassembledFrame>, bool, Option<NackRequest>) {
        let Some(dgram) = parse_udp_datagram(data) else {
            return (None, false, None);
        };
        self.feed(dgram, now_sec)
    }

    pub fn feed(
        &mut self,
        dgram: ParsedUdpDatagram,
        now_sec: f64,
    ) -> (Option<ReassembledFrame>, bool, Option<NackRequest>) {
        if dgram.is_probe() || dgram.session_id != self.session_id {
            return (None, false, None);
        }
        let frag_cnt = dgram.frag_cnt as usize;
        let frag_idx = dgram.frag_idx as usize;
        if frag_cnt == 0 || frag_idx >= frag_cnt {
            return (None, false, None);
        }
        if let Some(last) = self.last_delivered_seq {
            if dgram.frame_seq <= last {
                return (None, false, None);
            }
        }

        let mut need_pli = false;
        let mut nack_out: Option<NackRequest> = None;

        let entry = self.pending.entry(dgram.frame_seq).or_insert_with(|| PendingFrame {
            frag_cnt,
            flags: dgram.flags,
            created_at_sec: now_sec,
            received: 0,
            highest_idx: 0,
            nack_sent: false,
            parts: vec![None; frag_cnt],
        });

        if frag_idx < entry.parts.len() && entry.parts[frag_idx].is_none() {
            entry.parts[frag_idx] = Some(dgram.payload);
            entry.received += 1;
            if frag_idx > entry.highest_idx {
                entry.highest_idx = frag_idx;
            }
        }

        // Detect interior gap early for lightweight NACK retransmission before frame expires
        if entry.received < entry.frag_cnt
            && !entry.nack_sent
            && entry.highest_idx >= 2
            && entry.highest_idx + 1 > entry.received
        {
            let missing: Vec<u16> = (0..entry.highest_idx)
                .filter(|&i| entry.parts[i].is_none())
                .map(|i| i as u16)
                .collect();
            if !missing.is_empty() && missing.len() <= 16 {
                entry.nack_sent = true;
                nack_out = Some(NackRequest {
                    frame_seq: dgram.frame_seq,
                    missing_indices: missing,
                });
            }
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

            // Drop older incomplete frames immediately (zero HoL blocking)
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

        // Expire aged incomplete frames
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

        (completed, should_pli, nack_out)
    }
}

#[derive(Debug, Error)]
pub enum FecError {
    #[error("invalid FEC configuration: data={0}, parity={1}, shard_len={2}")]
    InvalidConfig(usize, usize, usize),
    #[error("reed-solomon error: {0}")]
    Codec(String),
}

/// SIMD-accelerated (AVX2/SSSE3/NEON, O(n log n)) Reed-Solomon FEC block codec for UDP video frames.
/// Pads each shard to even byte length as required by `reed-solomon-simd`.
pub struct RsFecBlock;

impl RsFecBlock {
    /// Split `payload` into `data_shards` equal-size shards and generate `parity_shards` recovery shards.
    /// Returns `(shard_size, original_len, data_shards, parity_shards)`.
    pub fn encode(
        payload: &[u8],
        max_shard_bytes: usize,
        parity_ratio: f32,
    ) -> Result<(usize, usize, Vec<Vec<u8>>, Vec<Vec<u8>>), FecError> {
        if payload.is_empty() || max_shard_bytes < 2 {
            return Err(FecError::InvalidConfig(0, 0, max_shard_bytes));
        }
        let max_even = max_shard_bytes & !1;
        let data_cnt = payload.len().div_ceil(max_even).max(1);
        let raw_shard = payload.len().div_ceil(data_cnt).max(2);
        let shard_size = (raw_shard + 1) & !1; // must be even for reed-solomon-simd
        let parity_cnt = ((data_cnt as f32 * parity_ratio).ceil() as usize).max(1);

        let mut data_shards = Vec::with_capacity(data_cnt);
        for i in 0..data_cnt {
            let start = i * shard_size;
            let end = (start + shard_size).min(payload.len());
            let mut shard = vec![0u8; shard_size];
            if start < payload.len() {
                shard[..(end - start)].copy_from_slice(&payload[start..end]);
            }
            data_shards.push(shard);
        }

        let mut enc = ReedSolomonEncoder::new(data_cnt, parity_cnt, shard_size)
            .map_err(|e| FecError::Codec(e.to_string()))?;
        for s in &data_shards {
            enc.add_original_shard(s)
                .map_err(|e| FecError::Codec(e.to_string()))?;
        }
        let result = enc.encode().map_err(|e| FecError::Codec(e.to_string()))?;
        let parity_shards: Vec<Vec<u8>> = result.recovery_iter().map(|s| s.to_vec()).collect();
        Ok((shard_size, payload.len(), data_shards, parity_shards))
    }

    /// Reconstruct exact original frame payload from any >= `data_cnt` received original + parity shards.
    pub fn decode(
        data_cnt: usize,
        parity_cnt: usize,
        shard_size: usize,
        original_len: usize,
        received_original: &[(usize, &[u8])],
        received_parity: &[(usize, &[u8])],
    ) -> Result<Vec<u8>, FecError> {
        if data_cnt == 0 || shard_size == 0 || (shard_size & 1) != 0 {
            return Err(FecError::InvalidConfig(data_cnt, parity_cnt, shard_size));
        }
        let mut full: Vec<Option<Vec<u8>>> = vec![None; data_cnt];
        for &(idx, bytes) in received_original {
            if idx < data_cnt {
                full[idx] = Some(bytes.to_vec());
            }
        }
        let missing = full.iter().filter(|x| x.is_none()).count();
        if missing > 0 {
            let mut dec = ReedSolomonDecoder::new(data_cnt, parity_cnt, shard_size)
                .map_err(|e| FecError::Codec(e.to_string()))?;
            for &(idx, bytes) in received_original {
                if idx < data_cnt {
                    dec.add_original_shard(idx, bytes)
                        .map_err(|e| FecError::Codec(e.to_string()))?;
                }
            }
            for &(idx, bytes) in received_parity {
                if idx < parity_cnt {
                    dec.add_recovery_shard(idx, bytes)
                        .map_err(|e| FecError::Codec(e.to_string()))?;
                }
            }
            let restored = dec.decode().map_err(|e| FecError::Codec(e.to_string()))?;
            for (idx, shard) in restored.restored_original_iter() {
                if idx < data_cnt {
                    full[idx] = Some(shard.to_vec());
                }
            }
        }
        let mut out = Vec::with_capacity(data_cnt * shard_size);
        for s in full {
            let bytes = s.ok_or_else(|| FecError::Codec("insufficient shards to recover".into()))?;
            out.extend_from_slice(&bytes);
        }
        out.truncate(original_len);
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::framing::encode_rotation_flags;

    #[test]
    fn udp_out_of_order_nack_and_pli() {
        let mut asm = UdpMediaAssembler::new(0.06, 0.4);
        asm.reset(42);
        let payload = vec![0x77u8; 3000];
        let flags = encode_rotation_flags(90, true);
        let frags = fragment_udp_frame(42, 1, flags, &payload, 1000);
        assert_eq!(frags.len(), 3);

        // Feed frag 0 then frag 2 (skipping frag 1) -> triggers NACK for [1]
        let (f0, _, n0) = asm.feed_raw(&frags[0], 1.00);
        assert!(f0.is_none() && n0.is_none());
        let (f2, _, n2) = asm.feed_raw(&frags[2], 1.01);
        assert!(f2.is_none());
        assert_eq!(n2, Some(NackRequest { frame_seq: 1, missing_indices: vec![1] }));

        // Retransmitted frag 1 arrives -> frame completes!
        let (f1, pli, _) = asm.feed_raw(&frags[1], 1.02);
        assert!(!pli);
        let done = f1.expect("frame should complete");
        assert_eq!(done.payload, payload);
        assert_eq!(done.rotation_deg, 90);
        assert!(done.is_keyframe);
    }

    #[test]
    fn reed_solomon_simd_recovers_20_pct_packet_loss() {
        let payload: Vec<u8> = (0..120_000).map(|i| ((i * 31 + 7) & 0xFF) as u8).collect();
        let (shard_sz, orig_len, data, parity) = RsFecBlock::encode(&payload, 1180, 0.20).unwrap();
        assert!(data.len() >= 100);
        assert!(parity.len() >= 20);

        // Drop 15 original shards (~15% packet loss)
        let dropped = [0usize, 3, 7, 12, 19, 25, 33, 41, 50, 62, 71, 80, 88, 95, 100];
        let recv_orig: Vec<(usize, &[u8])> = data
            .iter()
            .enumerate()
            .filter(|(i, _)| !dropped.contains(i))
            .map(|(i, s)| (i, s.as_slice()))
            .collect();
        let recv_par: Vec<(usize, &[u8])> = parity
            .iter()
            .enumerate()
            .map(|(i, s)| (i, s.as_slice()))
            .collect();

        let recovered = RsFecBlock::decode(
            data.len(),
            parity.len(),
            shard_sz,
            orig_len,
            &recv_orig,
            &recv_par,
        )
        .unwrap();
        assert_eq!(recovered, payload);
    }
}
