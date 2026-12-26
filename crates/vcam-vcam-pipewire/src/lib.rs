//! Rootless, Secure-Boot-safe PipeWire `Video/Source` virtual camera backend.
//!
//! Dynamically loads `libpipewire-0.3.so.0` at runtime on Linux so:
//! - Building never requires `libpipewire-dev`, `clang`, or `bindgen` on any OS.
//! - Linux distributions without PipeWire still import `vcam_core` cleanly and fall back to `v4l2loopback`.
//! - Modern Wayland / Secure Boot / Flatpak desktops publish a native `FrameVCam` camera node with zero root.

pub mod spa_pod;
#[cfg(target_os = "linux")]
mod pw_ffi;

use thiserror::Error;

pub use spa_pod::PipeWireVideoFormat;

#[derive(Debug, Error)]
pub enum PipeWireError {
    #[error("PipeWire virtual camera is only supported on Linux")]
    UnsupportedPlatform,
    #[error("PipeWire runtime socket (pipewire-0) is not running in this session")]
    NoDaemon,
    #[error("failed to load libpipewire-0.3: {0}")]
    LoadFailed(String),
    #[error("PipeWire stream initialization failed: {0}")]
    StreamInit(String),
    #[error("invalid frame buffer length: expected >= {expected} bytes, got {actual}")]
    InvalidFrameSize { expected: usize, actual: usize },
    #[error("PipeWire virtual camera is already closed")]
    Closed,
}

/// Return `true` if a live PipeWire daemon socket and `libpipewire-0.3.so.0` are both available.
pub fn is_pipewire_runtime_available() -> bool {
    #[cfg(target_os = "linux")]
    {
        pw_ffi::is_runtime_available()
    }
    #[cfg(not(target_os = "linux"))]
    {
        false
    }
}

pub struct PipeWireVirtualCam {
    device_name: String,
    width: u32,
    height: u32,
    fps: u32,
    format: PipeWireVideoFormat,
    #[cfg(target_os = "linux")]
    inner: pw_ffi::LinuxPipeWireHandle,
}

impl PipeWireVirtualCam {
    pub fn open(
        device_name: &str,
        width: u32,
        height: u32,
        fps: u32,
        format: PipeWireVideoFormat,
    ) -> Result<Self, PipeWireError> {
        #[cfg(target_os = "linux")]
        {
            let inner = pw_ffi::LinuxPipeWireHandle::open(device_name, width, height, fps, format)?;
            Ok(Self {
                device_name: if device_name.trim().is_empty() {
                    "FrameVCam".to_string()
                } else {
                    device_name.trim().to_string()
                },
                width,
                height,
                fps: fps.max(1),
                format,
                inner,
            })
        }
        #[cfg(not(target_os = "linux"))]
        {
            let _ = (device_name, width, height, fps, format);
            Err(PipeWireError::UnsupportedPlatform)
        }
    }

    pub fn device_name(&self) -> &str {
        &self.device_name
    }

    pub fn width(&self) -> u32 {
        self.width
    }

    pub fn height(&self) -> u32 {
        self.height
    }

    pub fn fps(&self) -> u32 {
        self.fps
    }

    pub fn format(&self) -> PipeWireVideoFormat {
        self.format
    }

    pub fn send_frame(&mut self, data: &[u8]) -> Result<(), PipeWireError> {
        #[cfg(target_os = "linux")]
        {
            self.inner.send_frame(data)
        }
        #[cfg(not(target_os = "linux"))]
        {
            let _ = data;
            Err(PipeWireError::UnsupportedPlatform)
        }
    }

    pub fn set_inactive(&mut self) {
        #[cfg(target_os = "linux")]
        {
            self.inner.set_inactive();
        }
    }

    pub fn node_id(&self) -> Option<u32> {
        #[cfg(target_os = "linux")]
        {
            self.inner.node_id()
        }
        #[cfg(not(target_os = "linux"))]
        {
            None
        }
    }

