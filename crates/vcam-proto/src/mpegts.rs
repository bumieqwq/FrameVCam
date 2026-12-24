//! Zero-dependency 188-byte MPEG-TS muxer for raw H.264 (0x1B) and HEVC (0x24) pass-through.

use std::time::Instant;

pub const PID_PAT: u16 = 0x0000;
pub const PID_PMT: u16 = 0x1000;
pub const PID_VIDEO: u16 = 0x0100;
pub const STREAM_TYPE_H264: u8 = 0x1B;
pub const STREAM_TYPE_HEVC: u8 = 0x24;

/// Compile-time 256-entry MPEG-2 CRC-32 lookup table (polynomial 0x04C11DB7).
const CRC32_TABLE: [u32; 256] = {
    let mut table = [0u32; 256];
    let mut i = 0usize;
    while i < 256 {
        let mut crc = (i as u32) << 24;
        let mut b = 0;
        while b < 8 {
            if (crc & 0x8000_0000) != 0 {
                crc = (crc << 1) ^ 0x04C1_1DB7;
            } else {
                crc <<= 1;
            }
            b += 1;
        }
        table[i] = crc;
        i += 1;
    }
    table
};

#[inline]
pub fn crc32_mpeg2(data: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFFu32;
    for &b in data {
        let idx = (((crc >> 24) as u8) ^ b) as usize;
        crc = (crc << 8) ^ CRC32_TABLE[idx];
    }
    crc
}

fn build_pat_body() -> [u8; 184] {
    let mut sec = [0u8; 12];
    sec[0] = 0x00;
    sec[1..3].copy_from_slice(&0xB00Du16.to_be_bytes());
    sec[3..5].copy_from_slice(&0x0001u16.to_be_bytes());
    sec[5] = 0xC1;
    sec[6] = 0x00;
    sec[7] = 0x00;
    sec[8..10].copy_from_slice(&0x0001u16.to_be_bytes());
    sec[10..12].copy_from_slice(&(0xE000u16 | PID_PMT).to_be_bytes());
    let crc = crc32_mpeg2(&sec);

    let mut body = [0xFFu8; 184];
    body[0] = 0x00; // pointer_field
    body[1..13].copy_from_slice(&sec);
    body[13..17].copy_from_slice(&crc.to_be_bytes());
    body
}

fn build_pmt_body(stream_type: u8) -> [u8; 184] {
    let mut sec = [0u8; 17];
    sec[0] = 0x02;
    sec[1..3].copy_from_slice(&0xB012u16.to_be_bytes());
    sec[3..5].copy_from_slice(&0x0001u16.to_be_bytes());
    sec[5] = 0xC1;
    sec[6] = 0x00;
    sec[7] = 0x00;
    sec[8..10].copy_from_slice(&(0xE000u16 | PID_VIDEO).to_be_bytes());
    sec[10..12].copy_from_slice(&0xF000u16.to_be_bytes());
    sec[12] = stream_type;
    sec[13..15].copy_from_slice(&(0xE000u16 | PID_VIDEO).to_be_bytes());
    sec[15..17].copy_from_slice(&0xF000u16.to_be_bytes());
    let crc = crc32_mpeg2(&sec);

    let mut body = [0xFFu8; 184];
    body[0] = 0x00;
    body[1..18].copy_from_slice(&sec);
    body[18..22].copy_from_slice(&crc.to_be_bytes());
    body
}

pub const PCR_INTERVAL_90K: u64 = 3_150; // 35ms (ISO/IEC 13818-1 mandates <= 40ms/100ms)
pub const PAT_PMT_INTERVAL_90K: u64 = 18_000; // 200ms periodic table refresh
pub const PCR_LEAD_90K: u64 = 1_800; // 20ms PCR lead before PTS/DTS

#[inline]
fn encode_pts(pts90k: u64) -> [u8; 5] {
    let pts = pts90k & 0x1_FFFF_FFFF;
    [
        0x21 | ((((pts >> 30) & 0x07) as u8) << 1),
        ((pts >> 22) & 0xFF) as u8,
        0x01 | ((((pts >> 15) & 0x7F) as u8) << 1),
        ((pts >> 7) & 0xFF) as u8,
        0x01 | (((pts & 0x7F) as u8) << 1),
    ]
}

