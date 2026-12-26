//! Runtime `libpipewire-0.3.so.0` dynamic FFI and PipeWire `Video/Source` virtual camera node.
//!
//! Zero compile-time dependency on `libpipewire-0.3-dev` or `bindgen`/`libclang`.

#![cfg(target_os = "linux")]

use std::ffi::{c_char, c_int, c_void, CStr, CString};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicU32, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, Once, OnceLock};

use libloading::Library;

use crate::spa_pod::{
    build_param_buffers_pod, build_video_enum_format_pod, fill_standby_frame,
    PipeWireVideoFormat, SPA_DATA_MEM_FD, SPA_DATA_MEM_PTR, SPA_PARAM_FORMAT,
};
use crate::PipeWireError;

const PW_VERSION_STREAM_EVENTS: u32 = 2;
const PW_DIRECTION_OUTPUT: c_int = 1;
const PW_ID_ANY: u32 = u32::MAX;
const PW_STREAM_FLAG_MAP_BUFFERS: u32 = 4;
const PW_STREAM_FLAG_DRIVER: u32 = 8;

const PW_STREAM_STATE_ERROR: c_int = -1;
const PW_STREAM_STATE_UNCONNECTED: c_int = 0;
const PW_STREAM_STATE_CONNECTING: c_int = 1;
const PW_STREAM_STATE_PAUSED: c_int = 2;
const PW_STREAM_STATE_STREAMING: c_int = 3;

#[repr(C)]
struct SpaChunk {
    offset: u32,
    size: u32,
    stride: i32,
    flags: i32,
}

#[repr(C)]
struct SpaData {
    r#type: u32,
    flags: u32,
    fd: i64,
    mapoffset: u32,
    maxsize: u32,
    data: *mut c_void,
    chunk: *mut SpaChunk,
}

#[repr(C)]
struct SpaBuffer {
    n_metas: u32,
    n_datas: u32,
    metas: *mut c_void,
    datas: *mut SpaData,
}

#[repr(C)]
struct PwBuffer {
    buffer: *mut SpaBuffer,
    user_data: *mut c_void,
    size: u64,
    requested: u64,
    time: u64,
}

#[repr(C)]
struct PwStreamEvents {
    version: u32,
    _pad: u32,
    destroy: Option<unsafe extern "C" fn(*mut c_void)>,
    state_changed: Option<unsafe extern "C" fn(*mut c_void, c_int, c_int, *const c_char)>,
    control_info: Option<unsafe extern "C" fn(*mut c_void, u32, *const c_void)>,
    io_changed: Option<unsafe extern "C" fn(*mut c_void, u32, *mut c_void, u32)>,
    param_changed: Option<unsafe extern "C" fn(*mut c_void, u32, *const c_void)>,
    add_buffer: Option<unsafe extern "C" fn(*mut c_void, *mut PwBuffer)>,
    remove_buffer: Option<unsafe extern "C" fn(*mut c_void, *mut PwBuffer)>,
    process: Option<unsafe extern "C" fn(*mut c_void)>,
    drained: Option<unsafe extern "C" fn(*mut c_void)>,
    command: Option<unsafe extern "C" fn(*mut c_void, *const c_void)>,
    trigger_done: Option<unsafe extern "C" fn(*mut c_void)>,
}

const _: () = {
    assert!(std::mem::size_of::<SpaChunk>() == 16);
    assert!(std::mem::size_of::<SpaData>() == 40);
    assert!(std::mem::size_of::<SpaBuffer>() == 24);
    assert!(std::mem::size_of::<PwBuffer>() == 40);
    assert!(std::mem::size_of::<PwStreamEvents>() == 96);
};

