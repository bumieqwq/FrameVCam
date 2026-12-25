//! Native Rust H.264 / H.265 (HEVC) / AV1 decoder backed by dynamically loaded `libavcodec`.

use std::ffi::{c_int, c_void, CString};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use thiserror::Error;
use vcam_proto::pixel::{
    nv12_to_rgb24_simd, transform_nv12_simd, transform_yuv420p_simd, yuv420p_to_rgb24_simd,
    CropSpec, OutputPixelFormat,
};

const AV_OPT_SEARCH_CHILDREN: c_int = 1;

use crate::ffmpeg_dyn::{
    AvFrameHead, AvPacketHead, FfmpegApi, FfmpegLoadError, AV_CODEC_ID_AV1, AV_CODEC_ID_H264,
    AV_CODEC_ID_HEVC,
};

#[derive(Debug, Error)]
pub enum NativeDecoderError {
    #[error("FFmpeg load error: {0}")]
    Load(#[from] FfmpegLoadError),
    #[error("no decoder available for codec {0}")]
    CodecNotFound(String),
    #[error("avcodec_open2 failed for {0} (rc={1})")]
    OpenFailed(String, i32),
    #[error("decode failure: {0}")]
    Decode(String),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NativePixelFormat {
    Yuv420p,
    Nv12,
}

impl NativePixelFormat {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Yuv420p => "yuv420p",
            Self::Nv12 => "nv12",
        }
    }
}

/// Optional NVIDIA NVDEC silicon hardware crop & resize spec (Stage 3 / Scheme 2 fast path).
/// Crops `(top, bottom, left, right)` source pixels and scales inside GPU silicon before PCIe D2H copy.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HwCropResizeSpec {
    pub crop_top: usize,
    pub crop_bottom: usize,
    pub crop_left: usize,
    pub crop_right: usize,
    pub out_w: usize,
    pub out_h: usize,
}

impl HwCropResizeSpec {
    pub fn normalized(self) -> Self {
        Self {
            crop_top: self.crop_top & !1,
            crop_bottom: self.crop_bottom & !1,
            crop_left: self.crop_left & !1,
            crop_right: self.crop_right & !1,
            out_w: (self.out_w.max(16)) & !1,
            out_h: (self.out_h.max(16)) & !1,
        }
    }

    pub fn has_crop(&self) -> bool {
        self.crop_top > 0 || self.crop_bottom > 0 || self.crop_left > 0 || self.crop_right > 0
    }
}

type PlaneTriple = (Vec<u8>, Vec<u8>, Vec<u8>);

#[derive(Default)]
struct PlanePool {
    slots: Mutex<Vec<PlaneTriple>>,
}

impl PlanePool {
    fn acquire(&self, y_cap: usize, uv_cap: usize, v_cap: usize) -> PlaneTriple {
        if let Ok(mut g) = self.slots.lock() {
            if let Some((mut y, mut u, mut v)) = g.pop() {
                y.clear();
                u.clear();
                v.clear();
                if y.capacity() < y_cap {
                    y.reserve(y_cap - y.capacity());
                }
                if u.capacity() < uv_cap {
                    u.reserve(uv_cap - u.capacity());
                }
                if v_cap > 0 && v.capacity() < v_cap {
                    v.reserve(v_cap - v.capacity());
                }
                return (y, u, v);
            }
        }
        (
            Vec::with_capacity(y_cap),
            Vec::with_capacity(uv_cap),
            if v_cap > 0 { Vec::with_capacity(v_cap) } else { Vec::new() },
        )
    }

    fn release(&self, mut y: Vec<u8>, mut u: Vec<u8>, mut v: Vec<u8>) {
        if let Ok(mut g) = self.slots.lock() {
            if g.len() < 4 {
                y.clear();
                u.clear();
                v.clear();
                g.push((y, u, v));
            }
        }
    }
}