    pub fn state_name(&self) -> &'static str {
        #[cfg(target_os = "linux")]
        {
            self.inner.state_name()
        }
        #[cfg(not(target_os = "linux"))]
        {
            "unsupported"
        }
    }

    pub fn is_streaming(&self) -> bool {
        #[cfg(target_os = "linux")]
        {
            self.inner.is_streaming()
        }
        #[cfg(not(target_os = "linux"))]
        {
            false
        }
    }

    pub fn frames_pushed(&self) -> u64 {
        #[cfg(target_os = "linux")]
        {
            self.inner.frames_pushed()
        }
        #[cfg(not(target_os = "linux"))]
        {
            0
        }
    }

    pub fn close(&mut self) {
        #[cfg(target_os = "linux")]
        {
            self.inner.close();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn gate_l4_format_parse_and_stride_math() {
        assert_eq!(PipeWireVideoFormat::parse("nv12"), PipeWireVideoFormat::Nv12);
        assert_eq!(PipeWireVideoFormat::parse("RGB24"), PipeWireVideoFormat::Rgb24);
        assert_eq!(PipeWireVideoFormat::parse("i420"), PipeWireVideoFormat::I420);
        assert_eq!(PipeWireVideoFormat::Nv12.frame_bytes(1920, 1080), 1920 * 1080 * 3 / 2);
        assert_eq!(PipeWireVideoFormat::Rgb24.stride_bytes(1280), 1280 * 3);
    }

    #[test]
    fn gate_l4_graceful_behavior_when_pipewire_unavailable_or_live() {
        let avail = is_pipewire_runtime_available();
        #[cfg(not(target_os = "linux"))]
        {
            assert!(!avail);
            let err = PipeWireVirtualCam::open("FrameVCam", 640, 480, 30, PipeWireVideoFormat::Nv12)
                .err()
                .expect("non-Linux must fail cleanly");
            assert!(matches!(err, PipeWireError::UnsupportedPlatform));
        }
        #[cfg(target_os = "linux")]
        {
            if avail {
                let mut cam = PipeWireVirtualCam::open(
                    "FrameVCam-UnitTest",
                    640,
                    480,
                    30,
                    PipeWireVideoFormat::Nv12,
                )
                .expect("live PipeWire daemon should register Video/Source node");
                // Wait up to 2000ms (polling, no fixed sleep guess) for PipeWire node assignment
                let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
                let mut nid = None;
                while std::time::Instant::now() < deadline {
                    if let Some(id) = cam.node_id() {
                        nid = Some(id);
                        break;
                    }
                    std::thread::sleep(std::time::Duration::from_millis(20));
                }
                assert!(nid.is_some(), "PipeWire Video/Source node_id should be assigned by daemon");
                let frame = vec![0x40u8; PipeWireVideoFormat::Nv12.frame_bytes(640, 480)];
                cam.send_frame(&frame).expect("send_frame should succeed");
                cam.set_inactive();
                cam.close();
            } else {
                let err = PipeWireVirtualCam::open("FrameVCam", 640, 480, 30, PipeWireVideoFormat::Nv12)
                    .err()
                    .expect("missing PipeWire daemon must return clean error");
                assert!(matches!(err, PipeWireError::NoDaemon | PipeWireError::LoadFailed(_)));
            }
        }
    }

    #[test]
    #[ignore = "stress test; run locally with `cargo test -p vcam-vcam-pipewire -- --ignored`"]
    fn gate_l4_pipewire_multires_lifecycle_and_concurrency_storm() {
        #[cfg(not(target_os = "linux"))]
        {
            assert!(!is_pipewire_runtime_available());
            return;
        }
        #[cfg(target_os = "linux")]
        {
            if !is_pipewire_runtime_available() {
                return;
            }
            let modes: &[(u32, u32, u32, PipeWireVideoFormat)] = &[
                (640, 480, 30, PipeWireVideoFormat::Nv12),
                (1280, 720, 60, PipeWireVideoFormat::Nv12),
                (1920, 1080, 60, PipeWireVideoFormat::Nv12),
                (3840, 2160, 60, PipeWireVideoFormat::Nv12),
                (1080, 1920, 60, PipeWireVideoFormat::Nv12),
            ];
            let payloads: Vec<Vec<u8>> = modes
                .iter()
                .enumerate()
                .map(|(idx, &(w, h, _, fmt))| vec![((idx * 41 + 29) & 0xFF) as u8; fmt.frame_bytes(w, h)])
                .collect();

            for cycle in 0..40usize {
                let m = cycle % modes.len();
                let (w, h, fps, fmt) = modes[m];
                let mut cam = PipeWireVirtualCam::open("FrameVCam-Storm", w, h, fps, fmt)
                    .expect("storm open PipeWire cam");
                let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
                while cam.node_id().is_none() && std::time::Instant::now() < deadline {
                    std::thread::sleep(std::time::Duration::from_millis(10));
                }
                assert!(cam.node_id().is_some(), "cycle {cycle}: PipeWire node_id never assigned");
                for _ in 0..10 {
                    cam.send_frame(&payloads[m]).expect("storm send_frame");
                }
                cam.set_inactive();
                cam.close();
                // Double-close must be idempotent and safe
                cam.close();
                assert_eq!(cam.state_name(), "closed");
                assert!(cam.node_id().is_none());
            }
        }
    }
}
