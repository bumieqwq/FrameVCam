//! Complete GIL-free Native Rust Media Session:
//! Bounded keyframe-preserving decode queue + dedicated OS decode thread + single-frame SIMD cache.

use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, RwLock};
use std::thread::{self, JoinHandle};

use crossbeam_channel::{bounded, Receiver, Sender, TrySendError};
use vcam_proto::pixel::{transform_rgb24_simd, CropSpec, OutputPixelFormat};

use crate::decoder::{DecodedFrame, NativeDecoderError, NativeVideoDecoder};

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct NativeTransformParams {
    pub crop_x: f32,
    pub crop_y: f32,
    pub crop_w: f32,
    pub crop_h: f32,
    pub rotation_deg: u16,
    pub mirror_h: bool,
    pub stretch: bool,
    pub out_w: usize,
    pub out_h: usize,
}

impl NativeTransformParams {
    fn key(&self, fmt: OutputPixelFormat) -> (u32, u32, u32, u32, u16, bool, bool, usize, usize, u8) {
        (
            (self.crop_x * 100_000.0).round() as u32,
            (self.crop_y * 100_000.0).round() as u32,
            (self.crop_w * 100_000.0).round() as u32,
            (self.crop_h * 100_000.0).round() as u32,
            self.rotation_deg % 360,
            self.mirror_h,
            self.stretch,
            self.out_w,
            self.out_h,
            fmt as u8,
        )
    }
}

#[derive(Debug, Clone)]
pub struct NativeSessionStats {
    pub decoded_frames: u64,
    pub dropped_frames: u64,
    pub active_backend: String,
    pub codec: String,
    pub ffmpeg_version: String,
}

enum WorkerCmd {
    Config(Vec<u8>),
    Codec(String),
    Reset,
    Frame {
        nalu: Vec<u8>,
        stream_rotation: u16,
    },
    Stop,
}

struct LatestSlot {
    seq: u64,
    stream_rotation: u16,
    frame: Option<DecodedFrame>,
    cached_rgb_src: Option<Vec<u8>>,
    cached_out_key: Option<(u32, u32, u32, u32, u16, bool, bool, usize, usize, u8)>,
    cached_out_bytes: Option<Vec<u8>>,
}

/// Full native Rust media worker running outside Python's GIL.
pub struct NativeMediaSession {
    tx: Sender<WorkerCmd>,
    latest: Arc<RwLock<LatestSlot>>,
    decoded_count: Arc<AtomicU64>,
    dropped_count: Arc<AtomicU64>,
    backend_info: Arc<RwLock<(String, String, String)>>,
    worker: Option<JoinHandle<()>>,
}

impl NativeMediaSession {
    pub fn start(
        codec: &str,
        prefer_hw: bool,
        hint_dirs: Vec<PathBuf>,
    ) -> Result<Self, NativeDecoderError> {
        let mut decoder = NativeVideoDecoder::new(codec, prefer_hw, &hint_dirs)?;
        let initial_info = (
            decoder.active_backend().to_string(),
            decoder.codec_name().to_string(),
            decoder.ffmpeg_version().to_string(),
        );

        let (tx, rx): (Sender<WorkerCmd>, Receiver<WorkerCmd>) = bounded(6);
        let latest = Arc::new(RwLock::new(LatestSlot {
            seq: 0,
            stream_rotation: 0,
            frame: None,
            cached_rgb_src: None,
            cached_out_key: None,
            cached_out_bytes: None,
        }));
        let decoded_count = Arc::new(AtomicU64::new(0));
        let dropped_count = Arc::new(AtomicU64::new(0));
        let backend_info = Arc::new(RwLock::new(initial_info));

        let latest_w = Arc::clone(&latest);
        let decoded_w = Arc::clone(&decoded_count);
        let backend_w = Arc::clone(&backend_info);

        let worker = thread::Builder::new()
            .name("vcam-rust-native-decode".into())
            .spawn(move || {
                while let Ok(cmd) = rx.recv() {
                    match cmd {
                        WorkerCmd::Stop => break,
                        WorkerCmd::Config(cfg) => decoder.configure(&cfg),
                        WorkerCmd::Reset => {
                            let _ = decoder.reset();
                            if let Ok(mut slot) = latest_w.write() {
                                slot.frame = None;
                                slot.cached_rgb_src = None;
                                slot.cached_out_key = None;
                                slot.cached_out_bytes = None;
                                slot.seq += 1;
                            }
                        }
                        WorkerCmd::Codec(c) => {
                            if decoder.set_codec(&c).is_ok() {
                                if let Ok(mut info) = backend_w.write() {
                                    info.0 = decoder.active_backend().to_string();
                                    info.1 = decoder.codec_name().to_string();
                                }
                            }
                        }
                        WorkerCmd::Frame {
                            nalu,
                            stream_rotation,
                        } => {
                            if let Ok(Some(df)) = decoder.decode(&nalu) {
                                let seq = decoded_w.fetch_add(1, Ordering::Relaxed) + 1;
                                if let Ok(mut info) = backend_w.write() {
                                    if info.0 != decoder.active_backend() {
                                        info.0 = decoder.active_backend().to_string();
                                    }
                                }
                                if let Ok(mut slot) = latest_w.write() {
                                    slot.seq = seq;
                                    slot.stream_rotation = stream_rotation;
                                    slot.frame = Some(df);
                                    slot.cached_rgb_src = None;
                                    slot.cached_out_key = None;
                                    slot.cached_out_bytes = None;
                                }
                            }
                        }
                    }
                }
            })
            .map_err(|e| NativeDecoderError::Decode(e.to_string()))?;

        Ok(Self {
            tx,
            latest,
            decoded_count,
            dropped_count,
            backend_info,
            worker: Some(worker),
        })
    }