/// Owned native decoded YUV frame backed by a reusable zero-page-fault `PlanePool`.
pub struct DecodedFrame {
    pub width: usize,
    pub height: usize,
    pub format: NativePixelFormat,
    pub y_plane: Vec<u8>,
    pub u_or_uv_plane: Vec<u8>,
    pub v_plane: Vec<u8>,
    pub hw_pre_cropped: bool,
    pub hw_pre_resized: bool,
    pool: Option<Arc<PlanePool>>,
}

impl std::fmt::Debug for DecodedFrame {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("DecodedFrame")
            .field("width", &self.width)
            .field("height", &self.height)
            .field("format", &self.format)
            .field("hw_pre_cropped", &self.hw_pre_cropped)
            .field("hw_pre_resized", &self.hw_pre_resized)
            .finish()
    }
}

impl Drop for DecodedFrame {
    fn drop(&mut self) {
        if let Some(pool) = self.pool.take() {
            let y = std::mem::take(&mut self.y_plane);
            let u = std::mem::take(&mut self.u_or_uv_plane);
            let v = std::mem::take(&mut self.v_plane);
            pool.release(y, u, v);
        }
    }
}

impl DecodedFrame {
    /// Transform directly in YUV/NV12 plane space via multi-core Rayon SIMD (ZERO 4K RGB24!).
    #[allow(clippy::too_many_arguments)]
    pub fn transform_simd(
        &self,
        crop: CropSpec,
        rotation_deg: u16,
        mirror_h: bool,
        stretch: bool,
        out_w: usize,
        out_h: usize,
        out_fmt: OutputPixelFormat,
    ) -> Result<Vec<u8>, NativeDecoderError> {
        let eff_crop = if self.hw_pre_cropped {
            CropSpec {
                x: 0.0,
                y: 0.0,
                w: 1.0,
                h: 1.0,
            }
        } else {
            crop
        };
        match self.format {
            NativePixelFormat::Nv12 => {
                let uv_stride = self.width.div_ceil(2) * 2;
                transform_nv12_simd(
                    &self.y_plane,
                    &self.u_or_uv_plane,
                    self.width,
                    uv_stride,
                    self.width,
                    self.height,
                    eff_crop,
                    rotation_deg,
                    mirror_h,
                    stretch,
                    out_w,
                    out_h,
                    out_fmt,
                )
                .map_err(|e| NativeDecoderError::Decode(e.to_string()))
            }
            NativePixelFormat::Yuv420p => {
                let cw = self.width.div_ceil(2);
                transform_yuv420p_simd(
                    &self.y_plane,
                    &self.u_or_uv_plane,
                    &self.v_plane,
                    self.width,
                    cw,
                    cw,
                    self.width,
                    self.height,
                    eff_crop,
                    rotation_deg,
                    mirror_h,
                    stretch,
                    out_w,
                    out_h,
                    out_fmt,
                )
                .map_err(|e| NativeDecoderError::Decode(e.to_string()))
            }
        }
    }

    /// Convert this native YUV frame directly into contiguous RGB24 using `vcam-proto` SIMD.
    pub fn to_rgb24_simd(&self) -> Result<Vec<u8>, NativeDecoderError> {
        match self.format {
            NativePixelFormat::Yuv420p => {
                let cw = self.width.div_ceil(2);
                yuv420p_to_rgb24_simd(
                    &self.y_plane,
                    &self.u_or_uv_plane,
                    &self.v_plane,
                    self.width,
                    cw,
                    cw,
                    self.width,
                    self.height,
                )
                .map_err(|e| NativeDecoderError::Decode(e.to_string()))
            }
            NativePixelFormat::Nv12 => {
                let uv_stride = self.width.div_ceil(2) * 2;
                nv12_to_rgb24_simd(
                    &self.y_plane,
                    &self.u_or_uv_plane,
                    self.width,
                    uv_stride,
                    self.width,
                    self.height,
                )
                .map_err(|e| NativeDecoderError::Decode(e.to_string()))
            }
        }
    }