struct PipeWireApi {
    _lib: Library,
    pw_init: unsafe extern "C" fn(*mut c_int, *mut *mut *mut c_char),
    pw_thread_loop_new: unsafe extern "C" fn(*const c_char, *const c_void) -> *mut c_void,
    pw_thread_loop_destroy: unsafe extern "C" fn(*mut c_void),
    pw_thread_loop_start: unsafe extern "C" fn(*mut c_void) -> c_int,
    pw_thread_loop_stop: unsafe extern "C" fn(*mut c_void),
    pw_thread_loop_lock: unsafe extern "C" fn(*mut c_void),
    pw_thread_loop_unlock: unsafe extern "C" fn(*mut c_void),
    pw_thread_loop_get_loop: unsafe extern "C" fn(*mut c_void) -> *mut c_void,
    pw_properties_new: unsafe extern "C" fn(*const c_char, ...) -> *mut c_void,
    pw_stream_new_simple: unsafe extern "C" fn(
        *mut c_void,
        *const c_char,
        *mut c_void,
        *const PwStreamEvents,
        *mut c_void,
    ) -> *mut c_void,
    pw_stream_destroy: unsafe extern "C" fn(*mut c_void),
    pw_stream_connect: unsafe extern "C" fn(
        *mut c_void,
        c_int,
        u32,
        u32,
        *mut *const c_void,
        u32,
    ) -> c_int,
    pw_stream_disconnect: unsafe extern "C" fn(*mut c_void) -> c_int,
    pw_stream_update_params: unsafe extern "C" fn(*mut c_void, *mut *const c_void, u32) -> c_int,
    pw_stream_dequeue_buffer: unsafe extern "C" fn(*mut c_void) -> *mut PwBuffer,
    pw_stream_queue_buffer: unsafe extern "C" fn(*mut c_void, *mut PwBuffer) -> c_int,
    pw_stream_trigger_process: unsafe extern "C" fn(*mut c_void) -> c_int,
    pw_stream_get_node_id: unsafe extern "C" fn(*mut c_void) -> u32,
}

unsafe impl Send for PipeWireApi {}
unsafe impl Sync for PipeWireApi {}

static PW_INIT_ONCE: Once = Once::new();
static GLOBAL_PW_API: OnceLock<Option<Arc<PipeWireApi>>> = OnceLock::new();

macro_rules! load_pw_sym {
    ($lib:expr, $name:literal, $ty:ty) => {{
        let sym: libloading::Symbol<$ty> = $lib
            .get(concat!($name, "\0").as_bytes())
            .map_err(|e| PipeWireError::LoadFailed(format!("missing {}: {}", $name, e)))?;
        *sym
    }};
}

