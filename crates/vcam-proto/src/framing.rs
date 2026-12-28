//! VCAM v1/v2 binary TCP framing encoder and zero-copy cursor streaming parser.

use thiserror::Error;

pub const MAGIC: [u8; 4] = *b"VCAM";
pub const PROTOCOL_VERSION: u8 = 1;
pub const HEADER_SIZE: usize = 12;
pub const MAX_PAYLOAD_SIZE: usize = 8 * 1024 * 1024; // 8 MiB

pub const FLAG_KEYFRAME: u16 = 0x0001;
pub const ROTATION_MASK: u16 = 0x0006;
pub const ROTATION_SHIFT: u16 = 1;

const COMPACT_THRESHOLD: usize = 65_536;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum MsgType {
    Hello = 0x01,
    VideoConfig = 0x02,
    VideoFrame = 0x03,
    Heartbeat = 0x04,
    Control = 0x05,
    Status = 0x06,
    AuthHello = 0x07,
    AuthStep = 0x08,
    AuthResult = 0x09,
}

impl MsgType {
    pub fn from_u8(v: u8) -> Option<Self> {
        match v {
            0x01 => Some(Self::Hello),
            0x02 => Some(Self::VideoConfig),
            0x03 => Some(Self::VideoFrame),
            0x04 => Some(Self::Heartbeat),
            0x05 => Some(Self::Control),
            0x06 => Some(Self::Status),
            0x07 => Some(Self::AuthHello),
            0x08 => Some(Self::AuthStep),
            0x09 => Some(Self::AuthResult),
            _ => None,
        }
    }
}

#[derive(Debug, Error)]
pub enum FramingError {
    #[error("payload too large: {0} > {1}")]
    PayloadTooLarge(usize, usize),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Packet {
    pub msg_type: MsgType,
    pub flags: u16,
    pub payload: Vec<u8>,
}

impl Packet {
    #[inline]
    pub fn is_keyframe(&self) -> bool {
        (self.flags & FLAG_KEYFRAME) != 0
    }

    #[inline]
    pub fn rotation_deg(&self) -> u16 {
        ((self.flags & ROTATION_MASK) >> ROTATION_SHIFT) * 90
    }
}

#[inline]
pub fn encode_rotation_flags(rotation_deg: i32, keyframe: bool) -> u16 {
    let steps = ((rotation_deg / 90).rem_euclid(4)) as u16;
    let mut flags = (steps << ROTATION_SHIFT) & ROTATION_MASK;
    if keyframe {
        flags |= FLAG_KEYFRAME;
    }
    flags
}

#[inline]
pub fn decode_rotation_flags(flags: u16) -> (u16, bool) {
    let rot = ((flags & ROTATION_MASK) >> ROTATION_SHIFT) * 90;
    let kf = (flags & FLAG_KEYFRAME) != 0;
    (rot, kf)
}

pub fn pack_frame(msg_type: MsgType, payload: &[u8], flags: u16) -> Result<Vec<u8>, FramingError> {
    if payload.len() > MAX_PAYLOAD_SIZE {
        return Err(FramingError::PayloadTooLarge(payload.len(), MAX_PAYLOAD_SIZE));
    }
    let mut out = Vec::with_capacity(HEADER_SIZE + payload.len());
    out.extend_from_slice(&MAGIC);
    out.push(PROTOCOL_VERSION);
    out.push(msg_type as u8);
    out.extend_from_slice(&flags.to_be_bytes());
    out.extend_from_slice(&(payload.len() as u32).to_be_bytes());
    out.extend_from_slice(payload);
    Ok(out)
}

pub fn pack_heartbeat_echo(client_payload: &[u8], rx_loss_pct: f64, rx_fps: f64) -> Vec<u8> {
    if client_payload.len() >= 8 {
        let loss_x10 = (rx_loss_pct * 10.0).round().clamp(0.0, 1000.0) as u16;
        let fps_x10 = (rx_fps * 10.0).round().clamp(0.0, 65535.0) as u16;
        let mut body = [0u8; 12];
        body[0..8].copy_from_slice(&client_payload[0..8]);
        body[8..10].copy_from_slice(&loss_x10.to_be_bytes());
        body[10..12].copy_from_slice(&fps_x10.to_be_bytes());
        pack_frame(MsgType::Heartbeat, &body, 0).expect("12B heartbeat never exceeds cap")
    } else {
        pack_frame(MsgType::Heartbeat, client_payload, 0).expect("short heartbeat never exceeds cap")
    }
}

pub fn parse_heartbeat_echo(payload: &[u8]) -> Option<(u64, Option<f64>, Option<f64>)> {
    if payload.len() < 8 {
        return None;
    }
    let ts = u64::from_be_bytes(payload[0..8].try_into().ok()?);
    if payload.len() >= 12 {
        let loss_x10 = u16::from_be_bytes(payload[8..10].try_into().ok()?);
        let fps_x10 = u16::from_be_bytes(payload[10..12].try_into().ok()?);
        return Some((ts, Some(loss_x10 as f64 / 10.0), Some(fps_x10 as f64 / 10.0)));
    }
    Some((ts, None, None))
}

/// Cursor-based streaming TCP frame parser with O(1) amortized buffer compaction.
pub struct FrameParser {
    buf: Vec<u8>,
    pos: usize,
    max_payload_size: usize,
    pub dropped_bytes: u64,
}

impl Default for FrameParser {
    fn default() -> Self {
        Self::new(MAX_PAYLOAD_SIZE)
    }
}

impl FrameParser {
    pub fn new(max_payload_size: usize) -> Self {
        Self {
            buf: Vec::with_capacity(65_536),
            pos: 0,
            max_payload_size,
            dropped_bytes: 0,
        }
    }