    /// Extract tightly packed NV12 bytes directly (ZERO RGB conversion when decoder outputs NV12!).
    pub fn to_packed_nv12(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(self.width * self.height * 3 / 2);
        out.extend_from_slice(&self.y_plane);
        match self.format {
            NativePixelFormat::Nv12 => {
                out.extend_from_slice(&self.u_or_uv_plane);
            }
            NativePixelFormat::Yuv420p => {
                // Fast planar U + V interleave into UV plane (zero color matrix math!)
                let n = self.u_or_uv_plane.len().min(self.v_plane.len());
                for i in 0..n {
                    out.push(self.u_or_uv_plane[i]);
                    out.push(self.v_plane[i]);
                }
            }
        }
        out
    }
}

fn normalize_codec(codec: &str) -> &'static str {
    match codec.trim().to_ascii_lowercase().as_str() {
        "hevc" | "h265" | "video/hevc" => "hevc",
        "av1" | "av01" | "video/av01" => "av1",
        _ => "h264",
    }
}

fn candidate_decoders(codec: &str, prefer_hw: bool) -> Vec<(&'static str, bool)> {
    let mut out = Vec::new();
    if prefer_hw {
        #[cfg(target_os = "macos")]
        match codec {
            "hevc" => out.push(("hevc_videotoolbox", true)),
            "h264" => out.push(("h264_videotoolbox", true)),
            _ => {}
        }
        #[cfg(target_os = "windows")]
        match codec {
            "hevc" => {
                out.push(("hevc_cuvid", true));
                out.push(("hevc_qsv", true));
                out.push(("hevc_amf", true));
            }
            "h264" => {
                out.push(("h264_cuvid", true));
                out.push(("h264_qsv", true));
                out.push(("h264_amf", true));
            }
            "av1" => {
                out.push(("av1_cuvid", true));
                out.push(("av1_qsv", true));
                out.push(("av1_amf", true));
            }
            _ => {}
        }
        #[cfg(target_os = "linux")]
        match codec {
            "hevc" => {
                out.push(("hevc_cuvid", true));
                out.push(("hevc_qsv", true));
            }
            "h264" => {
                out.push(("h264_cuvid", true));
                out.push(("h264_qsv", true));
            }
            "av1" => {
                out.push(("av1_cuvid", true));
                out.push(("av1_qsv", true));
            }
            _ => {}
        }
    }
    match codec {
        "hevc" => out.push(("hevc", false)),
        "av1" => {
            out.push(("libdav1d", false));
            out.push(("av1", false));
        }
        _ => out.push(("h264", false)),
    }
    out
}

/// Detect unambiguous cross-codec stale Annex-B packets during live H.264 <-> HEVC hot-switches.
pub fn is_clearly_mismatched_codec(codec: &str, data: &[u8]) -> bool {
    let mut i = 0usize;
    let n = data.len();
    while i + 4 < n {
        let start_len = if data[i] == 0 && data[i + 1] == 0 && data[i + 2] == 1 {
            3
        } else if i + 5 <= n && data[i] == 0 && data[i + 1] == 0 && data[i + 2] == 0 && data[i + 3] == 1 {
            4
        } else {
            i += 1;
            continue;
        };
        let hdr_off = i + start_len;
        if hdr_off + 1 >= n {
            return false;
        }
        let b0 = data[hdr_off];
        let b1 = data[hdr_off + 1];
        if (b0 & 0x80) != 0 {
            return false;
        }
        return match codec {
            "hevc" => {
                // Single-layer HEVC always has nuh_layer_id == 0 -> bit0 of b0 is 0.
                // H.264 SPS(7), IDR(5), Non-IDR(1) always have odd b0 with nal_type in {1, 5, 7}.
                let h264_type = b0 & 0x1F;
                (b0 & 0x01) == 1 && matches!(h264_type, 1 | 5 | 7)
            }
            "h264" => {
                // HEVC VPS(0x40), SPS(0x42), PPS(0x44), IDR_W_RADL(0x26), CRA(0x2A), TRAIL_R(0x02), TRAIL_N(0x00)
                // followed by temporal_id_plus1=1 (0x01) cannot be valid H.264 camera NAL headers.
                b1 == 0x01 && matches!(b0, 0x00 | 0x02 | 0x26 | 0x2A | 0x40 | 0x42 | 0x44)
            }
            _ => false,
        };
    }
    false
}

