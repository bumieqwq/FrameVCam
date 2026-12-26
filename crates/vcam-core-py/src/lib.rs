//! PyO3 native extension module (`vcam_core`) — GIL-free protocol, FEC, TS mux, ADB 5037, and SIMD pixel ops.

use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use numpy::{ndarray::Array3, PyArray1, PyArray3, PyReadonlyArray3, PyUntypedArrayMethods};
use pyo3::buffer::PyBuffer;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};

use vcam_media_native::{
    DecodedFrame, HwCropResizeSpec, NativeMediaSession, NativeTransformParams, NativeVideoDecoder,
};
use vcam_proto::adb::AdbClient;
use vcam_proto::framing::{
    pack_frame, pack_heartbeat_echo, parse_heartbeat_echo, FrameParser, MsgType, MAX_PAYLOAD_SIZE,
};
use vcam_proto::mpegts::RawVideoTsMuxer;
use vcam_proto::pixel::{
    convert_rgb24_to_format, nv12_to_rgb24_simd, pixel_thread_count, transform_nv12_simd,
    transform_rgb24_simd, yuv420p_to_rgb24_simd, CropSpec, OutputPixelFormat,
};
use vcam_proto::shm::{
    ShmPixelFormat, ShmReadOutcome, ShmVideoReader, ShmVideoWriter, DEFAULT_SHM_NAME,
};
use vcam_proto::udp::{fragment_udp_frame, RsFecBlock, UdpMediaAssembler};
use vcam_vcam_pipewire::{is_pipewire_runtime_available, PipeWireVideoFormat, PipeWireVirtualCam};

#[pyclass(name = "RustFrameParser")]
struct PyFrameParser {
    inner: FrameParser,
}

#[pymethods]
impl PyFrameParser {
    #[new]
    #[pyo3(signature = (max_payload_size = MAX_PAYLOAD_SIZE))]
    fn new(max_payload_size: usize) -> Self {
        Self {
            inner: FrameParser::new(max_payload_size),
        }
    }

    #[getter]
    fn dropped_bytes(&self) -> u64 {
        self.inner.dropped_bytes
    }

    fn reset(&mut self) {
        self.inner.reset();
    }

    /// Feed raw TCP bytes and return list of `(msg_type_int, flags_int, payload_bytes)`.
    fn feed<'py>(&mut self, py: Python<'py>, chunk: &[u8]) -> Vec<(u8, u16, Bound<'py, PyBytes>)> {
        let pkts = py.detach(|| self.inner.feed(chunk));
        pkts.into_iter()
            .map(|p| (p.msg_type as u8, p.flags, PyBytes::new(py, &p.payload)))
            .collect()
    }
}

#[pyclass(name = "RustUdpAssembler")]
struct PyUdpAssembler {
    inner: UdpMediaAssembler,
}

#[pymethods]
impl PyUdpAssembler {
    #[new]
    #[pyo3(signature = (max_frame_age_sec = 0.06, pli_cooldown_sec = 0.40))]
    fn new(max_frame_age_sec: f64, pli_cooldown_sec: f64) -> Self {
        Self {
            inner: UdpMediaAssembler::new(max_frame_age_sec, pli_cooldown_sec),
        }
    }

    fn reset(&mut self, session_id: u16) {
        self.inner.reset(session_id);
    }

    fn compute_loss_pct(&mut self, now_sec: f64) -> f64 {
        self.inner.compute_loss_pct(now_sec)
    }

    /// Feed raw UDP datagram bytes.
    /// Returns `(Optional[(frame_seq, payload_bytes, rotation_deg, is_keyframe)], should_pli, Optional[(frame_seq, missing_indices)])`.
    #[allow(clippy::type_complexity)]
    fn feed_raw<'py>(
        &mut self,
        py: Python<'py>,
        data: &[u8],
        now_sec: f64,
    ) -> (
        Option<(u32, Bound<'py, PyBytes>, u16, bool)>,
        bool,
        Option<(u32, Vec<u16>)>,
    ) {
        let (frame_opt, pli, nack_opt) = py.detach(|| self.inner.feed_raw(data, now_sec));
        let frame_py = frame_opt.map(|f| {
            (
                f.frame_seq,
                PyBytes::new(py, &f.payload),
                f.rotation_deg,
                f.is_keyframe,
            )
        });
        let nack_py = nack_opt.map(|n| (n.frame_seq, n.missing_indices));
        (frame_py, pli, nack_py)
    }
}

#[pyclass(name = "RustTsMuxer")]
struct PyTsMuxer {
    inner: RawVideoTsMuxer,
}

#[pymethods]
impl PyTsMuxer {
    #[new]
    #[pyo3(signature = (codec = "h264"))]
    fn new(codec: &str) -> Self {
        Self {
            inner: RawVideoTsMuxer::new(codec),
        }
    }

    #[getter]
    fn stream_type(&self) -> u8 {
        self.inner.stream_type()
    }

    fn set_codec(&mut self, codec: &str) {
        self.inner.set_codec(codec);
    }

    #[pyo3(signature = (annex_b, is_keyframe, sps_pps = None, pts90k = None))]
    fn mux_access_unit<'py>(
        &mut self,
        py: Python<'py>,
        annex_b: &[u8],
        is_keyframe: bool,
        sps_pps: Option<&[u8]>,
        pts90k: Option<u64>,
    ) -> Bound<'py, PyBytes> {
        let cfg = sps_pps.unwrap_or(&[]);
        let out = py.detach(|| {
            self.inner
                .mux_access_unit(annex_b, is_keyframe, cfg, pts90k)
        });
        PyBytes::new(py, &out)
    }
}

#[pyclass(name = "RustAdbClient")]
struct PyAdbClient {
    inner: AdbClient,
}

#[pymethods]
impl PyAdbClient {
    #[new]
    #[pyo3(signature = (port = 5037, timeout_ms = 4000))]
    fn new(port: u16, timeout_ms: u64) -> Self {
        Self {
            inner: AdbClient::new(port, timeout_ms),
        }
    }

    fn is_server_running(&self, py: Python<'_>) -> bool {
        py.detach(|| self.inner.is_server_running())
    }

