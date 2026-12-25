//! Pure-Rust, ABI-exact SPA POD binary encoder for PipeWire `Video/Source` format & buffer negotiation.
//!
//! Wire layout matches `spa/pod/pod.h`, `spa/pod/builder.h`, `spa/param/video/format.h`,
//! and `spa/param/buffers.h` from upstream PipeWire (`libpipewire-0.3` / `spa-0.2`, MIT).

pub const SPA_TYPE_ID: u32 = 3;
pub const SPA_TYPE_INT: u32 = 4;
pub const SPA_TYPE_RECTANGLE: u32 = 10;
pub const SPA_TYPE_FRACTION: u32 = 11;
pub const SPA_TYPE_OBJECT: u32 = 15;
pub const SPA_TYPE_CHOICE: u32 = 19;

pub const SPA_CHOICE_RANGE: u32 = 1;
pub const SPA_CHOICE_FLAGS: u32 = 4;

pub const SPA_TYPE_OBJECT_FORMAT: u32 = 0x40003; // 262147
pub const SPA_TYPE_OBJECT_PARAM_BUFFERS: u32 = 0x40004; // 262148

pub const SPA_PARAM_ENUM_FORMAT: u32 = 3;
pub const SPA_PARAM_FORMAT: u32 = 4;
pub const SPA_PARAM_BUFFERS: u32 = 5;

pub const SPA_FORMAT_MEDIA_TYPE: u32 = 1;
pub const SPA_FORMAT_MEDIA_SUBTYPE: u32 = 2;
pub const SPA_FORMAT_VIDEO_FORMAT: u32 = 0x20001; // 131073
pub const SPA_FORMAT_VIDEO_SIZE: u32 = 0x20003; // 131075
pub const SPA_FORMAT_VIDEO_FRAMERATE: u32 = 0x20004; // 131076

pub const SPA_MEDIA_TYPE_VIDEO: u32 = 2;
pub const SPA_MEDIA_SUBTYPE_RAW: u32 = 1;

pub const SPA_VIDEO_FORMAT_I420: u32 = 2;
pub const SPA_VIDEO_FORMAT_YUY2: u32 = 4;
pub const SPA_VIDEO_FORMAT_RGBA: u32 = 11;
pub const SPA_VIDEO_FORMAT_RGB: u32 = 15;
pub const SPA_VIDEO_FORMAT_NV12: u32 = 23;

pub const SPA_PARAM_BUFFERS_BUFFERS: u32 = 1;
pub const SPA_PARAM_BUFFERS_BLOCKS: u32 = 2;
pub const SPA_PARAM_BUFFERS_SIZE: u32 = 3;
pub const SPA_PARAM_BUFFERS_STRIDE: u32 = 4;
pub const SPA_PARAM_BUFFERS_DATA_TYPE: u32 = 6;

pub const SPA_DATA_MEM_PTR: u32 = 1;
pub const SPA_DATA_MEM_FD: u32 = 2;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PipeWireVideoFormat {
    Nv12,
    Rgb24,
    Rgba,
    I420,
    Yuy2,
}

impl PipeWireVideoFormat {
    pub fn parse(raw: &str) -> Self {
        match raw.trim().to_ascii_lowercase().as_str() {
            "rgb" | "rgb24" => Self::Rgb24,
            "rgba" => Self::Rgba,
            "i420" | "yuv420p" => Self::I420,
            "yuy2" | "yuyv" => Self::Yuy2,
            _ => Self::Nv12,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Nv12 => "nv12",
            Self::Rgb24 => "rgb",
            Self::Rgba => "rgba",
            Self::I420 => "i420",
            Self::Yuy2 => "yuy2",
        }
    }

    pub fn spa_id(self) -> u32 {
        match self {
            Self::Nv12 => SPA_VIDEO_FORMAT_NV12,
            Self::Rgb24 => SPA_VIDEO_FORMAT_RGB,
            Self::Rgba => SPA_VIDEO_FORMAT_RGBA,
            Self::I420 => SPA_VIDEO_FORMAT_I420,
            Self::Yuy2 => SPA_VIDEO_FORMAT_YUY2,
        }
    }

    pub fn stride_bytes(self, width: u32) -> u32 {
        match self {
            Self::Nv12 | Self::I420 => width,
            Self::Yuy2 => width * 2,
            Self::Rgb24 => width * 3,
            Self::Rgba => width * 4,
        }
    }

    pub fn frame_bytes(self, width: u32, height: u32) -> usize {
        let w = width as usize;
        let h = height as usize;
        match self {
            Self::Nv12 | Self::I420 => w * h * 3 / 2,
            Self::Yuy2 => w * h * 2,
            Self::Rgb24 => w * h * 3,
            Self::Rgba => w * h * 4,
        }
    }
}

/// 8-byte aligned little-endian SPA POD binary writer.
pub struct SpaPodWriter {
    buf: Vec<u8>,
}

impl SpaPodWriter {
    pub fn new() -> Self {
        Self {
            buf: Vec::with_capacity(256),
        }
    }

    fn push_u32(&mut self, v: u32) {
        self.buf.extend_from_slice(&v.to_le_bytes());
    }