pub struct NativeVideoDecoder {
    api: Arc<FfmpegApi>,
    codec_name: String,
    active_backend: String,
    is_hwaccel: bool,
    prefer_hw: bool,
    hw_failed_in_session: bool,
    hw_reopen_attempted: bool,
    hw_successes: u64,
    consecutive_hw_errors: u32,
    hw_crop_resize: Option<HwCropResizeSpec>,
    hw_scale_disabled_for_session: bool,
    hw_scale_active: bool,
    plane_pool: Arc<PlanePool>,
    ctx: *mut c_void,
    parser: *mut c_void,
    pkt: *mut c_void,
    frame: *mut c_void,
    sps_pps: Vec<u8>,
    sent_config: bool,
}

unsafe impl Send for NativeVideoDecoder {}

impl NativeVideoDecoder {
    pub fn new(
        codec: &str,
        prefer_hw: bool,
        hint_dirs: &[PathBuf],
    ) -> Result<Self, NativeDecoderError> {
        let api = FfmpegApi::load_or_get(hint_dirs)?;
        let pkt = unsafe { (api.av_packet_alloc)() };
        let frame = unsafe { (api.av_frame_alloc)() };
        let norm = normalize_codec(codec).to_string();
        let mut dec = Self {
            api,
            codec_name: norm,
            active_backend: String::new(),
            is_hwaccel: false,
            prefer_hw,
            hw_failed_in_session: false,
            hw_reopen_attempted: false,
            hw_successes: 0,
            consecutive_hw_errors: 0,
            hw_crop_resize: None,
            hw_scale_disabled_for_session: false,
            hw_scale_active: false,
            plane_pool: Arc::new(PlanePool::default()),
            ctx: std::ptr::null_mut(),
            parser: std::ptr::null_mut(),
            pkt,
            frame,
            sps_pps: Vec::new(),
            sent_config: false,
        };
        dec.open_codec(false)?;
        Ok(dec)
    }

    pub fn codec_name(&self) -> &str {
        &self.codec_name
    }

    pub fn active_backend(&self) -> &str {
        &self.active_backend
    }

    pub fn is_hwaccel(&self) -> bool {
        self.is_hwaccel
    }

    pub fn ffmpeg_version(&self) -> &str {
        &self.api.avcodec_version_str
    }

    pub fn is_hw_scale_active(&self) -> bool {
        self.hw_scale_active
    }

    pub fn supports_hw_crop_resize(&self) -> bool {
        self.is_hwaccel && self.active_backend.contains("_cuvid") && !self.hw_scale_disabled_for_session
    }

    #[cfg(test)]
    pub(crate) fn plane_pool_len(&self) -> usize {
        self.plane_pool.slots.lock().map(|g| g.len()).unwrap_or(0)
    }

    /// Enable or clear NVIDIA NVDEC silicon hardware crop+resize (Scheme 2 fast path).
    /// Returns `Ok(true)` if HW scale is active, `Ok(false)` if cleared or gracefully fallen back to Phase 1.
    pub fn set_hw_crop_resize(&mut self, spec: Option<HwCropResizeSpec>) -> Result<bool, NativeDecoderError> {
        let norm = spec.map(HwCropResizeSpec::normalized);
        if norm == self.hw_crop_resize {
            return Ok(self.hw_scale_active);
        }
        if norm.is_some() && !self.supports_hw_crop_resize() {
            self.hw_crop_resize = None;
            self.hw_scale_active = false;
            return Ok(false);
        }
        self.hw_crop_resize = norm;
        if let Err(err) = self.open_codec(false) {
            if norm.is_some() {
                // Automatic safe fallback to Phase 1 full-frame CUVID if driver rejects crop/resize
                self.hw_crop_resize = None;
                self.hw_scale_disabled_for_session = true;
                self.hw_scale_active = false;
                self.open_codec(false)?;
                return Ok(false);
            }
            return Err(err);
        }
        Ok(self.hw_scale_active)
    }