    fn server_version(&self, py: Python<'_>) -> PyResult<u32> {
        py.detach(|| self.inner.server_version())
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))
    }

    fn list_devices_raw(&self, py: Python<'_>) -> PyResult<String> {
        py.detach(|| self.inner.list_devices_raw())
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))
    }

    fn reverse_forward(
        &self,
        py: Python<'_>,
        serial: &str,
        remote_spec: &str,
        local_spec: &str,
    ) -> PyResult<()> {
        py.detach(|| self.inner.reverse_forward(serial, remote_spec, local_spec))
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))
    }

    fn shell(&self, py: Python<'_>, serial: &str, command: &str) -> PyResult<String> {
        py.detach(|| self.inner.shell(serial, command))
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))
    }
}

#[pyfunction]
#[pyo3(signature = (msg_type, payload = None, flags = 0))]
fn rust_pack_frame<'py>(
    py: Python<'py>,
    msg_type: u8,
    payload: Option<&[u8]>,
    flags: u16,
) -> PyResult<Bound<'py, PyBytes>> {
    let mt = MsgType::from_u8(msg_type)
        .ok_or_else(|| PyValueError::new_err(format!("invalid msg_type: {msg_type}")))?;
    let bytes = pack_frame(mt, payload.unwrap_or(&[]), flags)
        .map_err(|e| PyValueError::new_err(e.to_string()))?;
    Ok(PyBytes::new(py, &bytes))
}

#[pyfunction]
fn rust_pack_heartbeat_echo<'py>(
    py: Python<'py>,
    client_payload: &[u8],
    rx_loss_pct: f64,
    rx_fps: f64,
) -> Bound<'py, PyBytes> {
    let bytes = pack_heartbeat_echo(client_payload, rx_loss_pct, rx_fps);
    PyBytes::new(py, &bytes)
}

#[pyfunction]
fn rust_parse_heartbeat_echo(payload: &[u8]) -> Option<(u64, Option<f64>, Option<f64>)> {
    parse_heartbeat_echo(payload)
}

#[pyfunction]
#[pyo3(signature = (session_id, frame_seq, flags, payload, max_frag_payload = 1180))]
fn rust_fragment_udp_frame<'py>(
    py: Python<'py>,
    session_id: u16,
    frame_seq: u32,
    flags: u16,
    payload: &[u8],
    max_frag_payload: usize,
) -> Vec<Bound<'py, PyBytes>> {
    let frags = py.detach(|| {
        fragment_udp_frame(session_id, frame_seq, flags, payload, max_frag_payload)
    });
    frags.into_iter().map(|f| PyBytes::new(py, &f)).collect()
}

/// SIMD Reed-Solomon FEC encode: returns `(shard_size, orig_len, data_shards, parity_shards)`.
#[pyfunction]
#[pyo3(signature = (payload, max_shard_bytes = 1180, parity_ratio = 0.15))]
#[allow(clippy::type_complexity)]
fn rust_rs_fec_encode<'py>(
    py: Python<'py>,
    payload: &[u8],
    max_shard_bytes: usize,
    parity_ratio: f32,
) -> PyResult<(usize, usize, Vec<Bound<'py, PyBytes>>, Vec<Bound<'py, PyBytes>>)> {
    let (shard_sz, orig_len, data, parity) =
        py.detach(|| RsFecBlock::encode(payload, max_shard_bytes, parity_ratio))
            .map_err(|e| PyValueError::new_err(e.to_string()))?;
    let py_data = data.into_iter().map(|s| PyBytes::new(py, &s)).collect();
    let py_parity = parity.into_iter().map(|s| PyBytes::new(py, &s)).collect();
    Ok((shard_sz, orig_len, py_data, py_parity))
}

/// SIMD Reed-Solomon FEC recover from arbitrary received original & parity shard slices.
#[pyfunction]
fn rust_rs_fec_decode<'py>(
    py: Python<'py>,
    data_cnt: usize,
    parity_cnt: usize,
    shard_size: usize,
    original_len: usize,
    received_original: Vec<(usize, Vec<u8>)>,
    received_parity: Vec<(usize, Vec<u8>)>,
) -> PyResult<Bound<'py, PyBytes>> {
    let out = py
        .detach(|| {
            let orig_refs: Vec<(usize, &[u8])> = received_original
                .iter()
                .map(|(i, b)| (*i, b.as_slice()))
                .collect();
            let par_refs: Vec<(usize, &[u8])> = received_parity
                .iter()
                .map(|(i, b)| (*i, b.as_slice()))
                .collect();
            RsFecBlock::decode(
                data_cnt,
                parity_cnt,
                shard_size,
                original_len,
                &orig_refs,
                &par_refs,
            )
        })
        .map_err(|e| PyValueError::new_err(e.to_string()))?;
    Ok(PyBytes::new(py, &out))
}

/// Zero-copy borrow RGB24 ndarray -> GIL-free SIMD crop/rotate/mirror/resize -> RGB24 `(H, W, 3)` ndarray.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn rust_transform_rgb24<'py>(
    py: Python<'py>,
    frame: PyReadonlyArray3<'py, u8>,
    crop_x: f32,
    crop_y: f32,
    crop_w: f32,
    crop_h: f32,
    rotation_deg: u16,
    mirror_h: bool,
    stretch: bool,
    out_w: usize,
    out_h: usize,
) -> PyResult<Bound<'py, PyArray3<u8>>> {
    let shape = frame.shape();
    if shape.len() != 3 || shape[2] != 3 {
        return Err(PyValueError::new_err("expected (H, W, 3) uint8 RGB24 frame"));
    }
    let (src_h, src_w) = (shape[0], shape[1]);
    let slice = frame
        .as_slice()
        .map_err(|_| PyValueError::new_err("frame must be C-contiguous uint8"))?;
    let crop = CropSpec {
        x: crop_x,
        y: crop_y,
        w: crop_w,
        h: crop_h,
    };

    let out = py
        .detach(|| {
            transform_rgb24_simd(
                slice,
                src_w,
                src_h,
                crop,
                rotation_deg,
                mirror_h,
                stretch,
                out_w,
                out_h,
                OutputPixelFormat::Rgb24,
            )
        })
        .map_err(|e| PyValueError::new_err(e.to_string()))?;

    let arr = Array3::from_shape_vec((out_h, out_w, 3), out)
        .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
    Ok(PyArray3::from_owned_array(py, arr))
}