fn load_pipewire_api() -> Result<Arc<PipeWireApi>, PipeWireError> {
    let cached = GLOBAL_PW_API.get_or_init(|| {
        for cand in ["libpipewire-0.3.so.0", "libpipewire-0.3.so"] {
            let Ok(lib) = (unsafe { Library::new(cand) }) else {
                continue;
            };
            let built: Result<PipeWireApi, PipeWireError> = (|| -> Result<PipeWireApi, PipeWireError> {
                unsafe {
                    Ok(PipeWireApi {
                        pw_init: load_pw_sym!(lib, "pw_init", unsafe extern "C" fn(*mut c_int, *mut *mut *mut c_char)),
                        pw_thread_loop_new: load_pw_sym!(lib, "pw_thread_loop_new", unsafe extern "C" fn(*const c_char, *const c_void) -> *mut c_void),
                        pw_thread_loop_destroy: load_pw_sym!(lib, "pw_thread_loop_destroy", unsafe extern "C" fn(*mut c_void)),
                        pw_thread_loop_start: load_pw_sym!(lib, "pw_thread_loop_start", unsafe extern "C" fn(*mut c_void) -> c_int),
                        pw_thread_loop_stop: load_pw_sym!(lib, "pw_thread_loop_stop", unsafe extern "C" fn(*mut c_void)),
                        pw_thread_loop_lock: load_pw_sym!(lib, "pw_thread_loop_lock", unsafe extern "C" fn(*mut c_void)),
                        pw_thread_loop_unlock: load_pw_sym!(lib, "pw_thread_loop_unlock", unsafe extern "C" fn(*mut c_void)),
                        pw_thread_loop_get_loop: load_pw_sym!(lib, "pw_thread_loop_get_loop", unsafe extern "C" fn(*mut c_void) -> *mut c_void),
                        pw_properties_new: load_pw_sym!(lib, "pw_properties_new", unsafe extern "C" fn(*const c_char, ...) -> *mut c_void),
                        pw_stream_new_simple: load_pw_sym!(
                            lib,
                            "pw_stream_new_simple",
                            unsafe extern "C" fn(*mut c_void, *const c_char, *mut c_void, *const PwStreamEvents, *mut c_void) -> *mut c_void
                        ),
                        pw_stream_destroy: load_pw_sym!(lib, "pw_stream_destroy", unsafe extern "C" fn(*mut c_void)),
                        pw_stream_connect: load_pw_sym!(
                            lib,
                            "pw_stream_connect",
                            unsafe extern "C" fn(*mut c_void, c_int, u32, u32, *mut *const c_void, u32) -> c_int
                        ),
                        pw_stream_disconnect: load_pw_sym!(lib, "pw_stream_disconnect", unsafe extern "C" fn(*mut c_void) -> c_int),
                        pw_stream_update_params: load_pw_sym!(
                            lib,
                            "pw_stream_update_params",
                            unsafe extern "C" fn(*mut c_void, *mut *const c_void, u32) -> c_int
                        ),
                        pw_stream_dequeue_buffer: load_pw_sym!(lib, "pw_stream_dequeue_buffer", unsafe extern "C" fn(*mut c_void) -> *mut PwBuffer),
                        pw_stream_queue_buffer: load_pw_sym!(lib, "pw_stream_queue_buffer", unsafe extern "C" fn(*mut c_void, *mut PwBuffer) -> c_int),
                        pw_stream_trigger_process: load_pw_sym!(lib, "pw_stream_trigger_process", unsafe extern "C" fn(*mut c_void) -> c_int),
                        pw_stream_get_node_id: load_pw_sym!(lib, "pw_stream_get_node_id", unsafe extern "C" fn(*mut c_void) -> u32),
                        _lib: lib,
                    })
                }
            })();
            if let Ok(api) = built {
                PW_INIT_ONCE.call_once(|| unsafe {
                    (api.pw_init)(std::ptr::null_mut(), std::ptr::null_mut());
                });
                return Some(Arc::new(api));
            }
        }
        None
    });
    cached
        .as_ref()
        .map(Arc::clone)
        .ok_or_else(|| PipeWireError::LoadFailed("libpipewire-0.3.so.0 not available".into()))
}

pub fn pipewire_socket_exists() -> bool {
    let remote = std::env::var("PIPEWIRE_REMOTE")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "pipewire-0".to_string());
    if remote.starts_with('/') {
        return PathBuf::from(&remote).exists();
    }
    if let Ok(rt) = std::env::var("PIPEWIRE_RUNTIME_DIR") {
        if !rt.trim().is_empty() && PathBuf::from(rt).join(&remote).exists() {
            return true;
        }
    }
    if let Ok(xdg) = std::env::var("XDG_RUNTIME_DIR") {
        if !xdg.trim().is_empty() && PathBuf::from(xdg).join(&remote).exists() {
            return true;
        }
    }
    false
}

pub fn is_runtime_available() -> bool {
    pipewire_socket_exists() && load_pipewire_api().is_ok()
}

struct StreamShared {
    api: Arc<PipeWireApi>,
    stream: AtomicU64, // raw *mut c_void stored atomically for callback safety
    expected_bytes: usize,
    stride: u32,
    state: AtomicI32,
    node_id: AtomicU32,
    active: AtomicBool,
    frames_pushed: AtomicU64,
    latest_frame: Mutex<Vec<u8>>,
    standby_frame: Vec<u8>,
    last_error: Mutex<String>,
}