    pub fn configure(&mut self, sps_pps: &[u8]) {
        if !sps_pps.is_empty() && !is_clearly_mismatched_codec(&self.codec_name, sps_pps) {
            let changed = !self.sps_pps.is_empty() && self.sps_pps.as_slice() != sps_pps;
            self.sps_pps.clear();
            self.sps_pps.extend_from_slice(sps_pps);
            self.sent_config = false;
            self.consecutive_hw_errors = 0;
            self.hw_reopen_attempted = false;
            // Proactively reopen CUVID when stream SPS/PPS changes (e.g. 1080p -> 2K/4K resolution upsize)
            // because FFmpeg cuviddec cannot grow CUDA surfaces in-place without returning EINVAL (-22).
            if changed && self.is_hwaccel && self.hw_successes > 0 && self.active_backend.contains("_cuvid") {
                self.hw_crop_resize = None;
                self.hw_scale_active = false;
                let _ = self.open_codec(false);
            }
        }
    }

    pub fn set_codec(&mut self, codec: &str) -> Result<(), NativeDecoderError> {
        let norm = normalize_codec(codec);
        if norm != self.codec_name {
            self.codec_name = norm.to_string();
            self.hw_failed_in_session = false;
            self.hw_reopen_attempted = false;
            self.hw_crop_resize = None;
            self.hw_scale_active = false;
            self.consecutive_hw_errors = 0;
            self.sps_pps.clear();
            self.sent_config = false;
            self.open_codec(false)?;
        }
        Ok(())
    }

    pub fn reset(&mut self) -> Result<(), NativeDecoderError> {
        self.sps_pps.clear();
        self.sent_config = false;
        self.hw_reopen_attempted = false;
        self.consecutive_hw_errors = 0;
        if self.hw_scale_active || self.hw_crop_resize.is_some() || self.is_hwaccel || self.hw_failed_in_session {
            self.hw_failed_in_session = false;
            self.hw_crop_resize = None;
            self.hw_scale_active = false;
            return self.open_codec(false);
        }
        if !self.ctx.is_null() {
            unsafe { (self.api.avcodec_flush_buffers)(self.ctx) };
        }
        Ok(())
    }

    fn close_codec_only(&mut self) {
        unsafe {
            if !self.parser.is_null() {
                (self.api.av_parser_close)(self.parser);
                self.parser = std::ptr::null_mut();
            }
            if !self.ctx.is_null() {
                (self.api.avcodec_free_context)(&mut self.ctx);
                self.ctx = std::ptr::null_mut();
            }
        }
    }

