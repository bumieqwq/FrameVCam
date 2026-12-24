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

pub struct RawVideoTsMuxer {
    cc_pat: u8,
    cc_pmt: u8,
    cc_vid: u8,
    is_hevc: bool,
    pat_body: [u8; 184],
    pmt_body_h264: [u8; 184],
    pmt_body_hevc: [u8; 184],
    t0: Instant,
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
        let pts90k = pts90k_override
            .unwrap_or_else(|| (self.t0.elapsed().as_secs_f64() * 90_000.0) as u64);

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

        let vid_pkts = pes.len().div_ceil(184);
        let extra_pkts = if is_keyframe { 2 } else { 0 };
        let mut out = Vec::with_capacity((vid_pkts + extra_pkts) * 188);

        if is_keyframe {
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
            let pusi: u16 = if first { 0x4000 } else { 0x0000 };
            first = false;
            out.push(0x47);
            out.extend_from_slice(&(pusi | PID_VIDEO).to_be_bytes());
            if rem >= 184 {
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

    #[test]
    fn muxes_valid_188_byte_h264_and_hevc_packets() {
        let mut h264 = RawVideoTsMuxer::new("h264");
        let ts = h264.mux_access_unit(&[0, 0, 0, 1, 0x65, 1, 2, 3], true, &[0, 0, 0, 1, 0x67, 0x42], Some(90000));
        assert_eq!(ts.len() % 188, 0);
        for chunk in ts.chunks_exact(188) {
            assert_eq!(chunk[0], 0x47);
        }
        assert!(ts[188..376].windows(3).any(|w| w == [0x1B, 0xE1, 0x00]));

        let mut hevc = RawVideoTsMuxer::new("hevc");
        let ts2 = hevc.mux_access_unit(&[0, 0, 0, 1, 0x26, 1, 2, 3], true, &[0, 0, 0, 1, 0x40, 0x01], Some(180000));
        assert_eq!(ts2.len() % 188, 0);
        assert!(ts2[188..376].windows(3).any(|w| w == [0x24, 0xE1, 0x00]));
    }
}