unsafe extern "C" fn on_state_changed(
    userdata: *mut c_void,
    _old: c_int,
    state: c_int,
    error: *const c_char,
) {
    if userdata.is_null() {
        return;
    }
    let shared = &*(userdata as *const StreamShared);
    shared.state.store(state, Ordering::Release);
    let stream_ptr = shared.stream.load(Ordering::Acquire) as *mut c_void;
    if !stream_ptr.is_null() {
        let nid = (shared.api.pw_stream_get_node_id)(stream_ptr);
        if nid != PW_ID_ANY {
            shared.node_id.store(nid, Ordering::Release);
        }
    }
    if state == PW_STREAM_STATE_ERROR && !error.is_null() {
        if let Ok(msg) = CStr::from_ptr(error).to_str() {
            if let Ok(mut g) = shared.last_error.lock() {
                *g = msg.to_string();
            }
        }
    }
}

unsafe extern "C" fn on_param_changed(
    userdata: *mut c_void,
    id: u32,
    param: *const c_void,
) {
    if userdata.is_null() || param.is_null() || id != SPA_PARAM_FORMAT {
        return;
    }
    let shared = &*(userdata as *const StreamShared);
    let stream_ptr = shared.stream.load(Ordering::Acquire) as *mut c_void;
    if stream_ptr.is_null() {
        return;
    }
    let mask = (1i32 << SPA_DATA_MEM_FD) | (1i32 << SPA_DATA_MEM_PTR);
    let pod = build_param_buffers_pod(shared.expected_bytes as u32, shared.stride, mask);
    let mut pod_ptr: *const c_void = pod.as_ptr() as *const c_void;
    (shared.api.pw_stream_update_params)(stream_ptr, &mut pod_ptr as *mut *const c_void, 1);
}

unsafe extern "C" fn on_process(userdata: *mut c_void) {
    if userdata.is_null() {
        return;
    }
    let shared = &*(userdata as *const StreamShared);
    let stream_ptr = shared.stream.load(Ordering::Acquire) as *mut c_void;
    if stream_ptr.is_null() {
        return;
    }
    let pw_buf = (shared.api.pw_stream_dequeue_buffer)(stream_ptr);
    if pw_buf.is_null() {
        return;
    }
    let spa_buf = (*pw_buf).buffer;
    if !spa_buf.is_null() && (*spa_buf).n_datas > 0 && !(*spa_buf).datas.is_null() {
        let d0 = &mut *(*spa_buf).datas;
        if !d0.data.is_null() && d0.maxsize > 0 {
            let max_len = d0.maxsize as usize;
            let dst = std::slice::from_raw_parts_mut(d0.data as *mut u8, max_len);
            let copied = if shared.active.load(Ordering::Acquire) {
                // Non-blocking RT lock: send_frame only holds latest_frame for an O(1) Vec header swap (~15ns).
                let mut guard_opt = None;
                for _ in 0..4 {
                    match shared.latest_frame.try_lock() {
                        Ok(g) => {
                            guard_opt = Some(g);
                            break;
                        }
                        Err(std::sync::TryLockError::WouldBlock) => std::hint::spin_loop(),
                        Err(std::sync::TryLockError::Poisoned(p)) => {
                            guard_opt = Some(p.into_inner());
                            break;
                        }
                    }
                }
                if let Some(guard) = guard_opt {
                    if !guard.is_empty() {
                        let n = guard.len().min(max_len);
                        dst[..n].copy_from_slice(&guard[..n]);
                        n
                    } else {
                        let n = shared.standby_frame.len().min(max_len);
                        dst[..n].copy_from_slice(&shared.standby_frame[..n]);
                        n
                    }
                } else {
                    let n = shared.standby_frame.len().min(max_len);
                    dst[..n].copy_from_slice(&shared.standby_frame[..n]);
                    n
                }
            } else {
                let n = shared.standby_frame.len().min(max_len);
                dst[..n].copy_from_slice(&shared.standby_frame[..n]);
                n
            };
            if !d0.chunk.is_null() {
                (*d0.chunk).offset = 0;
                (*d0.chunk).size = copied as u32;
                (*d0.chunk).stride = shared.stride as i32;
                (*d0.chunk).flags = 0;
            }
            if copied > 0 {
                shared.frames_pushed.fetch_add(1, Ordering::Relaxed);
            }
        }
    }
    (shared.api.pw_stream_queue_buffer)(stream_ptr, pw_buf);
}