    fn open_codec(&mut self, force_software: bool) -> Result<(), NativeDecoderError> {
        self.close_codec_only();
        let allow_hw = self.prefer_hw && !force_software && !self.hw_failed_in_session;
        let candidates = candidate_decoders(&self.codec_name, allow_hw);
        let parser_id = match self.codec_name.as_str() {
            "hevc" => AV_CODEC_ID_HEVC,
            "av1" => AV_CODEC_ID_AV1,
            _ => AV_CODEC_ID_H264,
        };

        let mut last_err = NativeDecoderError::CodecNotFound(self.codec_name.clone());
        for (name, is_hw) in candidates {
            let cname = CString::new(name).unwrap();
            let codec_ptr = unsafe { (self.api.avcodec_find_decoder_by_name)(cname.as_ptr()) };
            if codec_ptr.is_null() {
                continue;
            }
            let ctx = unsafe { (self.api.avcodec_alloc_context3)(codec_ptr) };
            if ctx.is_null() {
                continue;
            }
            // Enable AV_CODEC_FLAG_LOW_DELAY so HW decoders (e.g. cuvid ulMaxDisplayDelay=0)
            // and SW decoders emit frames immediately with zero reorder buffering latency.
            let flags_k = CString::new("flags").unwrap();
            let flags_v = CString::new("+low_delay").unwrap();
            unsafe {
                (self.api.av_opt_set)(ctx, flags_k.as_ptr(), flags_v.as_ptr(), 0);
            }
            let mut applied_hw_scale = false;
            if is_hw && name.ends_with("_cuvid") && !self.hw_scale_disabled_for_session {
                if let Some(spec) = self.hw_crop_resize {
                    let resize_k = CString::new("resize").unwrap();
                    let resize_v = CString::new(format!("{}x{}", spec.out_w, spec.out_h)).unwrap();
                    let rc_res = unsafe {
                        (self.api.av_opt_set)(ctx, resize_k.as_ptr(), resize_v.as_ptr(), AV_OPT_SEARCH_CHILDREN)
                    };
                    let mut rc_crop = 0;
                    if spec.has_crop() {
                        let crop_k = CString::new("crop").unwrap();
                        let crop_v = CString::new(format!(
                            "{}x{}x{}x{}",
                            spec.crop_top, spec.crop_bottom, spec.crop_left, spec.crop_right
                        ))
                        .unwrap();
                        rc_crop = unsafe {
                            (self.api.av_opt_set)(ctx, crop_k.as_ptr(), crop_v.as_ptr(), AV_OPT_SEARCH_CHILDREN)
                        };
                    }
                    if rc_res == 0 && rc_crop == 0 {
                        applied_hw_scale = true;
                    }
                }
            }
            if !is_hw {
                let threads_k = CString::new("threads").unwrap();
                let threads_v = CString::new("4").unwrap();
                let ttype_k = CString::new("thread_type").unwrap();
                let ttype_v = CString::new("slice").unwrap();
                unsafe {
                    (self.api.av_opt_set)(ctx, threads_k.as_ptr(), threads_v.as_ptr(), 0);
                    (self.api.av_opt_set)(ctx, ttype_k.as_ptr(), ttype_v.as_ptr(), 0);
                }
            }
            let rc = unsafe { (self.api.avcodec_open2)(ctx, codec_ptr, std::ptr::null_mut()) };
            if rc < 0 {
                let mut tmp = ctx;
                unsafe { (self.api.avcodec_free_context)(&mut tmp) };
                if applied_hw_scale {
                    // Driver rejected CUVID crop/resize -> retry clean full-frame CUVID immediately
                    self.hw_crop_resize = None;
                    self.hw_scale_disabled_for_session = true;
                    self.hw_scale_active = false;
                    return self.open_codec(force_software);
                }
                last_err = NativeDecoderError::OpenFailed(name.to_string(), rc);
                continue;
            }
            self.ctx = ctx;
            self.parser = unsafe { (self.api.av_parser_init)(parser_id) };
            self.is_hwaccel = is_hw;
            self.hw_scale_active = applied_hw_scale;
            self.active_backend = if is_hw {
                if applied_hw_scale {
                    format!("native-hw:{name}+hwscale")
                } else {
                    format!("native-hw:{name}")
                }
            } else {
                format!("native-sw:{name}")
            };
            self.hw_successes = 0;
            self.consecutive_hw_errors = 0;
            self.sent_config = false;
            return Ok(());
        }
        Err(last_err)
    }

    fn send_and_drain(&mut self, bytes: &[u8]) -> Result<Option<DecodedFrame>, NativeDecoderError> {
        unsafe {
            (self.api.av_packet_unref)(self.pkt);
            let rc_alloc = (self.api.av_new_packet)(self.pkt, bytes.len() as c_int);
            if rc_alloc < 0 {
                return Err(NativeDecoderError::Decode(format!("av_new_packet rc={rc_alloc}")));
            }
            let pkt_head = &*(self.pkt as *const AvPacketHead);
            std::ptr::copy_nonoverlapping(bytes.as_ptr(), pkt_head.data, bytes.len());

            let rc_send = (self.api.avcodec_send_packet)(self.ctx, self.pkt);
            (self.api.av_packet_unref)(self.pkt);
            if rc_send < 0 {
                return Err(NativeDecoderError::Decode(format!("avcodec_send_packet rc={rc_send}")));
            }

            let mut latest: Option<DecodedFrame> = None;
            loop {
                let rc_recv = (self.api.avcodec_receive_frame)(self.ctx, self.frame);
                if rc_recv < 0 {
                    break;
                }
                let head = &*(self.frame as *const AvFrameHead);
                if head.width > 0 && head.height > 0 {
                    if let Some(df) = self.extract_frame(head) {
                        latest = Some(df);
                    }
                }
                (self.api.av_frame_unref)(self.frame);
            }
            Ok(latest)
        }
    }