/// Zero-copy borrow RGB24 ndarray -> GIL-free SIMD transform -> flat native `nv12`/`uyvy` uint8 buffer.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn rust_transform_rgb24_to_vcam<'py>(
    py: Python<'py>,
    frame: PyReadonlyArray3<'py, u8>,
    crop_x: f32,
    crop_y: f32,
    crop_w: f32,
    crop_h: f32,
    rotation_deg: u16,
    mirror_h: bool,
    stretch: bool,
    out_w: usize,
    out_h: usize,
    pixel_format: &str,
) -> PyResult<Bound<'py, PyArray1<u8>>> {
    let shape = frame.shape();
    if shape.len() != 3 || shape[2] != 3 {
        return Err(PyValueError::new_err("expected (H, W, 3) uint8 RGB24 frame"));
    }
    let (src_h, src_w) = (shape[0], shape[1]);
    let slice = frame
        .as_slice()
        .map_err(|_| PyValueError::new_err("frame must be C-contiguous uint8"))?;
    let crop = CropSpec {
        x: crop_x,
        y: crop_y,
        w: crop_w,
        h: crop_h,
    };
    let fmt = OutputPixelFormat::parse(pixel_format);

    let out = py
        .detach(|| {
            transform_rgb24_simd(
                slice,
                src_w,
                src_h,
                crop,
                rotation_deg,
                mirror_h,
                stretch,
                out_w,
                out_h,
                fmt,
            )
        })
        .map_err(|e| PyValueError::new_err(e.to_string()))?;

    Ok(PyArray1::from_vec(py, out))
}

/// Convert RGB24 ndarray directly to packed `nv12` or `uyvy` via Rust SIMD (GIL-free).
#[pyfunction]
fn rust_convert_rgb24_to_vcam<'py>(
    py: Python<'py>,
    frame: PyReadonlyArray3<'py, u8>,
    pixel_format: &str,
) -> PyResult<Bound<'py, PyArray1<u8>>> {
    let shape = frame.shape();
    if shape.len() != 3 || shape[2] != 3 {
        return Err(PyValueError::new_err("expected (H, W, 3) uint8 RGB24 frame"));
    }
    let (h, w) = (shape[0], shape[1]);
    let slice = frame
        .as_slice()
        .map_err(|_| PyValueError::new_err("frame must be C-contiguous uint8"))?;
    let fmt = OutputPixelFormat::parse(pixel_format);
    let out = py
        .detach(|| convert_rgb24_to_format(slice, w, h, fmt))
        .map_err(|e| PyValueError::new_err(e.to_string()))?;
    Ok(PyArray1::from_vec(py, out))
}

/// Zero-copy PyBuffer borrow of PyAV YUV420p planes -> GIL-free SIMD RGB24 conversion.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn rust_yuv420p_planes_to_rgb24<'py>(
    py: Python<'py>,
    y_buf: PyBuffer<u8>,
    u_buf: PyBuffer<u8>,
    v_buf: PyBuffer<u8>,
    y_stride: usize,
    u_stride: usize,
    v_stride: usize,
    width: usize,
    height: usize,
) -> PyResult<Bound<'py, PyArray3<u8>>> {
    if !y_buf.is_c_contiguous() || !u_buf.is_c_contiguous() || !v_buf.is_c_contiguous() {
        return Err(PyValueError::new_err("YUV plane buffers must be contiguous"));
    }
    let y_ptr = y_buf.buf_ptr() as usize;
    let y_len = y_buf.len_bytes();
    let u_ptr = u_buf.buf_ptr() as usize;
    let u_len = u_buf.len_bytes();
    let v_ptr = v_buf.buf_ptr() as usize;
    let v_len = v_buf.len_bytes();

    let rgb = py
        .detach(|| {
            let y = unsafe { std::slice::from_raw_parts(y_ptr as *const u8, y_len) };
            let u = unsafe { std::slice::from_raw_parts(u_ptr as *const u8, u_len) };
            let v = unsafe { std::slice::from_raw_parts(v_ptr as *const u8, v_len) };
            yuv420p_to_rgb24_simd(y, u, v, y_stride, u_stride, v_stride, width, height)
        })
        .map_err(|e| PyValueError::new_err(e.to_string()))?;

    let arr = Array3::from_shape_vec((height, width, 3), rgb)
        .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
    Ok(PyArray3::from_owned_array(py, arr))
}

/// Zero-copy PyBuffer borrow of PyAV NV12 planes -> GIL-free SIMD RGB24 conversion.
#[pyfunction]
fn rust_nv12_planes_to_rgb24<'py>(
    py: Python<'py>,
    y_buf: PyBuffer<u8>,
    uv_buf: PyBuffer<u8>,
    y_stride: usize,
    uv_stride: usize,
    width: usize,
    height: usize,
) -> PyResult<Bound<'py, PyArray3<u8>>> {
    if !y_buf.is_c_contiguous() || !uv_buf.is_c_contiguous() {
        return Err(PyValueError::new_err("NV12 plane buffers must be contiguous"));
    }
    let y_ptr = y_buf.buf_ptr() as usize;
    let y_len = y_buf.len_bytes();
    let uv_ptr = uv_buf.buf_ptr() as usize;
    let uv_len = uv_buf.len_bytes();

    let rgb = py
        .detach(|| {
            let y = unsafe { std::slice::from_raw_parts(y_ptr as *const u8, y_len) };
            let uv = unsafe { std::slice::from_raw_parts(uv_ptr as *const u8, uv_len) };
            nv12_to_rgb24_simd(y, uv, y_stride, uv_stride, width, height)
        })
        .map_err(|e| PyValueError::new_err(e.to_string()))?;

    let arr = Array3::from_shape_vec((height, width, 3), rgb)
        .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
    Ok(PyArray3::from_owned_array(py, arr))
}