    fn push_i32(&mut self, v: i32) {
        self.buf.extend_from_slice(&v.to_le_bytes());
    }

    fn pad_to_8(&mut self) {
        let rem = self.buf.len() & 7;
        if rem != 0 {
            self.buf.resize(self.buf.len() + (8 - rem), 0);
        }
    }

    fn push_prop_id(&mut self, key: u32, id_val: u32) {
        self.push_u32(key);
        self.push_u32(0); // flags
        self.push_u32(4); // pod.size
        self.push_u32(SPA_TYPE_ID); // pod.type
        self.push_u32(id_val);
        self.pad_to_8();
    }

    fn push_prop_int(&mut self, key: u32, val: i32) {
        self.push_u32(key);
        self.push_u32(0); // flags
        self.push_u32(4); // pod.size
        self.push_u32(SPA_TYPE_INT); // pod.type
        self.push_i32(val);
        self.pad_to_8();
    }

    fn push_prop_rectangle(&mut self, key: u32, width: u32, height: u32) {
        self.push_u32(key);
        self.push_u32(0);
        self.push_u32(8);
        self.push_u32(SPA_TYPE_RECTANGLE);
        self.push_u32(width);
        self.push_u32(height);
        self.pad_to_8();
    }

    fn push_prop_fraction(&mut self, key: u32, num: u32, denom: u32) {
        self.push_u32(key);
        self.push_u32(0);
        self.push_u32(8);
        self.push_u32(SPA_TYPE_FRACTION);
        self.push_u32(num);
        self.push_u32(denom);
        self.pad_to_8();
    }

    fn push_prop_choice_int(&mut self, key: u32, choice_type: u32, values: &[i32]) {
        // spa_pod_prop header (key, flags)
        self.push_u32(key);
        self.push_u32(0);
        // spa_pod header for Choice: body = spa_pod_choice_body (16 bytes) + values
        let choice_body_size = 16u32 + (values.len() as u32) * 4;
        self.push_u32(choice_body_size);
        self.push_u32(SPA_TYPE_CHOICE);
        // spa_pod_choice_body: type, flags, child.size, child.type
        self.push_u32(choice_type);
        self.push_u32(0);
        self.push_u32(4);
        self.push_u32(SPA_TYPE_INT);
        for &v in values {
            self.push_i32(v);
        }
        self.pad_to_8();
    }

    fn build_object(obj_type: u32, obj_id: u32, fill: impl FnOnce(&mut Self)) -> Vec<u8> {
        let mut w = Self::new();
        // Placeholder for spa_pod.size (patched at the end)
        w.push_u32(0);
        w.push_u32(SPA_TYPE_OBJECT);
        // spa_pod_object_body
        w.push_u32(obj_type);
        w.push_u32(obj_id);
        fill(&mut w);
        let body_size = (w.buf.len() - 8) as u32;
        w.buf[0..4].copy_from_slice(&body_size.to_le_bytes());
        w.buf
    }
}

/// Build an ABI-exact `SPA_PARAM_EnumFormat` POD for a raw video stream.
pub fn build_video_enum_format_pod(
    fmt: PipeWireVideoFormat,
    width: u32,
    height: u32,
    fps_num: u32,
    fps_den: u32,
) -> Vec<u8> {
    SpaPodWriter::build_object(SPA_TYPE_OBJECT_FORMAT, SPA_PARAM_ENUM_FORMAT, |w| {
        w.push_prop_id(SPA_FORMAT_MEDIA_TYPE, SPA_MEDIA_TYPE_VIDEO);
        w.push_prop_id(SPA_FORMAT_MEDIA_SUBTYPE, SPA_MEDIA_SUBTYPE_RAW);
        w.push_prop_id(SPA_FORMAT_VIDEO_FORMAT, fmt.spa_id());
        w.push_prop_rectangle(SPA_FORMAT_VIDEO_SIZE, width, height);
        w.push_prop_fraction(SPA_FORMAT_VIDEO_FRAMERATE, fps_num, fps_den.max(1));
    })
}

/// Build an ABI-exact `SPA_PARAM_Buffers` POD negotiating shared `MemFd` / `MemPtr` video buffers.
pub fn build_param_buffers_pod(
    frame_bytes: u32,
    stride: u32,
    data_types_mask: i32,
) -> Vec<u8> {
    SpaPodWriter::build_object(SPA_TYPE_OBJECT_PARAM_BUFFERS, SPA_PARAM_BUFFERS, |w| {
        w.push_prop_choice_int(SPA_PARAM_BUFFERS_BUFFERS, SPA_CHOICE_RANGE, &[4, 2, 8]);
        w.push_prop_int(SPA_PARAM_BUFFERS_BLOCKS, 1);
        w.push_prop_int(SPA_PARAM_BUFFERS_SIZE, frame_bytes as i32);
        w.push_prop_int(SPA_PARAM_BUFFERS_STRIDE, stride as i32);
        w.push_prop_choice_int(SPA_PARAM_BUFFERS_DATA_TYPE, SPA_CHOICE_FLAGS, &[data_types_mask]);
    })
}