#[inline]
pub fn encode_pcr(pcr_base: u64, pcr_ext: u16) -> [u8; 6] {
    let base = pcr_base & 0x1_FFFF_FFFF;
    let ext = pcr_ext & 0x1FF;
    [
        ((base >> 25) & 0xFF) as u8,
        ((base >> 17) & 0xFF) as u8,
        ((base >> 9) & 0xFF) as u8,
        ((base >> 1) & 0xFF) as u8,
        (((base & 1) as u8) << 7) | 0x7E | (((ext >> 8) & 1) as u8),
        (ext & 0xFF) as u8,
    ]
}

pub struct RawVideoTsMuxer {
    cc_pat: u8,
    cc_pmt: u8,
    cc_vid: u8,
    is_hevc: bool,
    pat_body: [u8; 184],
    pmt_body_h264: [u8; 184],
    pmt_body_hevc: [u8; 184],
    t0: Instant,
    last_pts90k: Option<u64>,
    last_pcr_pts90k: Option<u64>,
    last_pat_pmt_pts90k: Option<u64>,
}

impl RawVideoTsMuxer {
    pub fn new(codec: &str) -> Self {
        let is_hevc = matches!(codec.to_ascii_lowercase().as_str(), "hevc" | "h265");
        Self {
            cc_pat: 0,
            cc_pmt: 0,
            cc_vid: 0,
            is_hevc,
            pat_body: build_pat_body(),
            pmt_body_h264: build_pmt_body(STREAM_TYPE_H264),
            pmt_body_hevc: build_pmt_body(STREAM_TYPE_HEVC),
            t0: Instant::now(),
            last_pts90k: None,
            last_pcr_pts90k: None,
            last_pat_pmt_pts90k: None,
        }
    }

    pub fn set_codec(&mut self, codec: &str) {
        self.is_hevc = matches!(codec.to_ascii_lowercase().as_str(), "hevc" | "h265");
    }

    pub fn stream_type(&self) -> u8 {
        if self.is_hevc {
            STREAM_TYPE_HEVC
        } else {
            STREAM_TYPE_H264
        }
    }

