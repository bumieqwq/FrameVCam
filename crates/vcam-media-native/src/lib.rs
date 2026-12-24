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
}