/// Fill a frame buffer with a neutral dark-slate standby pattern (no uninitialized memory).
pub fn fill_standby_frame(dst: &mut [u8], fmt: PipeWireVideoFormat, width: u32, height: u32) {
    let needed = fmt.frame_bytes(width, height).min(dst.len());
    match fmt {
        PipeWireVideoFormat::Nv12 | PipeWireVideoFormat::I420 => {
            let y_len = (width as usize * height as usize).min(needed);
            dst[..y_len].fill(16); // BT.601/709 black luma
            dst[y_len..needed].fill(128); // Neutral chroma
        }
        PipeWireVideoFormat::Yuy2 => {
            let mut i = 0;
            while i + 1 < needed {
                dst[i] = 16;
                dst[i + 1] = 128;
                i += 2;
            }
        }
        PipeWireVideoFormat::Rgb24 => {
            dst[..needed].fill(12);
        }
        PipeWireVideoFormat::Rgba => {
            let mut i = 0;
            while i + 3 < needed {
                dst[i] = 12;
                dst[i + 1] = 14;
                dst[i + 2] = 18;
                dst[i + 3] = 255;
                i += 4;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Golden 136-byte SPA_PARAM_EnumFormat POD verified directly against upstream C `spa_pod_builder_add_object`
    /// (`libpipewire-0.3` / `spa-0.2`, 1280x720@30fps NV12).
    const GOLDEN_ENUM_FMT_NV12: [u8; 136] = [
        0x80, 0x00, 0x00, 0x00, 0x0f, 0x00, 0x00, 0x00, 0x03, 0x00, 0x04, 0x00, 0x03, 0x00, 0x00, 0x00,
        0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x04, 0x00, 0x00, 0x00, 0x03, 0x00, 0x00, 0x00,
        0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x04, 0x00, 0x00, 0x00, 0x03, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x01, 0x00, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x04, 0x00, 0x00, 0x00, 0x03, 0x00, 0x00, 0x00,
        0x17, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, 0x00, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x08, 0x00, 0x00, 0x00, 0x0a, 0x00, 0x00, 0x00, 0x00, 0x05, 0x00, 0x00, 0xd0, 0x02, 0x00, 0x00,
        0x04, 0x00, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x08, 0x00, 0x00, 0x00, 0x0b, 0x00, 0x00, 0x00,
        0x1e, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00,
    ];

    /// Golden 176-byte SPA_PARAM_Buffers POD verified directly against upstream C `spa_pod_builder_add_object`
    /// (`libpipewire-0.3` / `spa-0.2`, 1280x720 NV12, MemPtr mask = 1 << 1 = 2).
    const GOLDEN_PARAM_BUFFERS: [u8; 176] = [
        0xa8, 0x00, 0x00, 0x00, 0x0f, 0x00, 0x00, 0x00, 0x04, 0x00, 0x04, 0x00, 0x05, 0x00, 0x00, 0x00,
        0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x1c, 0x00, 0x00, 0x00, 0x13, 0x00, 0x00, 0x00,
        0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x04, 0x00, 0x00, 0x00, 0x04, 0x00, 0x00, 0x00,
        0x04, 0x00, 0x00, 0x00, 0x02, 0x00, 0x00, 0x00, 0x08, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x04, 0x00, 0x00, 0x00, 0x04, 0x00, 0x00, 0x00,
        0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x04, 0x00, 0x00, 0x00, 0x04, 0x00, 0x00, 0x00, 0x00, 0x18, 0x15, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x04, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x04, 0x00, 0x00, 0x00, 0x04, 0x00, 0x00, 0x00,
        0x00, 0x05, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x06, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x14, 0x00, 0x00, 0x00, 0x13, 0x00, 0x00, 0x00, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x04, 0x00, 0x00, 0x00, 0x04, 0x00, 0x00, 0x00, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    ];

    #[test]
    fn gate_l4_spa_pod_enum_format_matches_upstream_c_bytes_exactly() {
        let pod = build_video_enum_format_pod(PipeWireVideoFormat::Nv12, 1280, 720, 30, 1);
        assert_eq!(pod.as_slice(), &GOLDEN_ENUM_FMT_NV12);
    }

    #[test]
    fn gate_l4_spa_pod_param_buffers_matches_upstream_c_bytes_exactly() {
        let pod = build_param_buffers_pod(1280 * 720 * 3 / 2, 1280, 1 << SPA_DATA_MEM_PTR);
        assert_eq!(pod.as_slice(), &GOLDEN_PARAM_BUFFERS);
    }

    #[test]
    fn gate_l4_standby_frame_fills_valid_neutral_planes() {
        let mut nv12 = vec![0xFFu8; 64 * 48 * 3 / 2];
        fill_standby_frame(&mut nv12, PipeWireVideoFormat::Nv12, 64, 48);
        assert_eq!(nv12[0], 16);
        assert_eq!(nv12[64 * 48 - 1], 16);
        assert_eq!(nv12[64 * 48], 128);
        assert_eq!(*nv12.last().unwrap(), 128);
    }
}