/// Zero-copy PyBuffer borrow of PyAV NV12 planes -> direct multi-core Rayon YUV crop/rotate/resize -> RGB24.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn rust_transform_nv12_to_rgb24<'py>(
    py: Python<'py>,
    y_buf: PyBuffer<u8>,
    uv_buf: PyBuffer<u8>,
    y_stride: usize,
    uv_stride: usize,
    src_w: usize,
    src_h: usize,
    crop_x: f32,
    crop_y: f32,
    crop_w: f32,
    crop_h: f32,
    rotation_deg: u16,
    mirror_h: bool,
    stretch: bool,
    out_w: usize,
    out_h: usize,
) -> PyResult<Bound<'py, PyArray3<u8>>> {
    if !y_buf.is_c_contiguous() || !uv_buf.is_c_contiguous() {
        return Err(PyValueError::new_err("NV12 plane buffers must be contiguous"));
    }
    let y_ptr = y_buf.buf_ptr() as usize;
    let y_len = y_buf.len_bytes();
    let uv_ptr = uv_buf.buf_ptr() as usize;
    let uv_len = uv_buf.len_bytes();
    let crop = CropSpec {
        x: crop_x,
        y: crop_y,
        w: crop_w,
        h: crop_h,
    };
    let eff_w = (out_w.max(16)) & !1;
    let eff_h = (out_h.max(16)) & !1;

    let rgb = py
        .detach(|| {
            let y = unsafe { std::slice::from_raw_parts(y_ptr as *const u8, y_len) };
            let uv = unsafe { std::slice::from_raw_parts(uv_ptr as *const u8, uv_len) };
            transform_nv12_simd(
                y,
                uv,
                y_stride,
                uv_stride,
                src_w,
                src_h,
                crop,
                rotation_deg,
                mirror_h,
                stretch,
                eff_w,
                eff_h,
                OutputPixelFormat::Rgb24,
            )
        })
        .map_err(|e| PyValueError::new_err(e.to_string()))?;

    let arr = Array3::from_shape_vec((eff_h, eff_w, 3), rgb)
        .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
    Ok(PyArray3::from_owned_array(py, arr))
}

/// Zero-copy PyBuffer borrow of PyAV NV12 planes -> direct multi-core Rayon YUV crop/rotate/resize -> NV12/UYVY.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn rust_transform_nv12_to_vcam<'py>(
    py: Python<'py>,
    y_buf: PyBuffer<u8>,
    uv_buf: PyBuffer<u8>,
    y_stride: usize,
    uv_stride: usize,
    src_w: usize,
    src_h: usize,
    crop_x: f32,
    crop_y: f32,
    crop_w: f32,
    crop_h: f32,
    rotation_deg: u16,
    mirror_h: bool,
    stretch: bool,
    out_w: usize,
    out_h: usize,
    pixel_format: &str,
) -> PyResult<Bound<'py, PyArray1<u8>>> {
    if !y_buf.is_c_contiguous() || !uv_buf.is_c_contiguous() {
        return Err(PyValueError::new_err("NV12 plane buffers must be contiguous"));
    }
    let y_ptr = y_buf.buf_ptr() as usize;
    let y_len = y_buf.len_bytes();
    let uv_ptr = uv_buf.buf_ptr() as usize;
    let uv_len = uv_buf.len_bytes();
    let crop = CropSpec {
        x: crop_x,
        y: crop_y,
        w: crop_w,
        h: crop_h,
    };
    let fmt = OutputPixelFormat::parse(pixel_format);

    let out = py
        .detach(|| {
            let y = unsafe { std::slice::from_raw_parts(y_ptr as *const u8, y_len) };
            let uv = unsafe { std::slice::from_raw_parts(uv_ptr as *const u8, uv_len) };
            transform_nv12_simd(
                y,
                uv,
                y_stride,
                uv_stride,
                src_w,
                src_h,
                crop,
                rotation_deg,
                mirror_h,
                stretch,
                out_w,
                out_h,
                fmt,
            )
        })
        .map_err(|e| PyValueError::new_err(e.to_string()))?;

    Ok(PyArray1::from_vec(py, out))
}

/// Zero-4K-RGB native YUV/NV12 frame handle backed by Rust's zero-page-fault `PlanePool`.
/// Allows `DecodeWorker` and consumer threads (VCam / Preview / OBS) to run truly concurrently:
/// decode releases the handle immediately while consumers run GIL-free Rayon YUV transforms on it.
#[pyclass(name = "RustDecodedFrame")]
struct PyDecodedFrame {
    inner: Arc<DecodedFrame>,
}

#[pymethods]
impl PyDecodedFrame {
    #[getter]
    fn width(&self) -> usize {
        self.inner.width
    }

    #[getter]
    fn height(&self) -> usize {
        self.inner.height
    }

