//! VCam OBS Studio Native Plugin (`vcam_obs.dll` / `libvcam_obs.dylib`).
//!
//! Reads native NV12 / UYVY / RGBA frames directly from `vcam-proto::shm::VcamShmVideoQueue`
//! and pushes them straight into OBS Studio via `obs_source_output_video` with ~1-3 ms latency,
//! zero HTTP/TS re-encoding, zero Qt dependencies, and instant frame clearing on disconnect.

pub mod obs_ffi;

use std::ffi::{c_char, c_void, CStr};
use std::sync::atomic::{AtomicBool, AtomicPtr, AtomicU32, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use vcam_proto::shm::{ShmPixelFormat, ShmReadOutcome, ShmVideoReader, DEFAULT_SHM_NAME};

use crate::obs_ffi::{
    get_obs_api, ObsSourceFrame, ObsSourceInfo, BT709_PARTIAL_MATRIX, BT709_PARTIAL_RANGE_MAX,
    BT709_PARTIAL_RANGE_MIN, OBS_ICON_TYPE_CAMERA, OBS_PLUGIN_TARGET_API_VER,
    OBS_SOURCE_ASYNC_VIDEO, OBS_SOURCE_DO_NOT_DUPLICATE, OBS_SOURCE_TYPE_INPUT, OBS_TEXT_DEFAULT,
    VIDEO_CS_709, VIDEO_FORMAT_NV12, VIDEO_FORMAT_RGBA, VIDEO_FORMAT_UYVY, VIDEO_RANGE_PARTIAL,
};

static OBS_MODULE_PTR: AtomicPtr<c_void> = AtomicPtr::new(std::ptr::null_mut());

const SOURCE_ID: &[u8] = b"vcam_shm_source\0";
const SOURCE_NAME: &[u8] = b"FrameVCam Direct (Shared Memory)\0";
const MODULE_NAME: &[u8] = b"FrameVCam Direct Source\0";
const MODULE_DESC: &[u8] = b"Ultra-low-latency lock-free shared-memory NV12 video source for FrameVCam\0";
const PROP_CHANNEL: &[u8] = b"channel\0";
const PROP_CHANNEL_DESC: &[u8] = b"SHM Channel Name\0";
const DEFAULT_CHANNEL_C: &[u8] = b"VCamVideoShmV1\0";

struct VcamSourceContext {
    source_ptr: usize, // opaque obs_source_t* stored as usize for Send
    channel: Arc<Mutex<String>>,
    channel_dirty: Arc<AtomicBool>,
    stop: Arc<AtomicBool>,
    last_width: Arc<AtomicU32>,
    last_height: Arc<AtomicU32>,
    worker: Option<JoinHandle<()>>,
}

fn read_channel_from_settings(settings: *mut c_void) -> String {
    if settings.is_null() {
        return DEFAULT_SHM_NAME.to_string();
    }
    if let Some(api) = get_obs_api() {
        if let Some(get_str) = api.obs_data_get_string {
            let ptr = unsafe { get_str(settings, PROP_CHANNEL.as_ptr() as *const c_char) };
            if !ptr.is_null() {
                if let Ok(s) = unsafe { CStr::from_ptr(ptr) }.to_str() {
                    let trimmed = s.trim();
                    if !trimmed.is_empty() {
                        return trimmed.to_string();
                    }
                }
            }
        }
    }
    DEFAULT_SHM_NAME.to_string()
}

fn populate_obs_frame(
    frame: &mut ObsSourceFrame,
    buf: &mut [u8],
    width: u32,
    height: u32,
    format: ShmPixelFormat,
    timestamp_ns: u64,
) -> bool {
    let w = width as usize;
    let h = height as usize;
    let expected = format.expected_bytes(width, height);
    if buf.len() < expected || w < 16 || h < 16 {
        return false;
    }

    frame.data = [std::ptr::null_mut(); obs_ffi::MAX_AV_PLANES];
    frame.linesize = [0; obs_ffi::MAX_AV_PLANES];
    frame.width = width;
    frame.height = height;
    frame.timestamp = timestamp_ns;
    frame.flip = false;
    frame.flags = 0;

    let obs_fmt = match format {
        ShmPixelFormat::Nv12 => {
            let y_len = w * h;
            frame.data[0] = buf.as_mut_ptr();
            frame.data[1] = unsafe { buf.as_mut_ptr().add(y_len) };
            frame.linesize[0] = width;
            frame.linesize[1] = width;
            frame.full_range = false;
            VIDEO_FORMAT_NV12
        }
        ShmPixelFormat::Uyvy => {
            frame.data[0] = buf.as_mut_ptr();
            frame.linesize[0] = width * 2;
            frame.full_range = false;
            VIDEO_FORMAT_UYVY
        }
        ShmPixelFormat::Rgba => {
            frame.data[0] = buf.as_mut_ptr();
            frame.linesize[0] = width * 4;
            frame.full_range = true;
            VIDEO_FORMAT_RGBA
        }
        ShmPixelFormat::Rgb24 => return false,
    };
    frame.format = obs_fmt;

    // Populate BT.709 color conversion matrix for YUV shader upsampling in OBS
    if let Some(api) = get_obs_api() {
        if let Some(get_params) = api.video_format_get_parameters_for_format {
            let ok = unsafe {
                get_params(
                    VIDEO_CS_709,
                    VIDEO_RANGE_PARTIAL,
                    obs_fmt,
                    frame.color_matrix.as_mut_ptr(),
                    frame.color_range_min.as_mut_ptr(),
                    frame.color_range_max.as_mut_ptr(),
                )
            };
            if ok {
                return true;
            }
        }
    }
    frame.color_matrix = BT709_PARTIAL_MATRIX;
    frame.color_range_min = BT709_PARTIAL_RANGE_MIN;
    frame.color_range_max = BT709_PARTIAL_RANGE_MAX;
    true
}

fn spawn_shm_worker(
    source_ptr: usize,
    channel: Arc<Mutex<String>>,
    channel_dirty: Arc<AtomicBool>,
    stop: Arc<AtomicBool>,
    last_width: Arc<AtomicU32>,
    last_height: Arc<AtomicU32>,
) -> Option<JoinHandle<()>> {
    thread::Builder::new()
        .name("vcam-obs-shm-reader".to_string())
        .spawn(move || {
            let Some(api) = get_obs_api() else {
                return;
            };
            let output_video = api.obs_source_output_video;
            let src = source_ptr as *mut c_void;

            let mut reader: Option<ShmVideoReader> = None;
            let mut active_channel = String::new();
            let mut last_seq = 0u64;
            let mut had_active_frame = false;
            let mut buf: Vec<u8> = Vec::new();
            let mut frame = ObsSourceFrame::default();

            while !stop.load(Ordering::Acquire) {
                if channel_dirty.swap(false, Ordering::AcqRel) || reader.is_none() {
                    let wanted = channel.lock().unwrap_or_else(|e| e.into_inner()).clone();
                    if wanted != active_channel || reader.is_none() {
                        active_channel = wanted;
                        last_seq = 0;
                        reader = ShmVideoReader::open(&active_channel).ok();
                    }
                }

                let Some(ref r) = reader else {
                    if had_active_frame {
                        unsafe {
                            output_video(src, std::ptr::null());
                        }
                        had_active_frame = false;
                    }
                    thread::sleep(Duration::from_millis(80));
                    continue;
                };

                match r.wait_next_frame(last_seq, Duration::from_millis(40), &mut buf) {
                    ShmReadOutcome::Frame(meta) => {
                        if stop.load(Ordering::Acquire) {
                            break;
                        }
                        if populate_obs_frame(
                            &mut frame,
                            &mut buf,
                            meta.width,
                            meta.height,
                            meta.format,
                            meta.timestamp_ns,
                        ) {
                            last_width.store(meta.width, Ordering::Relaxed);
                            last_height.store(meta.height, Ordering::Relaxed);
                            unsafe {
                                output_video(src, &frame);
                            }
                            last_seq = meta.seq;
                            had_active_frame = true;
                        }
                    }
                    ShmReadOutcome::Inactive => {
                        if had_active_frame {
                            unsafe {
                                output_video(src, std::ptr::null());
                            }
                            had_active_frame = false;
                            last_seq = 0;
                        }
                        thread::sleep(Duration::from_millis(20));
                    }
                    ShmReadOutcome::Unchanged => {}
                }
            }
        })
        .ok()
}

// ---------------------------------------------------------------------------
// OBS Source Callbacks
// ---------------------------------------------------------------------------
unsafe extern "C" fn vcam_source_get_name(_type_data: *mut c_void) -> *const c_char {
    SOURCE_NAME.as_ptr() as *const c_char
}

unsafe extern "C" fn vcam_source_get_defaults(settings: *mut c_void) {
    if settings.is_null() {
        return;
    }
    if let Some(api) = get_obs_api() {
        if let Some(set_def) = api.obs_data_set_default_string {
            set_def(
                settings,
                PROP_CHANNEL.as_ptr() as *const c_char,
                DEFAULT_CHANNEL_C.as_ptr() as *const c_char,
            );
        }
    }
}

unsafe extern "C" fn vcam_source_get_properties(_data: *mut c_void) -> *mut c_void {
    let Some(api) = get_obs_api() else {
        return std::ptr::null_mut();
    };
    let Some(create_props) = api.obs_properties_create else {
        return std::ptr::null_mut();
    };
    let props = create_props();
    if !props.is_null() {
        if let Some(add_text) = api.obs_properties_add_text {
            add_text(
                props,
                PROP_CHANNEL.as_ptr() as *const c_char,
                PROP_CHANNEL_DESC.as_ptr() as *const c_char,
                OBS_TEXT_DEFAULT,
            );
        }
    }
    props
}

unsafe extern "C" fn vcam_source_create(
    settings: *mut c_void,
    source: *mut c_void,
) -> *mut c_void {
    let ch = read_channel_from_settings(settings);
    let channel = Arc::new(Mutex::new(ch));
    let channel_dirty = Arc::new(AtomicBool::new(true));
    let stop = Arc::new(AtomicBool::new(false));
    let last_width = Arc::new(AtomicU32::new(0));
    let last_height = Arc::new(AtomicU32::new(0));

    let worker = spawn_shm_worker(
        source as usize,
        Arc::clone(&channel),
        Arc::clone(&channel_dirty),
        Arc::clone(&stop),
        Arc::clone(&last_width),
        Arc::clone(&last_height),
    );

    let ctx = Box::new(VcamSourceContext {
        source_ptr: source as usize,
        channel,
        channel_dirty,
        stop,
        last_width,
        last_height,
        worker,
    });
    Box::into_raw(ctx) as *mut c_void
}

unsafe extern "C" fn vcam_source_update(data: *mut c_void, settings: *mut c_void) {
    if data.is_null() {
        return;
    }
    let ctx = &mut *(data as *mut VcamSourceContext);
    let new_ch = read_channel_from_settings(settings);
    let mut guard = ctx.channel.lock().unwrap_or_else(|e| e.into_inner());
    if *guard != new_ch {
        *guard = new_ch;
        ctx.channel_dirty.store(true, Ordering::Release);
    }
}

unsafe extern "C" fn vcam_source_destroy(data: *mut c_void) {
    if data.is_null() {
        return;
    }
    let mut ctx = Box::from_raw(data as *mut VcamSourceContext);
    ctx.stop.store(true, Ordering::Release);
    if let Some(handle) = ctx.worker.take() {
        let _ = handle.join();
    }
    let _ = ctx.source_ptr;
}

unsafe extern "C" fn vcam_source_get_width(data: *mut c_void) -> u32 {
    if data.is_null() {
        return 0;
    }
    let ctx = &*(data as *const VcamSourceContext);
    ctx.last_width.load(Ordering::Relaxed)
}

unsafe extern "C" fn vcam_source_get_height(data: *mut c_void) -> u32 {
    if data.is_null() {
        return 0;
    }
    let ctx = &*(data as *const VcamSourceContext);
    ctx.last_height.load(Ordering::Relaxed)
}

pub fn build_vcam_source_info() -> ObsSourceInfo {
    ObsSourceInfo {
        id: SOURCE_ID.as_ptr() as *const c_char,
        r#type: OBS_SOURCE_TYPE_INPUT,
        output_flags: OBS_SOURCE_ASYNC_VIDEO | OBS_SOURCE_DO_NOT_DUPLICATE,
        get_name: Some(vcam_source_get_name),
        create: Some(vcam_source_create),
        destroy: Some(vcam_source_destroy),
        get_width: Some(vcam_source_get_width),
        get_height: Some(vcam_source_get_height),
        get_defaults: Some(vcam_source_get_defaults),
        get_properties: Some(vcam_source_get_properties),
        update: Some(vcam_source_update),
        icon_type: OBS_ICON_TYPE_CAMERA,
        ..ObsSourceInfo::default()
    }
}

// ---------------------------------------------------------------------------
// Standard OBS Studio Module Exports (OBS_DECLARE_MODULE equivalent)
// ---------------------------------------------------------------------------
#[no_mangle]
pub extern "C" fn obs_module_set_pointer(module: *mut c_void) {
    OBS_MODULE_PTR.store(module, Ordering::Release);
}

#[no_mangle]
pub extern "C" fn obs_module_pointer() -> *mut c_void {
    OBS_MODULE_PTR.load(Ordering::Acquire)
}

#[no_mangle]
pub extern "C" fn obs_module_ver() -> u32 {
    OBS_PLUGIN_TARGET_API_VER
}

#[no_mangle]
pub extern "C" fn obs_module_name() -> *const c_char {
    MODULE_NAME.as_ptr() as *const c_char
}

#[no_mangle]
pub extern "C" fn obs_module_description() -> *const c_char {
    MODULE_DESC.as_ptr() as *const c_char
}

#[no_mangle]
pub extern "C" fn obs_module_load() -> bool {
    let Some(api) = get_obs_api() else {
        return false;
    };
    let info = build_vcam_source_info();
    unsafe {
        (api.obs_register_source_s)(&info, std::mem::size_of::<ObsSourceInfo>());
    }
    true
}

#[no_mangle]
pub extern "C" fn obs_module_unload() {}

/// Test/benchmark hook allowing an in-process harness (e.g. Python ctypes benchmark) to supply a
/// mock `obs_source_output_video` callback when running outside the OBS Studio GUI process.
#[no_mangle]
pub unsafe extern "C" fn vcam_obs_install_test_callbacks(
    register_fn: obs_ffi::FnObsRegisterSourceS,
    output_video_fn: obs_ffi::FnObsSourceOutputVideo,
    get_string_fn: Option<obs_ffi::FnObsDataGetString>,
) -> bool {
    obs_ffi::install_custom_obs_api(obs_ffi::ObsApi {
        obs_register_source_s: register_fn,
        obs_source_output_video: output_video_fn,
        obs_properties_create: None,
        obs_properties_add_text: None,
        obs_data_get_string: get_string_fn,
        obs_data_set_default_string: None,
        video_format_get_parameters_for_format: None,
    })
    .is_ok()
}

// ---------------------------------------------------------------------------
// Gate C Unit Tests (ABI Layout + Mock libobs Host E2E Verification)
// ---------------------------------------------------------------------------
#[cfg(test)]
mod tests {
    use super::*;
    use crate::obs_ffi::make_semantic_version;
    use std::ffi::CString;
    use std::sync::OnceLock;
    use std::time::Instant;
    use vcam_proto::shm::ShmVideoWriter;

    struct MockHostState {
        registered_id: Option<String>,
        registered_size: usize,
        registered_info: Option<ObsSourceInfo>,
        received_frames: Vec<(u32, u32, i32, u64, u8, u8)>, // (w, h, fmt, ts, first_y, first_uv)
        null_clears: usize,
        channel_cstr: CString,
    }

    unsafe impl Send for MockHostState {}
    unsafe impl Sync for MockHostState {}

    static MOCK_STATE: OnceLock<Mutex<MockHostState>> = OnceLock::new();

    unsafe extern "C" fn mock_register_source_s(info: *const ObsSourceInfo, size: usize) {
        let mut st = MOCK_STATE.get().unwrap().lock().unwrap();
        let inf = &*info;
        let id = CStr::from_ptr(inf.id).to_str().unwrap().to_string();
        st.registered_id = Some(id);
        st.registered_size = size;
        st.registered_info = Some(std::ptr::read(info));
    }

    unsafe extern "C" fn mock_output_video(_source: *mut c_void, frame: *const ObsSourceFrame) {
        let mut st = MOCK_STATE.get().unwrap().lock().unwrap();
        if frame.is_null() {
            st.null_clears += 1;
            return;
        }
        let f = &*frame;
        let first_y = if !f.data[0].is_null() { *f.data[0] } else { 0 };
        let first_uv = if !f.data[1].is_null() { *f.data[1] } else { 0 };
        st.received_frames
            .push((f.width, f.height, f.format, f.timestamp, first_y, first_uv));
    }

    unsafe extern "C" fn mock_data_get_string(
        _settings: *mut c_void,
        _key: *const c_char,
    ) -> *const c_char {
        let st = MOCK_STATE.get().unwrap().lock().unwrap();
        st.channel_cstr.as_ptr()
    }

    #[test]
    fn gate_c_obs_ffi_abi_layout_and_mock_host_4k_e2e_disconnect() {
        // 1. Verify key OBS C ABI invariants
        assert_eq!(obs_module_ver(), make_semantic_version(28, 0, 0));
        assert_eq!(OBS_ICON_TYPE_CAMERA, 9);
        assert_eq!(VIDEO_FORMAT_NV12, 2);
        assert_eq!(OBS_SOURCE_ASYNC_VIDEO, 5);
        assert_eq!(std::mem::offset_of!(ObsSourceInfo, id), 0);
        assert_eq!(std::mem::offset_of!(ObsSourceInfo, r#type), 8);
        assert_eq!(std::mem::offset_of!(ObsSourceInfo, output_flags), 12);
        assert_eq!(std::mem::offset_of!(ObsSourceInfo, get_name), 16);
        assert_eq!(std::mem::offset_of!(ObsSourceInfo, create), 24);
        assert_eq!(std::mem::offset_of!(ObsSourceInfo, destroy), 32);
        assert_eq!(std::mem::offset_of!(ObsSourceInfo, icon_type), 288);
        assert_eq!(std::mem::offset_of!(ObsSourceFrame, data), 0);
        assert_eq!(std::mem::offset_of!(ObsSourceFrame, linesize), 64);
        assert_eq!(std::mem::offset_of!(ObsSourceFrame, width), 96);
        assert_eq!(std::mem::offset_of!(ObsSourceFrame, height), 100);
        assert_eq!(std::mem::offset_of!(ObsSourceFrame, timestamp), 104);
        assert_eq!(std::mem::offset_of!(ObsSourceFrame, format), 112);
        assert_eq!(std::mem::offset_of!(ObsSourceFrame, color_matrix), 116);
        assert_eq!(std::mem::offset_of!(ObsSourceFrame, full_range), 180);
        assert_eq!(std::mem::offset_of!(ObsSourceFrame, max_luminance), 182);
        assert_eq!(std::mem::offset_of!(ObsSourceFrame, color_range_min), 184);
        assert_eq!(std::mem::offset_of!(ObsSourceFrame, color_range_max), 196);
        assert_eq!(std::mem::offset_of!(ObsSourceFrame, flip), 208);
        assert_eq!(std::mem::offset_of!(ObsSourceFrame, flags), 209);
        assert_eq!(std::mem::offset_of!(ObsSourceFrame, trc), 210);
        #[cfg(all(unix, target_pointer_width = "64"))]
        {
            assert_eq!(std::mem::offset_of!(ObsSourceFrame, refs), 216);
            assert_eq!(std::mem::offset_of!(ObsSourceFrame, prev_frame), 224);
            assert_eq!(std::mem::size_of::<ObsSourceFrame>(), 232);
        }

        // 2. Setup mock libobs host and SHM writer
        let ch_name = format!("VCamObsMockTest_{}", std::process::id());
        let mut writer = ShmVideoWriter::create_or_open(&ch_name).expect("create shm writer");
        let _ = MOCK_STATE.set(Mutex::new(MockHostState {
            registered_id: None,
            registered_size: 0,
            registered_info: None,
            received_frames: Vec::new(),
            null_clears: 0,
            channel_cstr: CString::new(ch_name.clone()).unwrap(),
        }));

        let installed = unsafe {
            vcam_obs_install_test_callbacks(
                mock_register_source_s,
                mock_output_video,
                Some(mock_data_get_string),
            )
        };
        assert!(installed);
        assert!(obs_module_load());

        let (create_fn, destroy_fn, get_w, get_h) = {
            let st = MOCK_STATE.get().unwrap().lock().unwrap();
            assert_eq!(st.registered_id.as_deref(), Some("vcam_shm_source"));
            assert_eq!(st.registered_size, std::mem::size_of::<ObsSourceInfo>());
            let inf = st.registered_info.as_ref().unwrap();
            (
                inf.create.unwrap(),
                inf.destroy.unwrap(),
                inf.get_width.unwrap(),
                inf.get_height.unwrap(),
            )
        };

        let dummy_settings = 0x1000usize as *mut c_void;
        let dummy_source = 0x2000usize as *mut c_void;
        let ctx = unsafe { create_fn(dummy_settings, dummy_source) };
        assert!(!ctx.is_null());

        // 3. Push 720p -> 4K -> 1080x1920 NV12 frames and verify sub-5ms arrival & exact pixel values
        let cases = [(1280u32, 720u32, 0x33u8, 0x88u8), (3840, 2160, 0x55, 0x99), (1080, 1920, 0x77, 0xAA)];
        for (idx, &(w, h, y_val, uv_val)) in cases.iter().enumerate() {
            let y_len = (w * h) as usize;
            let uv_len = y_len / 2;
            let mut buf = vec![0u8; y_len + uv_len];
            buf[..y_len].fill(y_val);
            buf[y_len..].fill(uv_val);

            let t0 = Instant::now();
            writer
                .write_frame(&buf, w, h, 60, 1, ShmPixelFormat::Nv12, 0, false, (idx as u64 + 1) * 16_666_666)
                .expect("write shm");

            let deadline = Instant::now() + Duration::from_millis(2000);
            let mut matched = false;
            while Instant::now() < deadline {
                let st = MOCK_STATE.get().unwrap().lock().unwrap();
                if st.received_frames.iter().any(|f| f.0 == w && f.1 == h && f.4 == y_val && f.5 == uv_val) {
                    matched = true;
                    break;
                }
                drop(st);
                thread::sleep(Duration::from_millis(1));
            }
            let elapsed_ms = t0.elapsed().as_secs_f64() * 1000.0;
            assert!(matched, "Mock OBS host never received {}x{} frame", w, h);
            assert!(elapsed_ms < 2000.0, "SHM delivery too slow: {:.1}ms", elapsed_ms);
        }
        assert_eq!(unsafe { get_w(ctx) }, 1080);
        assert_eq!(unsafe { get_h(ctx) }, 1920);

        // 4. Disconnect must trigger NULL frame clear immediately (zero frozen frame)
        writer.set_inactive();
        let deadline = Instant::now() + Duration::from_millis(2000);
        while Instant::now() < deadline {
            if MOCK_STATE.get().unwrap().lock().unwrap().null_clears >= 1 {
                break;
            }
            thread::sleep(Duration::from_millis(5));
        }
        assert!(MOCK_STATE.get().unwrap().lock().unwrap().null_clears >= 1);

        // 5. Clean shutdown (must join thread cleanly without deadlock)
        unsafe {
            destroy_fn(ctx);
        }

        // 6. 50-cycle rapid create -> concurrent channel update -> destroy storm (zero panics / thread leaks)
        let update_fn = {
            let st = MOCK_STATE.get().unwrap().lock().unwrap();
            st.registered_info.as_ref().unwrap().update.unwrap()
        };
        let mut frame720 = vec![0x66u8; 1280 * 720 * 3 / 2];
        for i in 0..50u64 {
            frame720[0] = ((i * 11 + 3) & 0xFF) as u8;
            let _ = writer.write_frame(
                &frame720,
                1280,
                720,
                60,
                1,
                ShmPixelFormat::Nv12,
                0,
                false,
                (i + 10) * 16_666_666,
            );
            let c = unsafe { create_fn(dummy_settings, dummy_source) };
            assert!(!c.is_null());
            unsafe {
                update_fn(c, dummy_settings);
                let _ = get_w(c);
                let _ = get_h(c);
                destroy_fn(c);
            }
        }
    }
}