pub struct LinuxPipeWireHandle {
    api: Arc<PipeWireApi>,
    thread_loop: *mut c_void,
    stream: *mut c_void,
    _events: Box<PwStreamEvents>,
    shared: *mut StreamShared,
    stage_buf: Vec<u8>,
    closed: bool,
}

unsafe impl Send for LinuxPipeWireHandle {}

impl LinuxPipeWireHandle {
    pub fn open(
        device_name: &str,
        width: u32,
        height: u32,
        fps: u32,
        format: PipeWireVideoFormat,
    ) -> Result<Self, PipeWireError> {
        if !pipewire_socket_exists() {
            return Err(PipeWireError::NoDaemon);
        }
        let api = load_pipewire_api()?;
        let expected_bytes = format.frame_bytes(width, height);
        let stride = format.stride_bytes(width);
        let mut standby_frame = vec![0u8; expected_bytes];
        fill_standby_frame(&mut standby_frame, format, width, height);

        let shared_box = Box::new(StreamShared {
            api: Arc::clone(&api),
            stream: AtomicU64::new(0),
            expected_bytes,
            stride,
            state: AtomicI32::new(PW_STREAM_STATE_UNCONNECTED),
            node_id: AtomicU32::new(PW_ID_ANY),
            active: AtomicBool::new(false),
            frames_pushed: AtomicU64::new(0),
            latest_frame: Mutex::new(vec![0u8; expected_bytes]),
            standby_frame,
            last_error: Mutex::new(String::new()),
        });
        let shared_ptr = Box::into_raw(shared_box);

        let events = Box::new(PwStreamEvents {
            version: PW_VERSION_STREAM_EVENTS,
            _pad: 0,
            destroy: None,
            state_changed: Some(on_state_changed),
            control_info: None,
            io_changed: None,
            param_changed: Some(on_param_changed),
            add_buffer: None,
            remove_buffer: None,
            process: Some(on_process),
            drained: None,
            command: None,
            trigger_done: None,
        });

        let loop_name = CString::new("framevcam-pw").unwrap();
        let thread_loop = unsafe { (api.pw_thread_loop_new)(loop_name.as_ptr(), std::ptr::null()) };
        if thread_loop.is_null() {
            unsafe { drop(Box::from_raw(shared_ptr)) };
            return Err(PipeWireError::StreamInit("pw_thread_loop_new returned NULL".into()));
        }

        let clean_name = if device_name.trim().is_empty() {
            "FrameVCam"
        } else {
            device_name.trim()
        };
        let c_stream_name = CString::new(clean_name).unwrap_or_else(|_| CString::new("FrameVCam").unwrap());
        let k_media_type = CString::new("media.type").unwrap();
        let v_video = CString::new("Video").unwrap();
        let k_media_cat = CString::new("media.category").unwrap();
        let v_source = CString::new("Source").unwrap();
        let k_media_role = CString::new("media.role").unwrap();
        let v_camera = CString::new("Camera").unwrap();
        let k_media_class = CString::new("media.class").unwrap();
        let v_video_source = CString::new("Video/Source").unwrap();
        let k_node_name = CString::new("node.name").unwrap();
        let v_node_name = CString::new("framevcam").unwrap();
        let k_node_desc = CString::new("node.description").unwrap();
        let k_node_nick = CString::new("node.nick").unwrap();

        let props = unsafe {
            (api.pw_properties_new)(
                k_media_type.as_ptr(),
                v_video.as_ptr(),
                k_media_cat.as_ptr(),
                v_source.as_ptr(),
                k_media_role.as_ptr(),
                v_camera.as_ptr(),
                k_media_class.as_ptr(),
                v_video_source.as_ptr(),
                k_node_name.as_ptr(),
                v_node_name.as_ptr(),
                k_node_desc.as_ptr(),
                c_stream_name.as_ptr(),
                k_node_nick.as_ptr(),
                c_stream_name.as_ptr(),
                std::ptr::null::<c_char>(),
            )
        };
        if props.is_null() {
            unsafe {
                (api.pw_thread_loop_destroy)(thread_loop);
                drop(Box::from_raw(shared_ptr));
            }
            return Err(PipeWireError::StreamInit("pw_properties_new returned NULL".into()));
        }

        let pw_loop = unsafe { (api.pw_thread_loop_get_loop)(thread_loop) };
        let stream = unsafe {
            (api.pw_stream_new_simple)(
                pw_loop,
                c_stream_name.as_ptr(),
                props,
                &*events as *const PwStreamEvents,
                shared_ptr as *mut c_void,
            )
        };
        if stream.is_null() {
            unsafe {
                (api.pw_thread_loop_destroy)(thread_loop);
                drop(Box::from_raw(shared_ptr));
            }
            return Err(PipeWireError::StreamInit("pw_stream_new_simple returned NULL".into()));
        }
        unsafe {
            (*shared_ptr).stream.store(stream as u64, Ordering::Release);
        }

        let enum_pod = build_video_enum_format_pod(format, width, height, fps.max(1), 1);
        let mut param_ptr: *const c_void = enum_pod.as_ptr() as *const c_void;
        let rc_conn = unsafe {
            (api.pw_stream_connect)(
                stream,
                PW_DIRECTION_OUTPUT,
                PW_ID_ANY,
                PW_STREAM_FLAG_DRIVER | PW_STREAM_FLAG_MAP_BUFFERS,
                &mut param_ptr as *mut *const c_void,
                1,
            )
        };
        if rc_conn < 0 {
            unsafe {
                (api.pw_stream_destroy)(stream);
                (api.pw_thread_loop_destroy)(thread_loop);
                drop(Box::from_raw(shared_ptr));
            }
            return Err(PipeWireError::StreamInit(format!("pw_stream_connect failed rc={rc_conn}")));
        }

        let rc_start = unsafe { (api.pw_thread_loop_start)(thread_loop) };
        if rc_start < 0 {
            unsafe {
                (api.pw_stream_disconnect)(stream);
                (api.pw_stream_destroy)(stream);
                (api.pw_thread_loop_destroy)(thread_loop);
                drop(Box::from_raw(shared_ptr));
            }
            return Err(PipeWireError::StreamInit(format!("pw_thread_loop_start failed rc={rc_start}")));
        }

        Ok(Self {
            api,
            thread_loop,
            stream,
            _events: events,
            shared: shared_ptr,
            stage_buf: vec![0u8; expected_bytes],
            closed: false,
        })
    }