    #[getter]
    fn format(&self) -> &'static str {
        self.inner.format.as_str()
    }

    #[getter]
    fn hw_pre_cropped(&self) -> bool {
        self.inner.hw_pre_cropped
    }

    #[getter]
    fn hw_pre_resized(&self) -> bool {
        self.inner.hw_pre_resized
    }

    /// Direct YUV/NV12 multi-core Rayon crop/resize/rotate -> compact RGB24 `(H, W, 3)` ndarray.
    #[allow(clippy::too_many_arguments)]
    fn transform_rgb24<'py>(
        &self,
        py: Python<'py>,
        crop_x: f32,
        crop_y: f32,
        crop_w: f32,
        crop_h: f32,
        rotation_deg: u16,
        mirror_h: bool,
        stretch: bool,
        out_w: usize,
        out_h: usize,
    ) -> PyResult<Bound<'py, PyArray3<u8>>> {
        let frame = Arc::clone(&self.inner);
        let crop = CropSpec {
            x: crop_x,
            y: crop_y,
            w: crop_w,
            h: crop_h,
        };
        let eff_w = (out_w.max(16)) & !1;
        let eff_h = (out_h.max(16)) & !1;
        let rgb = py
            .detach(|| {
                frame.transform_simd(
                    crop,
                    rotation_deg,
                    mirror_h,
                    stretch,
                    eff_w,
                    eff_h,
                    OutputPixelFormat::Rgb24,
                )
            })
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        let arr = Array3::from_shape_vec((eff_h, eff_w, 3), rgb)
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        Ok(PyArray3::from_owned_array(py, arr))
    }

    /// Direct YUV/NV12 multi-core Rayon crop/resize/rotate -> packed `nv12` / `uyvy` uint8 buffer.
    #[allow(clippy::too_many_arguments)]
    fn transform_to_vcam<'py>(
        &self,
        py: Python<'py>,
        crop_x: f32,
        crop_y: f32,
        crop_w: f32,
        crop_h: f32,
        rotation_deg: u16,
        mirror_h: bool,
        stretch: bool,
        out_w: usize,
        out_h: usize,
        pixel_format: &str,
    ) -> PyResult<Bound<'py, PyArray1<u8>>> {
        let frame = Arc::clone(&self.inner);
        let crop = CropSpec {
            x: crop_x,
            y: crop_y,
            w: crop_w,
            h: crop_h,
        };
        let fmt = OutputPixelFormat::parse(pixel_format);
        let out = py
            .detach(|| {
                frame.transform_simd(crop, rotation_deg, mirror_h, stretch, out_w, out_h, fmt)
            })
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        Ok(PyArray1::from_vec(py, out))
    }

    /// Full-resolution SIMD conversion to RGB24 `(H, W, 3)` ndarray (used only when raw RGB is explicitly needed).
    fn to_rgb24<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyArray3<u8>>> {
        let frame = Arc::clone(&self.inner);
        let (h, w) = (frame.height, frame.width);
        let rgb = py
            .detach(|| frame.to_rgb24_simd())
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        let arr = Array3::from_shape_vec((h, w, 3), rgb)
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        Ok(PyArray3::from_owned_array(py, arr))
    }

    /// Zero-color-matrix packed NV12 bytes.
    fn to_nv12<'py>(&self, py: Python<'py>) -> Bound<'py, PyArray1<u8>> {
        let frame = Arc::clone(&self.inner);
        let nv12 = py.detach(|| frame.to_packed_nv12());
        PyArray1::from_vec(py, nv12)
    }
}

#[pyclass(name = "RustNativeDecoder")]
struct PyNativeDecoder {
    inner: Mutex<NativeVideoDecoder>,
}

#[pymethods]
impl PyNativeDecoder {
    #[new]
    #[pyo3(signature = (codec = "h264", prefer_hw = true, lib_dirs = None))]
    fn new(codec: &str, prefer_hw: bool, lib_dirs: Option<Vec<String>>) -> PyResult<Self> {
        let hints: Vec<PathBuf> = lib_dirs
            .unwrap_or_default()
            .into_iter()
            .map(PathBuf::from)
            .collect();
        let inner = NativeVideoDecoder::new(codec, prefer_hw, &hints)
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        Ok(Self {
            inner: Mutex::new(inner),
        })
    }

    #[getter]
    fn active_backend(&self) -> PyResult<String> {
        let g = self.inner.lock().map_err(|_| PyRuntimeError::new_err("decoder lock poisoned"))?;
        Ok(g.active_backend().to_string())
    }

    #[getter]
    fn codec_name(&self) -> PyResult<String> {
        let g = self.inner.lock().map_err(|_| PyRuntimeError::new_err("decoder lock poisoned"))?;
        Ok(g.codec_name().to_string())
    }

    #[getter]
    fn is_hwaccel(&self) -> PyResult<bool> {
        let g = self.inner.lock().map_err(|_| PyRuntimeError::new_err("decoder lock poisoned"))?;
        Ok(g.is_hwaccel())
    }

    #[getter]
    fn ffmpeg_version(&self) -> PyResult<String> {
        let g = self.inner.lock().map_err(|_| PyRuntimeError::new_err("decoder lock poisoned"))?;
        Ok(g.ffmpeg_version().to_string())
    }

    #[getter]
    fn is_hw_scale_active(&self) -> PyResult<bool> {
        let g = self.inner.lock().map_err(|_| PyRuntimeError::new_err("decoder lock poisoned"))?;
        Ok(g.is_hw_scale_active())
    }

    #[getter]
    fn supports_hw_crop_resize(&self) -> PyResult<bool> {
        let g = self.inner.lock().map_err(|_| PyRuntimeError::new_err("decoder lock poisoned"))?;
        Ok(g.supports_hw_crop_resize())
    }

    fn set_hw_crop_resize(
        &self,
        py: Python<'_>,
        crop_top: usize,
        crop_bottom: usize,
        crop_left: usize,
        crop_right: usize,
        out_w: usize,
        out_h: usize,
    ) -> PyResult<bool> {
        let spec = HwCropResizeSpec {
            crop_top,
            crop_bottom,
            crop_left,
            crop_right,
            out_w,
            out_h,
        };
        py.detach(|| -> Result<bool, String> {
            let mut g = self.inner.lock().map_err(|_| "decoder lock poisoned".to_string())?;
            g.set_hw_crop_resize(Some(spec)).map_err(|e| e.to_string())
        })
        .map_err(PyRuntimeError::new_err)
    }

    fn clear_hw_crop_resize(&self, py: Python<'_>) -> PyResult<bool> {
        py.detach(|| -> Result<bool, String> {
            let mut g = self.inner.lock().map_err(|_| "decoder lock poisoned".to_string())?;
            g.set_hw_crop_resize(None).map_err(|e| e.to_string())
        })
        .map_err(PyRuntimeError::new_err)
    }

    fn configure(&self, sps_pps: &[u8]) -> PyResult<()> {
        let mut g = self.inner.lock().map_err(|_| PyRuntimeError::new_err("decoder lock poisoned"))?;
        g.configure(sps_pps);
        Ok(())
    }