    pub fn mux_access_unit(
        &mut self,
        annex_b: &[u8],
        is_keyframe: bool,
        sps_pps: &[u8],
        pts90k_override: Option<u64>,
    ) -> Vec<u8> {
        if annex_b.is_empty() {
            return Vec::new();
        }
        let raw_pts = pts90k_override
            .unwrap_or_else(|| (self.t0.elapsed().as_secs_f64() * 90_000.0) as u64 + PCR_LEAD_90K);
        // Enforce strictly monotonic 90kHz PTS so bursty frames never collapse to duplicate timestamps
        let pts90k = match self.last_pts90k {
            Some(prev) if raw_pts <= prev => prev.saturating_add(1),
            _ => raw_pts,
        };
        self.last_pts90k = Some(pts90k);

        let emit_tables = is_keyframe
            || self
                .last_pat_pmt_pts90k
                .map_or(true, |prev| pts90k.saturating_sub(prev) >= PAT_PMT_INTERVAL_90K);
        let emit_pcr = is_keyframe
            || self
                .last_pcr_pts90k
                .map_or(true, |prev| pts90k.saturating_sub(prev) >= PCR_INTERVAL_90K);

        let aud: &[u8] = if self.is_hevc {
            &[0x00, 0x00, 0x00, 0x01, 0x46, 0x01, 0x50]
        } else {
            &[0x00, 0x00, 0x00, 0x01, 0x09, 0xF0]
        };
        let prepend_cfg = is_keyframe && !sps_pps.is_empty() && !annex_b.starts_with(sps_pps);
        let cfg_len = if prepend_cfg { sps_pps.len() } else { 0 };
        let pes_total = 14 + aud.len() + cfg_len + annex_b.len();

        let mut pes = Vec::with_capacity(pes_total);
        pes.extend_from_slice(&[0x00, 0x00, 0x01, 0xE0, 0x00, 0x00, 0x80, 0x80, 0x05]);
        pes.extend_from_slice(&encode_pts(pts90k));
        pes.extend_from_slice(aud);
        if prepend_cfg {
            pes.extend_from_slice(sps_pps);
        }
        pes.extend_from_slice(annex_b);

        let vid_pkts = pes.len().div_ceil(176) + 1;
        let extra_pkts = if emit_tables { 2 } else { 0 };
        let mut out = Vec::with_capacity((vid_pkts + extra_pkts) * 188);

        if emit_tables {
            self.last_pat_pmt_pts90k = Some(pts90k);
            // PAT
            let pat_pid = 0x4000u16 | PID_PAT;
            out.push(0x47);
            out.extend_from_slice(&pat_pid.to_be_bytes());
            out.push(0x10 | (self.cc_pat & 0x0F));
            self.cc_pat = (self.cc_pat + 1) & 0x0F;
            out.extend_from_slice(&self.pat_body);

            // PMT
            let pmt_pid = 0x4000u16 | PID_PMT;
            out.push(0x47);
            out.extend_from_slice(&pmt_pid.to_be_bytes());
            out.push(0x10 | (self.cc_pmt & 0x0F));
            self.cc_pmt = (self.cc_pmt + 1) & 0x0F;
            out.extend_from_slice(if self.is_hevc {
                &self.pmt_body_hevc
            } else {
                &self.pmt_body_h264
            });
        }

        let mut offset = 0usize;
        let mut first = true;
        while offset < pes.len() {
            let rem = pes.len() - offset;
            let is_first = first;
            let pusi: u16 = if is_first { 0x4000 } else { 0x0000 };
            first = false;
            out.push(0x47);
            out.extend_from_slice(&(pusi | PID_VIDEO).to_be_bytes());

            if is_first && emit_pcr {
                self.last_pcr_pts90k = Some(pts90k);
                let pcr_base = pts90k.saturating_sub(PCR_LEAD_90K);
                let pcr_bytes = encode_pcr(pcr_base, 0);
                // Minimum adaptation field with PCR: 1B len + 1B flags + 6B PCR = 8B -> max 176B payload
                let take = rem.min(176);
                let adapt_len = 183 - take; // >= 7 (1B flags + 6B PCR + stuffing)
                let stuff = adapt_len - 7;
                out.push(0x30 | (self.cc_vid & 0x0F));
                self.cc_vid = (self.cc_vid + 1) & 0x0F;
                out.push(adapt_len as u8);
                out.push(if is_keyframe { 0x50 } else { 0x10 }); // RAI | PCR_flag vs PCR_flag
                out.extend_from_slice(&pcr_bytes);
                if stuff > 0 {
                    out.resize(out.len() + stuff, 0xFF);
                }
                out.extend_from_slice(&pes[offset..offset + take]);
                offset += take;
            } else if rem >= 184 {
                out.push(0x10 | (self.cc_vid & 0x0F));
                self.cc_vid = (self.cc_vid + 1) & 0x0F;
                out.extend_from_slice(&pes[offset..offset + 184]);
                offset += 184;
            } else {
                let pad_total = 184 - rem;
                out.push(0x30 | (self.cc_vid & 0x0F));
                self.cc_vid = (self.cc_vid + 1) & 0x0F;
                if pad_total == 1 {
                    out.push(0x00);
                } else {
                    out.push((pad_total - 1) as u8);
                    out.push(0x00);
                    out.resize(out.len() + pad_total - 2, 0xFF);
                }
                out.extend_from_slice(&pes[offset..]);
                offset = pes.len();
            }
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn decode_pcr_base(pcr: &[u8]) -> u64 {
        ((pcr[0] as u64) << 25)
            | ((pcr[1] as u64) << 17)
            | ((pcr[2] as u64) << 9)
            | ((pcr[3] as u64) << 1)
            | ((pcr[4] as u64) >> 7)
    }

    fn decode_pts(pes_pts: &[u8]) -> u64 {
        ((((pes_pts[0] as u64) >> 1) & 0x07) << 30)
            | ((pes_pts[1] as u64) << 22)
            | ((((pes_pts[2] as u64) >> 1) & 0x7F) << 15)
            | ((pes_pts[3] as u64) << 7)
            | (((pes_pts[4] as u64) >> 1) & 0x7F)
    }

    #[test]
    fn muxes_valid_188_byte_h264_and_hevc_packets() {
        let mut h264 = RawVideoTsMuxer::new("h264");
        let ts = h264.mux_access_unit(&[0, 0, 0, 1, 0x65, 1, 2, 3], true, &[0, 0, 0, 1, 0x67, 0x42], Some(90000));
        assert_eq!(ts.len() % 188, 0);
        for chunk in ts.chunks_exact(188) {
            assert_eq!(chunk[0], 0x47);
        }
        assert!(ts[188..376].windows(3).any(|w| w == [0x1B, 0xE1, 0x00]));

        // Keyframe first video packet (index 2 after PAT+PMT) carries RAI (0x40) + PCR (0x10)
        let vid0 = &ts[376..564];
        assert_eq!(vid0[3] & 0x30, 0x30);
        let af_len = vid0[4] as usize;
        assert!(af_len >= 7);
        assert_eq!(vid0[5], 0x50); // RAI + PCR_flag
        assert_eq!(decode_pcr_base(&vid0[6..12]), 90000 - PCR_LEAD_90K);

        let mut hevc = RawVideoTsMuxer::new("hevc");
        let ts2 = hevc.mux_access_unit(&[0, 0, 0, 1, 0x26, 1, 2, 3], true, &[0, 0, 0, 1, 0x40, 0x01], Some(180000));
        assert_eq!(ts2.len() % 188, 0);
        assert!(ts2[188..376].windows(3).any(|w| w == [0x24, 0xE1, 0x00]));
    }

    #[test]
    fn emits_periodic_pcr_tables_and_enforces_monotonic_pts() {
        let mut muxer = RawVideoTsMuxer::new("h264");
        let p_frame = vec![0x00, 0x00, 0x00, 0x01, 0x41, 0xAA, 0xBB];

        // 1. Keyframe at 90000 -> emits PAT + PMT + PCR + RAI
        let kf = muxer.mux_access_unit(&[0, 0, 0, 1, 0x65, 1, 2], true, &[0, 0, 0, 1, 0x67], Some(90000));
        assert_eq!(kf.len(), 3 * 188);

        // 2. Duplicate / backward PTS P-frame -> strictly bumps to 90001, no PCR/tables yet
        let p1 = muxer.mux_access_unit(&p_frame, false, &[], Some(90000));
        assert_eq!(p1.len(), 188);
        assert_eq!(p1[3] & 0x30, 0x30); // padding adaptation field (short frame), flags == 0x00
        assert_eq!(p1[5], 0x00);
        let af1 = p1[4] as usize;
        let pes1 = &p1[5 + af1..];
        assert_eq!(decode_pts(&pes1[9..14]), 90001);

        // 3. P-frame 40ms later (+3600 ticks >= 3150) -> emits PCR (0x10, no RAI), no PAT/PMT yet
        let p2 = muxer.mux_access_unit(&p_frame, false, &[], Some(93600));
        assert_eq!(p2.len(), 188);
        assert_eq!(p2[5], 0x10);
        assert_eq!(decode_pcr_base(&p2[6..12]), 93600 - PCR_LEAD_90K);

        // 4. P-frame 250ms later (+22500 ticks >= 18000) -> emits periodic PAT + PMT + PCR
        let p3 = muxer.mux_access_unit(&p_frame, false, &[], Some(112500));
        assert_eq!(p3.len(), 3 * 188);
        assert_eq!(u16::from_be_bytes([p3[1], p3[2]]) & 0x1FFF, PID_PAT);
        assert_eq!(u16::from_be_bytes([p3[189], p3[190]]) & 0x1FFF, PID_PMT);
        assert_eq!(p3[376 + 5], 0x10);
        assert_eq!(decode_pcr_base(&p3[376 + 6..376 + 12]), 112500 - PCR_LEAD_90K);
    }
}