    pub fn send_frame(&mut self, data: &[u8]) -> Result<(), PipeWireError> {
        if self.closed {
            return Err(PipeWireError::Closed);
        }
        let shared = unsafe { &*self.shared };
        if data.len() < shared.expected_bytes {
            return Err(PipeWireError::InvalidFrameSize {
                expected: shared.expected_bytes,
                actual: data.len(),
            });
        }
        // Copy payload into pre-allocated staging buffer OUTSIDE the RT mutex, then swap O(1).
        if self.stage_buf.len() != shared.expected_bytes {
            self.stage_buf.resize(shared.expected_bytes, 0);
        }
        self.stage_buf.copy_from_slice(&data[..shared.expected_bytes]);
        {
            let mut guard = shared.latest_frame.lock().unwrap_or_else(|e| e.into_inner());
            std::mem::swap(&mut *guard, &mut self.stage_buf);
        }
        shared.active.store(true, Ordering::Release);

        if shared.state.load(Ordering::Acquire) == PW_STREAM_STATE_STREAMING {
            unsafe {
                (self.api.pw_thread_loop_lock)(self.thread_loop);
                (self.api.pw_stream_trigger_process)(self.stream);
                (self.api.pw_thread_loop_unlock)(self.thread_loop);
            }
        }
        Ok(())
    }