    fn set_codec(&self, codec: &str) -> PyResult<()> {
        let mut g = self.inner.lock().map_err(|_| PyRuntimeError::new_err("decoder lock poisoned"))?;
        g.set_codec(codec)
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))
    }

    fn reset(&self) -> PyResult<()> {
        let mut g = self.inner.lock().map_err(|_| PyRuntimeError::new_err("decoder lock poisoned"))?;
        g.reset()
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))
    }

    /// Decode one access unit natively in Rust (GIL-free) into a zero-4K-RGB `RustDecodedFrame` handle.
    fn decode_frame(&self, py: Python<'_>, nalu_bytes: &[u8]) -> PyResult<Option<PyDecodedFrame>> {
        let decoded = py
            .detach(|| -> Result<Option<DecodedFrame>, String> {
                let mut g = self.inner.lock().map_err(|_| "decoder lock poisoned".to_string())?;
                g.decode(nalu_bytes).map_err(|e| e.to_string())
            })
            .map_err(PyRuntimeError::new_err)?;
        Ok(decoded.map(|df| PyDecodedFrame { inner: Arc::new(df) }))
    }

    /// Decode one access unit natively in Rust (GIL-free) and return RGB24 `(H, W, 3)` ndarray or None.
    fn decode_rgb24<'py>(
        &self,
        py: Python<'py>,
        nalu_bytes: &[u8],
    ) -> PyResult<Option<Bound<'py, PyArray3<u8>>>> {
        let decoded = py
            .detach(|| -> Result<Option<(usize, usize, Vec<u8>)>, String> {
                let mut g = self.inner.lock().map_err(|_| "decoder lock poisoned".to_string())?;
                let Some(df) = g.decode(nalu_bytes).map_err(|e| e.to_string())? else {
                    return Ok(None);
                };
                let rgb = df.to_rgb24_simd().map_err(|e| e.to_string())?;
                Ok(Some((df.height, df.width, rgb)))
            })
            .map_err(PyRuntimeError::new_err)?;

        match decoded {
            Some((h, w, rgb)) => {
                let arr = Array3::from_shape_vec((h, w, 3), rgb)
                    .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
                Ok(Some(PyArray3::from_owned_array(py, arr)))
            }
            None => Ok(None),
        }
    }

    /// Decode one access unit natively in Rust (GIL-free) directly to packed NV12 without RGB roundtrip.
    fn decode_nv12<'py>(
        &self,
        py: Python<'py>,
        nalu_bytes: &[u8],
    ) -> PyResult<Option<(usize, usize, Bound<'py, PyArray1<u8>>)>> {
        let decoded = py
            .detach(|| -> Result<Option<(usize, usize, Vec<u8>)>, String> {
                let mut g = self.inner.lock().map_err(|_| "decoder lock poisoned".to_string())?;
                let Some(df) = g.decode(nalu_bytes).map_err(|e| e.to_string())? else {
                    return Ok(None);
                };
                let nv12 = df.to_packed_nv12();
                Ok(Some((df.width, df.height, nv12)))
            })
            .map_err(PyRuntimeError::new_err)?;

        Ok(decoded.map(|(w, h, nv12)| (w, h, PyArray1::from_vec(py, nv12))))
    }
}

#[pyclass(name = "RustNativeMediaSession")]
struct PyNativeMediaSession {
    inner: NativeMediaSession,
}

#[pymethods]
impl PyNativeMediaSession {
    #[new]
    #[pyo3(signature = (codec = "h264", prefer_hw = true, lib_dirs = None))]
    fn new(codec: &str, prefer_hw: bool, lib_dirs: Option<Vec<String>>) -> PyResult<Self> {
        let hints: Vec<PathBuf> = lib_dirs
            .unwrap_or_default()
            .into_iter()
            .map(PathBuf::from)
            .collect();
        let inner = NativeMediaSession::start(codec, prefer_hw, hints)
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        Ok(Self { inner })
    }

    fn submit_config(&self, sps_pps: &[u8]) {
        self.inner.submit_config(sps_pps.to_vec());
    }

    fn submit_codec(&self, codec: &str) {
        self.inner.submit_codec(codec.to_string());
    }

    fn submit_reset(&self) {
        self.inner.submit_reset();
    }

    fn submit_frame(&self, nalu: &[u8], stream_rotation: u16, is_keyframe: bool) {
        self.inner
            .submit_frame(nalu.to_vec(), stream_rotation, is_keyframe);
    }

    fn stats<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let st = self.inner.stats();
        let d = PyDict::new(py);
        d.set_item("decoded_frames", st.decoded_frames)?;
        d.set_item("dropped_frames", st.dropped_frames)?;
        d.set_item("active_backend", st.active_backend)?;
        d.set_item("codec", st.codec)?;
        d.set_item("ffmpeg_version", st.ffmpeg_version)?;
        Ok(d)
    }

    #[allow(clippy::too_many_arguments)]
    fn render_latest<'py>(
        &self,
        py: Python<'py>,
        crop_x: f32,
        crop_y: f32,
        crop_w: f32,
        crop_h: f32,
        rotation_deg: u16,
        mirror_h: bool,
        stretch: bool,
        out_w: usize,
        out_h: usize,
        pixel_format: &str,
    ) -> PyResult<Option<(u64, Bound<'py, PyArray1<u8>>)>> {
        let params = NativeTransformParams {
            crop_x,
            crop_y,
            crop_w,
            crop_h,
            rotation_deg,
            mirror_h,
            stretch,
            out_w,
            out_h,
        };
        let fmt = OutputPixelFormat::parse(pixel_format);
        let res = py
            .detach(|| self.inner.render_latest(params, fmt))
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        Ok(res.map(|(seq, bytes)| (seq, PyArray1::from_vec(py, bytes))))
    }
}

#[pyclass(name = "RustShmVideoWriter")]
struct PyShmVideoWriter {
    inner: Mutex<ShmVideoWriter>,
}

#[pymethods]
impl PyShmVideoWriter {
    #[new]
    #[pyo3(signature = (name = DEFAULT_SHM_NAME, file_path = None, global_lazy = false))]
    fn new(name: &str, file_path: Option<String>, global_lazy: bool) -> PyResult<Self> {
        let writer = if global_lazy {
            ShmVideoWriter::create_or_attach_global_lazy(name)
        } else if let Some(fp) = file_path.filter(|s| !s.trim().is_empty()) {
            ShmVideoWriter::create_or_open_file(std::path::Path::new(&fp))
                .map_err(|e| PyRuntimeError::new_err(format!("SHM writer open failed: {e}")))?
        } else {
            ShmVideoWriter::create_or_open(name)
                .map_err(|e| PyRuntimeError::new_err(format!("SHM writer open failed: {e}")))?
        };
        Ok(Self {
            inner: Mutex::new(writer),
        })
    }

