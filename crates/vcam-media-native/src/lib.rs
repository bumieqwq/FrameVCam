//! Plan C Native Rust Media Kernel (`vcam-media-native`).
//!
//! Architecture highlights:
//! - Dynamically loads bundled `avcodec` + `avutil` shared libraries at runtime (`libloading`),
//!   eliminating Windows MSVC CRT linking conflicts and macOS 12.7 Homebrew `minos=15.0` breaks.
//! - Native Rust `NativeVideoDecoder` supporting H.264, H.265 (HEVC), and AV1 with automatic
//!   hardware decoder probing (CUVID / QSV / VideoToolbox) and transparent multi-threaded SW fallback.
//! - Complete GIL-free `NativeMediaSession`: dedicated Rust decode worker thread + single-frame
//!   cached SIMD pixel pipeline outputting RGB24 / NV12 / UYVY directly from native memory.

pub mod decoder;
pub mod ffmpeg_dyn;
pub mod session;

pub use decoder::{DecodedFrame, NativeDecoderError, NativePixelFormat, NativeVideoDecoder};
pub use ffmpeg_dyn::{discover_ffmpeg_libs, FfmpegApi, FfmpegLoadError};
pub use session::{NativeMediaSession, NativeSessionStats, NativeTransformParams};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn loads_bundled_ffmpeg_and_opens_h264_hevc_decoders() {
        let libs = discover_ffmpeg_libs(&[]);
        if libs.is_none() {
            // Skip gracefully on pure Rust runners without bundled FFmpeg libraries
            return;
        }
        let dec_h264 = NativeVideoDecoder::new("h264", true, &[]).expect("open h264");
        assert!(!dec_h264.ffmpeg_version().is_empty());
        assert!(dec_h264.active_backend().contains("h264"));

        let mut dec_hevc = NativeVideoDecoder::new("hevc", true, &[]).expect("open hevc");
        assert!(dec_hevc.active_backend().contains("hevc"));
        dec_hevc.set_codec("h264").expect("switch to h264");
        assert_eq!(dec_hevc.codec_name(), "h264");
    }

    #[test]
    fn filters_stale_cross_codec_nal_packets_without_false_positives() {
        use crate::decoder::is_clearly_mismatched_codec;

        let h264_sps = [0u8, 0, 0, 1, 0x67, 0x42, 0xC0, 0x1E];
        let h264_idr = [0u8, 0, 0, 1, 0x65, 0x88, 0x84, 0x21];
        let h264_p = [0u8, 0, 0, 1, 0x41, 0x9A, 0x22, 0x10];
        let hevc_vps = [0u8, 0, 0, 1, 0x40, 0x01, 0x0C, 0x01];
        let hevc_sps = [0u8, 0, 0, 1, 0x42, 0x01, 0x01, 0x01];
        let hevc_idr = [0u8, 0, 0, 1, 0x26, 0x01, 0xAF, 0x08];
        let hevc_trail = [0u8, 0, 0, 1, 0x02, 0x01, 0xD0, 0x11];

        // Valid packets must never be rejected for their own codec
        for pkt in [&h264_sps, &h264_idr, &h264_p] {
            assert!(!is_clearly_mismatched_codec("h264", pkt));
            assert!(is_clearly_mismatched_codec("hevc", pkt));
        }
        for pkt in [&hevc_vps, &hevc_sps, &hevc_idr, &hevc_trail] {
            assert!(!is_clearly_mismatched_codec("hevc", pkt));
            assert!(is_clearly_mismatched_codec("h264", pkt));
        }
    }
}