    unsafe fn extract_frame(&self, head: &AvFrameHead) -> Option<DecodedFrame> {
        let w = head.width as usize;
        let h = head.height as usize;
        if head.data[0].is_null() || head.linesize[0] <= 0 {
            return None;
        }
        let y_stride = head.linesize[0] as usize;
        let hw_pre_cropped = self.hw_scale_active && self.hw_crop_resize.is_some_and(|s| s.has_crop());
        let hw_pre_resized = self.hw_scale_active;

        if head.format == self.api.pix_fmt_nv12 {
            if head.data[1].is_null() || head.linesize[1] <= 0 {
                return None;
            }
            let uv_h = h.div_ceil(2);
            let uv_w = w.div_ceil(2) * 2;
            let uv_stride = head.linesize[1] as usize;
            let (mut y_plane, mut uv_plane, v_plane) = self.plane_pool.acquire(w * h, uv_w * uv_h, 0);

            if y_stride == w {
                y_plane.extend_from_slice(std::slice::from_raw_parts(head.data[0], w * h));
            } else {
                for r in 0..h {
                    y_plane.extend_from_slice(std::slice::from_raw_parts(head.data[0].add(r * y_stride), w));
                }
            }
            if uv_stride == uv_w {
                uv_plane.extend_from_slice(std::slice::from_raw_parts(head.data[1], uv_w * uv_h));
            } else {
                for r in 0..uv_h {
                    uv_plane.extend_from_slice(std::slice::from_raw_parts(head.data[1].add(r * uv_stride), uv_w));
                }
            }
            return Some(DecodedFrame {
                width: w,
                height: h,
                format: NativePixelFormat::Nv12,
                y_plane,
                u_or_uv_plane: uv_plane,
                v_plane,
                hw_pre_cropped,
                hw_pre_resized,
                pool: Some(Arc::clone(&self.plane_pool)),
            });
        }

        if head.format == self.api.pix_fmt_yuv420p || head.format == self.api.pix_fmt_yuvj420p {
            if head.data[1].is_null() || head.data[2].is_null() {
                return None;
            }
            let cw = w.div_ceil(2);
            let ch = h.div_ceil(2);
            let u_stride = head.linesize[1] as usize;
            let v_stride = head.linesize[2] as usize;
            let (mut y_plane, mut u_plane, mut v_plane) =
                self.plane_pool.acquire(w * h, cw * ch, cw * ch);

            if y_stride == w {
                y_plane.extend_from_slice(std::slice::from_raw_parts(head.data[0], w * h));
            } else {
                for r in 0..h {
                    y_plane.extend_from_slice(std::slice::from_raw_parts(head.data[0].add(r * y_stride), w));
                }
            }
            if u_stride == cw {
                u_plane.extend_from_slice(std::slice::from_raw_parts(head.data[1], cw * ch));
            } else {
                for r in 0..ch {
                    u_plane.extend_from_slice(std::slice::from_raw_parts(head.data[1].add(r * u_stride), cw));
                }
            }
            if v_stride == cw {
                v_plane.extend_from_slice(std::slice::from_raw_parts(head.data[2], cw * ch));
            } else {
                for r in 0..ch {
                    v_plane.extend_from_slice(std::slice::from_raw_parts(head.data[2].add(r * v_stride), cw));
                }
            }
            return Some(DecodedFrame {
                width: w,
                height: h,
                format: NativePixelFormat::Yuv420p,
                y_plane,
                u_or_uv_plane: u_plane,
                v_plane,
                hw_pre_cropped,
                hw_pre_resized,
                pool: Some(Arc::clone(&self.plane_pool)),
            });
        }

        None
    }