    #[getter]
    fn name(&self) -> String {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).name().to_string()
    }

    #[getter]
    fn is_attached(&self) -> bool {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).is_attached()
    }

    fn try_attach(&self) -> bool {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).try_attach()
    }

    #[getter]
    fn is_active(&self) -> bool {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).is_active()
    }

    fn set_inactive(&self) {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).set_inactive();
    }

    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (payload, width, height, fps_num = 60, fps_den = 1, pixel_format = "nv12", rotation_deg = 0, mirror_h = false, timestamp_ns = 0))]
    fn write_frame(
        &self,
        py: Python<'_>,
        payload: &Bound<'_, PyAny>,
        width: u32,
        height: u32,
        fps_num: u32,
        fps_den: u32,
        pixel_format: &str,
        rotation_deg: u32,
        mirror_h: bool,
        timestamp_ns: u64,
    ) -> PyResult<u64> {
        let buf = PyBuffer::<u8>::get(payload)?;
        if !buf.is_c_contiguous() {
            return Err(PyValueError::new_err("SHM payload buffer must be C-contiguous uint8"));
        }
        let slice = unsafe { std::slice::from_raw_parts(buf.buf_ptr() as *const u8, buf.len_bytes()) };
        let fmt = ShmPixelFormat::parse(pixel_format);
        let ts = if timestamp_ns == 0 {
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos() as u64)
                .unwrap_or(0)
        } else {
            timestamp_ns
        };
        py.detach(|| {
            let mut guard = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            guard.write_frame(slice, width, height, fps_num, fps_den, fmt, rotation_deg, mirror_h, ts)
        })
        .map_err(|e| PyRuntimeError::new_err(e.to_string()))
    }
}

#[pyclass(name = "RustShmVideoReader")]
struct PyShmVideoReader {
    inner: ShmVideoReader,
    scratch: Mutex<Vec<u8>>,
}

#[pymethods]
impl PyShmVideoReader {
    #[new]
    #[pyo3(signature = (name = DEFAULT_SHM_NAME, file_path = None))]
    fn new(name: &str, file_path: Option<String>) -> PyResult<Self> {
        let reader = if let Some(fp) = file_path.filter(|s| !s.trim().is_empty()) {
            ShmVideoReader::open_file(std::path::Path::new(&fp))
        } else {
            ShmVideoReader::open(name)
        }
        .map_err(|e| PyRuntimeError::new_err(format!("SHM reader open failed: {e}")))?;
        Ok(Self {
            inner: reader,
            scratch: Mutex::new(Vec::new()),
        })
    }

    #[getter]
    fn is_active(&self) -> bool {
        self.inner.is_active()
    }

    #[getter]
    fn latest_seq(&self) -> u64 {
        self.inner.latest_seq()
    }

    /// Wait up to `timeout_ms` for a frame newer than `last_seq`.
    /// Returns `(status_str, Optional[meta_dict], Optional[np.ndarray])` where status is "frame"|"unchanged"|"inactive".
    #[pyo3(signature = (last_seq = 0, timeout_ms = 50))]
    fn wait_next_frame<'py>(
        &self,
        py: Python<'py>,
        last_seq: u64,
        timeout_ms: u64,
    ) -> PyResult<(String, Option<Bound<'py, PyDict>>, Option<Bound<'py, PyArray1<u8>>>)> {
        let (outcome, data_copy) = py.detach(|| {
            let mut buf = self.scratch.lock().unwrap_or_else(|e| e.into_inner());
            let out = self.inner.wait_next_frame(
                last_seq,
                std::time::Duration::from_millis(timeout_ms),
                &mut buf,
            );
            let bytes = match out {
                ShmReadOutcome::Frame(_) => Some(buf.clone()),
                _ => None,
            };
            (out, bytes)
        });
        match outcome {
            ShmReadOutcome::Frame(meta) => {
                let d = PyDict::new(py);
                d.set_item("seq", meta.seq)?;
                d.set_item("width", meta.width)?;
                d.set_item("height", meta.height)?;
                d.set_item("fps_num", meta.fps_num)?;
                d.set_item("fps_den", meta.fps_den)?;
                d.set_item("format", meta.format.as_str())?;
                d.set_item("rotation_deg", meta.rotation_deg)?;
                d.set_item("mirror_h", meta.mirror_h)?;
                d.set_item("timestamp_ns", meta.timestamp_ns)?;
                let arr = PyArray1::from_vec(py, data_copy.unwrap_or_default());
                Ok(("frame".to_string(), Some(d), Some(arr)))
            }
            ShmReadOutcome::Unchanged => Ok(("unchanged".to_string(), None, None)),
            ShmReadOutcome::Inactive => Ok(("inactive".to_string(), None, None)),
        }
    }
}

#[pyclass(name = "RustPipeWireVirtualCam")]
struct PyPipeWireVirtualCam {
    inner: Mutex<PipeWireVirtualCam>,
}

#[pymethods]
impl PyPipeWireVirtualCam {
    #[new]
    #[pyo3(signature = (width = 1280, height = 720, fps = 30, pixel_format = "nv12", device_name = "FrameVCam"))]
    fn new(
        py: Python<'_>,
        width: u32,
        height: u32,
        fps: u32,
        pixel_format: &str,
        device_name: &str,
    ) -> PyResult<Self> {
        let fmt = PipeWireVideoFormat::parse(pixel_format);
        let name_owned = device_name.to_string();
        let cam = py
            .detach(move || PipeWireVirtualCam::open(&name_owned, width, height, fps, fmt))
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        Ok(Self {
            inner: Mutex::new(cam),
        })
    }