    pub fn submit_config(&self, sps_pps: Vec<u8>) {
        let _ = self.tx.send(WorkerCmd::Config(sps_pps));
    }

    pub fn submit_codec(&self, codec: String) {
        let _ = self.tx.send(WorkerCmd::Codec(codec));
    }

    pub fn submit_reset(&self) {
        let _ = self.tx.send(WorkerCmd::Reset);
    }

    /// Submit an access unit without blocking network callers (drops non-keyframes if backlogged).
    pub fn submit_frame(&self, nalu: Vec<u8>, stream_rotation: u16, is_keyframe: bool) {
        let cmd = WorkerCmd::Frame {
            nalu,
            stream_rotation,
        };
        match self.tx.try_send(cmd) {
            Ok(()) => {}
            Err(TrySendError::Full(cmd)) => {
                if is_keyframe {
                    // Blocking briefly for keyframe preserves GOP integrity
                    let _ = self.tx.send(cmd);
                } else {
                    self.dropped_count.fetch_add(1, Ordering::Relaxed);
                }
            }
            Err(TrySendError::Disconnected(_)) => {}
        }
    }

    pub fn stats(&self) -> NativeSessionStats {
        let (backend, codec, ffver) = self
            .backend_info
            .read()
            .map(|g| g.clone())
            .unwrap_or_default();
        NativeSessionStats {
            decoded_frames: self.decoded_count.load(Ordering::Relaxed),
            dropped_frames: self.dropped_count.load(Ordering::Relaxed),
            active_backend: backend,
            codec,
            ffmpeg_version: ffver,
        }
    }

    /// Fetch latest decoded frame transformed into `out_fmt` (RGB24 / NV12 / UYVY), with single-frame cache reuse.
    pub fn render_latest(
        &self,
        params: NativeTransformParams,
        out_fmt: OutputPixelFormat,
    ) -> Result<Option<(u64, Vec<u8>)>, NativeDecoderError> {
        let mut slot = self
            .latest
            .write()
            .map_err(|_| NativeDecoderError::Decode("slot lock poisoned".into()))?;
        let Some(ref frame) = slot.frame else {
            return Ok(None);
        };
        let eff_rot = (params.rotation_deg + slot.stream_rotation) % 360;
        let eff_params = NativeTransformParams {
            rotation_deg: eff_rot,
            ..params
        };
        let key = eff_params.key(out_fmt);
        if slot.cached_out_key == Some(key) {
            if let Some(ref bytes) = slot.cached_out_bytes {
                return Ok(Some((slot.seq, bytes.clone())));
            }
        }

        // Fast zero-RGB path: full-frame 0-deg NV12 output at identical dimensions
        let is_full_crop = eff_params.crop_x <= 1e-4
            && eff_params.crop_y <= 1e-4
            && eff_params.crop_w >= 0.9999
            && eff_params.crop_h >= 0.9999;
        if out_fmt == OutputPixelFormat::Nv12
            && eff_rot == 0
            && !eff_params.mirror_h
            && is_full_crop
            && frame.width == eff_params.out_w
            && frame.height == eff_params.out_h
        {
            let nv12 = frame.to_packed_nv12();
            slot.cached_out_key = Some(key);
            slot.cached_out_bytes = Some(nv12.clone());
            return Ok(Some((slot.seq, nv12)));
        }

        let src_w = frame.width;
        let src_h = frame.height;
        if slot.cached_rgb_src.is_none() {
            slot.cached_rgb_src = Some(frame.to_rgb24_simd()?);
        }
        let src_rgb = slot.cached_rgb_src.as_deref().unwrap();
        let out = transform_rgb24_simd(
            src_rgb,
            src_w,
            src_h,
            CropSpec {
                x: eff_params.crop_x,
                y: eff_params.crop_y,
                w: eff_params.crop_w,
                h: eff_params.crop_h,
            },
            eff_params.rotation_deg,
            eff_params.mirror_h,
            eff_params.stretch,
            eff_params.out_w,
            eff_params.out_h,
            out_fmt,
        )
        .map_err(|e| NativeDecoderError::Decode(e.to_string()))?;

        slot.cached_out_key = Some(key);
        slot.cached_out_bytes = Some(out.clone());
        Ok(Some((slot.seq, out)))
    }
}

impl Drop for NativeMediaSession {
    fn drop(&mut self) {
        let _ = self.tx.send(WorkerCmd::Stop);
        if let Some(h) = self.worker.take() {
            let _ = h.join();
        }
    }
}