    pub fn set_inactive(&mut self) {
        if self.closed {
            return;
        }
        let shared = unsafe { &*self.shared };
        shared.active.store(false, Ordering::Release);
        if shared.state.load(Ordering::Acquire) == PW_STREAM_STATE_STREAMING {
            unsafe {
                (self.api.pw_thread_loop_lock)(self.thread_loop);
                (self.api.pw_stream_trigger_process)(self.stream);
                (self.api.pw_thread_loop_unlock)(self.thread_loop);
            }
        }
    }

    pub fn node_id(&self) -> Option<u32> {
        if self.closed {
            return None;
        }
        let shared = unsafe { &*self.shared };
        let nid = shared.node_id.load(Ordering::Acquire);
        if nid != PW_ID_ANY {
            return Some(nid);
        }
        unsafe {
            (self.api.pw_thread_loop_lock)(self.thread_loop);
            let live = (self.api.pw_stream_get_node_id)(self.stream);
            (self.api.pw_thread_loop_unlock)(self.thread_loop);
            if live != PW_ID_ANY {
                shared.node_id.store(live, Ordering::Release);
                return Some(live);
            }
        }
        None
    }

    pub fn state_name(&self) -> &'static str {
        if self.closed {
            return "closed";
        }
        let st = unsafe { (*self.shared).state.load(Ordering::Acquire) };
        match st {
            PW_STREAM_STATE_ERROR => "error",
            PW_STREAM_STATE_UNCONNECTED => "unconnected",
            PW_STREAM_STATE_CONNECTING => "connecting",
            PW_STREAM_STATE_PAUSED => "paused",
            PW_STREAM_STATE_STREAMING => "streaming",
            _ => "unknown",
        }
    }

    pub fn is_streaming(&self) -> bool {
        !self.closed && unsafe { (*self.shared).state.load(Ordering::Acquire) } == PW_STREAM_STATE_STREAMING
    }

    pub fn frames_pushed(&self) -> u64 {
        if self.closed {
            0
        } else {
            unsafe { (*self.shared).frames_pushed.load(Ordering::Relaxed) }
        }
    }

    pub fn close(&mut self) {
        if self.closed {
            return;
        }
        self.closed = true;
        unsafe {
            (self.api.pw_thread_loop_lock)(self.thread_loop);
            (*self.shared).stream.store(0, Ordering::Release);
            (self.api.pw_stream_disconnect)(self.stream);
            (self.api.pw_stream_destroy)(self.stream);
            (self.api.pw_thread_loop_unlock)(self.thread_loop);
            (self.api.pw_thread_loop_stop)(self.thread_loop);
            (self.api.pw_thread_loop_destroy)(self.thread_loop);
            drop(Box::from_raw(self.shared));
        }
        self.stream = std::ptr::null_mut();
        self.thread_loop = std::ptr::null_mut();
        self.shared = std::ptr::null_mut();
        self.stage_buf.clear();
        self.stage_buf.shrink_to_fit();
    }
}

impl Drop for LinuxPipeWireHandle {
    fn drop(&mut self) {
        self.close();
    }
}