    #[getter]
    fn device_name(&self) -> String {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).device_name().to_string()
    }

    #[getter]
    fn pixel_format(&self) -> &'static str {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).format().as_str()
    }

    #[getter]
    fn node_id(&self, py: Python<'_>) -> Option<u32> {
        py.detach(|| self.inner.lock().unwrap_or_else(|e| e.into_inner()).node_id())
    }

    #[getter]
    fn state(&self) -> &'static str {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).state_name()
    }

    #[getter]
    fn is_streaming(&self) -> bool {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).is_streaming()
    }

    #[getter]
    fn frames_pushed(&self) -> u64 {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).frames_pushed()
    }

    fn send_frame(&self, py: Python<'_>, payload: &Bound<'_, PyAny>) -> PyResult<()> {
        let buf = PyBuffer::<u8>::get(payload)?;
        if !buf.is_c_contiguous() {
            return Err(PyValueError::new_err("PipeWire frame payload must be C-contiguous uint8"));
        }
        let slice = unsafe { std::slice::from_raw_parts(buf.buf_ptr() as *const u8, buf.len_bytes()) };
        py.detach(|| {
            let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            g.send_frame(slice)
        })
        .map_err(|e| PyRuntimeError::new_err(e.to_string()))
    }

    fn set_inactive(&self, py: Python<'_>) {
        py.detach(|| {
            self.inner.lock().unwrap_or_else(|e| e.into_inner()).set_inactive();
        });
    }

    fn close(&self, py: Python<'_>) {
        py.detach(|| {
            self.inner.lock().unwrap_or_else(|e| e.into_inner()).close();
        });
    }
}

/// Remove a POSIX named shared memory segment (`/dev/shm/<name>`); no-op on Windows.
#[pyfunction]
fn rust_unlink_shm(name: &str) -> PyResult<()> {
    vcam_proto::shm::unlink_shm(name).map_err(|e| PyRuntimeError::new_err(e.to_string()))
}

/// Probe whether Linux PipeWire user-space virtual camera (`libpipewire-0.3` + `pipewire-0`) is active.
#[pyfunction]
fn pipewire_vcam_supported() -> bool {
    is_pipewire_runtime_available()
}

/// Dynamically probe whether Windows 11 `mfsensorgroup.dll!MFCreateVirtualCamera` is available.
/// Never statically links `mfsensorgroup.lib`, keeping Windows 10 imports 100% safe.
#[pyfunction]
fn win11_mf_vcam_supported() -> bool {
    #[cfg(windows)]
    {
        use std::ffi::{c_char, c_void};
        #[link(name = "kernel32")]
        extern "system" {
            fn LoadLibraryW(lp_lib_file_name: *const u16) -> *mut c_void;
            fn GetProcAddress(hmodule: *mut c_void, lp_proc_name: *const c_char) -> *mut c_void;
            fn FreeLibrary(hlib_module: *mut c_void) -> i32;
        }
        let dll: Vec<u16> = "mfsensorgroup.dll\0".encode_utf16().collect();
        let hmod = unsafe { LoadLibraryW(dll.as_ptr()) };
        if hmod.is_null() {
            return false;
        }
        let sym = b"MFCreateVirtualCamera\0";
        let proc = unsafe { GetProcAddress(hmod, sym.as_ptr() as *const c_char) };
        unsafe {
            FreeLibrary(hmod);
        }
        !proc.is_null()
    }
    #[cfg(not(windows))]
    {
        false
    }
}

#[pyfunction]
fn rust_core_info<'py>(py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("version", env!("CARGO_PKG_VERSION"))?;
    d.set_item("simd_resize", "fast_image_resize")?;
    d.set_item("simd_yuv", "yuvutils-rs")?;
    d.set_item("simd_fec", "reed-solomon-simd")?;
    d.set_item("native_media_kernel", "vcam-media-native(libloading)")?;
    d.set_item("pixel_threads", pixel_thread_count())?;
    d.set_item("yuv_direct_pipeline", true)?;
    d.set_item("nvdec_hw_scale_supported", true)?;
    d.set_item("shm_video_queue", true)?;
    d.set_item("win11_mf_vcam_supported", win11_mf_vcam_supported())?;
    d.set_item("pipewire_vcam_supported", pipewire_vcam_supported())?;
    d.set_item("gil_free", true)?;
    Ok(d)
}

#[pymodule]
fn vcam_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyFrameParser>()?;
    m.add_class::<PyUdpAssembler>()?;
    m.add_class::<PyTsMuxer>()?;
    m.add_class::<PyAdbClient>()?;
    m.add_class::<PyDecodedFrame>()?;
    m.add_class::<PyNativeDecoder>()?;
    m.add_class::<PyNativeMediaSession>()?;
    m.add_class::<PyShmVideoWriter>()?;
    m.add_class::<PyShmVideoReader>()?;
    m.add_class::<PyPipeWireVirtualCam>()?;
    m.add_function(wrap_pyfunction!(rust_pack_frame, m)?)?;
    m.add_function(wrap_pyfunction!(rust_pack_heartbeat_echo, m)?)?;
    m.add_function(wrap_pyfunction!(rust_parse_heartbeat_echo, m)?)?;
    m.add_function(wrap_pyfunction!(rust_fragment_udp_frame, m)?)?;
    m.add_function(wrap_pyfunction!(rust_rs_fec_encode, m)?)?;
    m.add_function(wrap_pyfunction!(rust_rs_fec_decode, m)?)?;
    m.add_function(wrap_pyfunction!(rust_transform_rgb24, m)?)?;
    m.add_function(wrap_pyfunction!(rust_transform_rgb24_to_vcam, m)?)?;
    m.add_function(wrap_pyfunction!(rust_convert_rgb24_to_vcam, m)?)?;
    m.add_function(wrap_pyfunction!(rust_yuv420p_planes_to_rgb24, m)?)?;
    m.add_function(wrap_pyfunction!(rust_nv12_planes_to_rgb24, m)?)?;
    m.add_function(wrap_pyfunction!(rust_transform_nv12_to_rgb24, m)?)?;
    m.add_function(wrap_pyfunction!(rust_transform_nv12_to_vcam, m)?)?;
    m.add_function(wrap_pyfunction!(win11_mf_vcam_supported, m)?)?;
    m.add_function(wrap_pyfunction!(pipewire_vcam_supported, m)?)?;
    m.add_function(wrap_pyfunction!(rust_unlink_shm, m)?)?;
    m.add_function(wrap_pyfunction!(rust_core_info, m)?)?;
    Ok(())
}