    pub fn reset(&mut self) {
        self.buf.clear();
        self.pos = 0;
    }

    #[inline]
    fn find_magic(slice: &[u8]) -> Option<usize> {
        slice.windows(4).position(|w| w == MAGIC)
    }

    fn compact_if_needed(&mut self) {
        if self.pos == 0 {
            return;
        }
        if self.pos >= self.buf.len() {
            self.buf.clear();
            self.pos = 0;
        } else if self.pos >= COMPACT_THRESHOLD && self.pos * 2 >= self.buf.len() {
            let rem = self.buf.len() - self.pos;
            self.buf.copy_within(self.pos.., 0);
            self.buf.truncate(rem);
            self.pos = 0;
        }
    }

    pub fn feed(&mut self, chunk: &[u8]) -> Vec<Packet> {
        if !chunk.is_empty() {
            self.buf.extend_from_slice(chunk);
        }

        let mut packets = Vec::new();
        while self.buf.len() - self.pos >= HEADER_SIZE {
            let cur = &self.buf[self.pos..];
            if cur[0..4] != MAGIC {
                if let Some(rel) = Self::find_magic(&cur[1..]) {
                    let advance = rel + 1;
                    self.pos += advance;
                    self.dropped_bytes += advance as u64;
                    continue;
                } else {
                    let keep = cur.len().min(3);
                    let drop = cur.len() - keep;
                    self.pos += drop;
                    self.dropped_bytes += drop as u64;
                    break;
                }
            }

            let version = cur[4];
            let raw_type = cur[5];
            let flags = u16::from_be_bytes([cur[6], cur[7]]);
            let payload_len = u32::from_be_bytes([cur[8], cur[9], cur[10], cur[11]]) as usize;

            let Some(msg_type) = MsgType::from_u8(raw_type) else {
                self.pos += 1;
                self.dropped_bytes += 1;
                continue;
            };
            if version != PROTOCOL_VERSION || payload_len > self.max_payload_size {
                self.pos += 1;
                self.dropped_bytes += 1;
                continue;
            }

            let total_len = HEADER_SIZE + payload_len;
            if cur.len() < total_len {
                break;
            }

            let payload = cur[HEADER_SIZE..total_len].to_vec();
            self.pos += total_len;
            packets.push(Packet {
                msg_type,
                flags,
                payload,
            });
        }

        self.compact_if_needed();
        packets
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn roundtrip_fragmented_and_resync() {
        let payload = vec![0x5Au8; 4096];
        let flags = encode_rotation_flags(270, true);
        let wire = pack_frame(MsgType::VideoFrame, &payload, flags).unwrap();

        let mut stream = vec![0xDE, 0xAD, b'V', b'C', 0x00];
        stream.extend_from_slice(&wire);
        stream.extend_from_slice(&wire);

        let mut parser = FrameParser::default();
        let mut out = Vec::new();
        for c in stream.chunks(73) {
            out.extend(parser.feed(c));
        }
        assert_eq!(out.len(), 2);
        assert_eq!(parser.dropped_bytes, 5);
        assert_eq!(out[0].rotation_deg(), 270);
        assert!(out[0].is_keyframe());
        assert_eq!(out[0].payload, payload);
    }

    #[test]
    fn heartbeat_echo_12_byte_and_legacy_8_byte() {
        let ts = 1766543210999u64;
        let legacy = ts.to_be_bytes();
        assert_eq!(parse_heartbeat_echo(&legacy), Some((ts, None, None)));

        let echo = pack_heartbeat_echo(&legacy, 3.7, 119.5);
        let mut parser = FrameParser::default();
        let pkts = parser.feed(&echo);
        assert_eq!(pkts.len(), 1);
        assert_eq!(parse_heartbeat_echo(&pkts[0].payload), Some((ts, Some(3.7), Some(119.5))));
    }
}