    pub fn decode(&mut self, nalu_bytes: &[u8]) -> Result<Option<DecodedFrame>, NativeDecoderError> {
        if nalu_bytes.is_empty() || self.ctx.is_null() {
            return Ok(None);
        }
        // Silently ignore trailing packets from the previous codec during live hot-switch
        if is_clearly_mismatched_codec(&self.codec_name, nalu_bytes) {
            return Ok(None);
        }
        let owned;
        let data: &[u8] = if !self.sps_pps.is_empty() && !self.sent_config && !nalu_bytes.starts_with(&self.sps_pps) {
            let mut merged = Vec::with_capacity(self.sps_pps.len() + nalu_bytes.len());
            merged.extend_from_slice(&self.sps_pps);
            merged.extend_from_slice(nalu_bytes);
            owned = merged;
            self.sent_config = true;
            &owned
        } else {
            self.sent_config = true;
            nalu_bytes
        };

        match self.send_and_drain(data) {
            Ok(Some(df)) => {
                if self.is_hwaccel {
                    self.hw_successes += 1;
                    self.consecutive_hw_errors = 0;
                    self.hw_reopen_attempted = false;
                }
                Ok(Some(df))
            }
            Ok(None) => Ok(None),
            Err(err) => {
                // If NVDEC silicon hwscale failed mid-stream (e.g. resolution shrink invalidating crop),
                // safely revert to Phase 1 full-frame CUVID first before counting HW errors.
                if self.hw_scale_active {
                    self.hw_crop_resize = None;
                    self.hw_scale_active = false;
                    self.open_codec(false)?;
                    self.sent_config = false;
                    return self.decode(nalu_bytes);
                }
                // Defense-in-depth for CUVID resolution upsize (e.g. 1080p -> 2K/4K H.264):
                // cuviddec returns AVERROR(EINVAL) (-22) / AVERROR_EXTERNAL (-542398533) when CUDA surfaces
                // cannot grow in-place. Reopen a fresh HW context once before counting errors toward SW fallback.
                if self.is_hwaccel && !self.hw_reopen_attempted {
                    let msg = err.to_string();
                    if msg.contains("rc=-22") || msg.contains("rc=-542398533") {
                        self.hw_reopen_attempted = true;
                        self.open_codec(false)?;
                        self.sent_config = false;
                        return self.decode(nalu_bytes);
                    }
                }
                // If an unproven HW backend (hw_successes == 0, e.g. h264_qsv opening vacuously
                // without real Intel QSV hardware) fails on the first valid stream packet, fall back
                // to software immediately and replay this same packet so the initial IDR is never lost.
                // Once HW decode has proven working (hw_successes > 0), require 3 consecutive real
                // decode errors so 1-2 stale transition packets never poison HW decode.
                if self.is_hwaccel {
                    self.consecutive_hw_errors += 1;
                    if self.hw_successes == 0 || self.consecutive_hw_errors >= 3 {
                        self.hw_failed_in_session = true;
                        self.open_codec(true)?;
                        self.sent_config = false;
                        return self.decode(nalu_bytes);
                    }
                }
                self.sent_config = false;
                Err(err)
            }
        }
    }
}

impl Drop for NativeVideoDecoder {
    fn drop(&mut self) {
        self.close_codec_only();
        unsafe {
            if !self.pkt.is_null() {
                (self.api.av_packet_free)(&mut self.pkt);
            }
            if !self.frame.is_null() {
                (self.api.av_frame_free)(&mut self.frame);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn candidate_decoders_include_sw_fallback_and_platform_hw() {
        let h264_sw = candidate_decoders("h264", false);
        assert_eq!(h264_sw, vec![("h264", false)]);

        let hevc_sw = candidate_decoders("hevc", false);
        assert_eq!(hevc_sw, vec![("hevc", false)]);

        let av1_sw = candidate_decoders("av1", false);
        assert_eq!(av1_sw, vec![("libdav1d", false), ("av1", false)]);

        let h264_hw = candidate_decoders("h264", true);
        assert_eq!(h264_hw.last(), Some(&("h264", false)));
        #[cfg(any(target_os = "windows", target_os = "linux"))]
        assert!(h264_hw.contains(&("h264_cuvid", true)));
        #[cfg(target_os = "macos")]
        assert!(h264_hw.contains(&("h264_videotoolbox", true)));
    }
}
