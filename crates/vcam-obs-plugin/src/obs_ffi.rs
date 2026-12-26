//! Minimal, ABI-exact C FFI definitions for OBS Studio `libobs` (OBS 28 -> 32+).
//!
//! Zero Qt dependencies and dynamic symbol lookup from the host OBS process (`obs.dll` / `libobs.dylib`)
//! so a single compiled binary runs cleanly across OBS 28, 29, 30, 31, and 32+.

use std::ffi::{c_char, c_float, c_int, c_long, c_void};
use std::sync::OnceLock;

pub const MAX_AV_PLANES: usize = 8;

/// Semantic version macro matching OBS `MAKE_SEMANTIC_VERSION(major, minor, patch)`.
pub const fn make_semantic_version(major: u32, minor: u32, patch: u32) -> u32 {
    ((major & 0xFF) << 24) | ((minor & 0xFF) << 16) | (patch & 0xFFFF)
}

/// Target OBS 28.0.0 baseline ABI (forward-compatible with OBS 28, 29, 30, 31, 32+).
pub const OBS_PLUGIN_TARGET_API_VER: u32 = make_semantic_version(28, 0, 0);

// Source output flags from libobs/obs-source.h
pub const OBS_SOURCE_VIDEO: u32 = 1 << 0;
pub const OBS_SOURCE_ASYNC: u32 = 1 << 2;
pub const OBS_SOURCE_ASYNC_VIDEO: u32 = OBS_SOURCE_ASYNC | OBS_SOURCE_VIDEO;
pub const OBS_SOURCE_DO_NOT_DUPLICATE: u32 = 1 << 7;

// Source type enum from libobs/obs-source.h
pub const OBS_SOURCE_TYPE_INPUT: c_int = 0;

// Icon type enum from libobs/obs-source.h (0=UNKNOWN .. 8=GAME_CAPTURE, 9=CAMERA)
pub const OBS_ICON_TYPE_CAMERA: c_int = 9;

// Text property type (OBS_TEXT_DEFAULT = 0)
pub const OBS_TEXT_DEFAULT: c_int = 0;

// Video formats from libobs/media-io/video-io.h
pub const VIDEO_FORMAT_NONE: c_int = 0;
pub const VIDEO_FORMAT_I420: c_int = 1;
pub const VIDEO_FORMAT_NV12: c_int = 2;
pub const VIDEO_FORMAT_UYVY: c_int = 5;
pub const VIDEO_FORMAT_RGBA: c_int = 6;

// Colorspace & range from libobs/media-io/video-io.h
pub const VIDEO_CS_709: c_int = 2;
pub const VIDEO_RANGE_PARTIAL: c_int = 1;

// Standard BT.709 partial-range fallback matrix (matching libobs video_format_get_parameters)
pub const BT709_PARTIAL_MATRIX: [c_float; 16] = [
    1.164384, 0.0, 1.792741, -0.972945,
    1.164384, -0.213249, -0.532909, 0.301483,
    1.164384, 2.112402, 0.0, -1.133402,
    0.0, 0.0, 0.0, 1.0,
];
pub const BT709_PARTIAL_RANGE_MIN: [c_float; 3] = [0.062745, 0.062745, 0.062745];
pub const BT709_PARTIAL_RANGE_MAX: [c_float; 3] = [0.921569, 0.941176, 0.941176];

/// Exact C layout of `struct obs_source_frame` from `libobs/obs.h`.
#[repr(C)]
pub struct ObsSourceFrame {
    pub data: [*mut u8; MAX_AV_PLANES],
    pub linesize: [u32; MAX_AV_PLANES],
    pub width: u32,
    pub height: u32,
    pub timestamp: u64,
    pub format: c_int,
    pub color_matrix: [c_float; 16],
    pub full_range: bool,
    pub max_luminance: u16,
    pub color_range_min: [c_float; 3],
    pub color_range_max: [c_float; 3],
    pub flip: bool,
    pub flags: u8,
    pub trc: u8,
    pub refs: c_long,
    pub prev_frame: bool,
}

impl Default for ObsSourceFrame {
    fn default() -> Self {
        Self {
            data: [std::ptr::null_mut(); MAX_AV_PLANES],
            linesize: [0; MAX_AV_PLANES],
            width: 0,
            height: 0,
            timestamp: 0,
            format: VIDEO_FORMAT_NONE,
            color_matrix: BT709_PARTIAL_MATRIX,
            full_range: false,
            max_luminance: 0,
            color_range_min: BT709_PARTIAL_RANGE_MIN,
            color_range_max: BT709_PARTIAL_RANGE_MAX,
            flip: false,
            flags: 0,
            trc: 0,
            refs: 0,
            prev_frame: false,
        }
    }
}

/// Prefix-exact C layout of `struct obs_source_info` from `libobs/obs-source.h`
/// up through `icon_type` (stable across OBS 25 -> 32+ via `obs_register_source_s(info, sizeof)`).
#[repr(C)]
pub struct ObsSourceInfo {
    pub id: *const c_char,
    pub r#type: c_int,
    pub output_flags: u32,

    pub get_name: Option<unsafe extern "C" fn(*mut c_void) -> *const c_char>,
    pub create: Option<unsafe extern "C" fn(*mut c_void, *mut c_void) -> *mut c_void>,
    pub destroy: Option<unsafe extern "C" fn(*mut c_void)>,
    pub get_width: Option<unsafe extern "C" fn(*mut c_void) -> u32>,
    pub get_height: Option<unsafe extern "C" fn(*mut c_void) -> u32>,

    pub get_defaults: Option<unsafe extern "C" fn(*mut c_void)>,
    pub get_properties: Option<unsafe extern "C" fn(*mut c_void) -> *mut c_void>,
    pub update: Option<unsafe extern "C" fn(*mut c_void, *mut c_void)>,
    pub activate: Option<unsafe extern "C" fn(*mut c_void)>,
    pub deactivate: Option<unsafe extern "C" fn(*mut c_void)>,
    pub show: Option<unsafe extern "C" fn(*mut c_void)>,
    pub hide: Option<unsafe extern "C" fn(*mut c_void)>,
    pub video_tick: Option<unsafe extern "C" fn(*mut c_void, c_float)>,
    pub video_render: Option<unsafe extern "C" fn(*mut c_void, *mut c_void)>,
    pub filter_video: Option<unsafe extern "C" fn(*mut c_void, *mut ObsSourceFrame) -> *mut ObsSourceFrame>,
    pub filter_audio: Option<unsafe extern "C" fn(*mut c_void, *mut c_void) -> *mut c_void>,
    pub enum_active_sources: Option<unsafe extern "C" fn(*mut c_void, *mut c_void, *mut c_void)>,
    pub save: Option<unsafe extern "C" fn(*mut c_void, *mut c_void)>,
    pub load: Option<unsafe extern "C" fn(*mut c_void, *mut c_void)>,
    pub mouse_click: Option<unsafe extern "C" fn(*mut c_void, *const c_void, i32, bool, u32)>,
    pub mouse_move: Option<unsafe extern "C" fn(*mut c_void, *const c_void, bool)>,
    pub mouse_wheel: Option<unsafe extern "C" fn(*mut c_void, *const c_void, c_int, c_int)>,
    pub focus: Option<unsafe extern "C" fn(*mut c_void, bool)>,
    pub key_click: Option<unsafe extern "C" fn(*mut c_void, *const c_void, bool)>,
    pub filter_remove: Option<unsafe extern "C" fn(*mut c_void, *mut c_void)>,
    pub type_data: *mut c_void,
    pub free_type_data: Option<unsafe extern "C" fn(*mut c_void)>,
    pub audio_render: Option<unsafe extern "C" fn(*mut c_void, *mut u64, *mut c_void, u32, usize, usize) -> bool>,
    pub enum_all_sources: Option<unsafe extern "C" fn(*mut c_void, *mut c_void, *mut c_void)>,
    pub transition_start: Option<unsafe extern "C" fn(*mut c_void)>,
    pub transition_stop: Option<unsafe extern "C" fn(*mut c_void)>,
    pub get_defaults2: Option<unsafe extern "C" fn(*mut c_void, *mut c_void)>,
    pub get_properties2: Option<unsafe extern "C" fn(*mut c_void, *mut c_void) -> *mut c_void>,
    pub audio_mix: Option<unsafe extern "C" fn(*mut c_void, *mut u64, *mut c_void, usize, usize) -> bool>,
    pub icon_type: c_int,
}

impl Default for ObsSourceInfo {
    fn default() -> Self {
        Self {
            id: std::ptr::null(),
            r#type: OBS_SOURCE_TYPE_INPUT,
            output_flags: 0,
            get_name: None,
            create: None,
            destroy: None,
            get_width: None,
            get_height: None,
            get_defaults: None,
            get_properties: None,
            update: None,
            activate: None,
            deactivate: None,
            show: None,
            hide: None,
            video_tick: None,
            video_render: None,
            filter_video: None,
            filter_audio: None,
            enum_active_sources: None,
            save: None,
            load: None,
            mouse_click: None,
            mouse_move: None,
            mouse_wheel: None,
            focus: None,
            key_click: None,
            filter_remove: None,
            type_data: std::ptr::null_mut(),
            free_type_data: None,
            audio_render: None,
            enum_all_sources: None,
            transition_start: None,
            transition_stop: None,
            get_defaults2: None,
            get_properties2: None,
            audio_mix: None,
            icon_type: OBS_ICON_TYPE_CAMERA,
        }
    }
}

pub type FnObsRegisterSourceS = unsafe extern "C" fn(*const ObsSourceInfo, usize);
pub type FnObsSourceOutputVideo = unsafe extern "C" fn(*mut c_void, *const ObsSourceFrame);
pub type FnObsPropertiesCreate = unsafe extern "C" fn() -> *mut c_void;
pub type FnObsPropertiesAddText =
    unsafe extern "C" fn(*mut c_void, *const c_char, *const c_char, c_int) -> *mut c_void;
pub type FnObsDataGetString = unsafe extern "C" fn(*mut c_void, *const c_char) -> *const c_char;
pub type FnObsDataSetDefaultString = unsafe extern "C" fn(*mut c_void, *const c_char, *const c_char);
pub type FnVideoFormatGetParams = unsafe extern "C" fn(
    c_int,
    c_int,
    c_int,
    *mut c_float,
    *mut c_float,
    *mut c_float,
) -> bool;

#[derive(Clone, Copy)]
pub struct ObsApi {
    pub obs_register_source_s: FnObsRegisterSourceS,
    pub obs_source_output_video: FnObsSourceOutputVideo,
    pub obs_properties_create: Option<FnObsPropertiesCreate>,
    pub obs_properties_add_text: Option<FnObsPropertiesAddText>,
    pub obs_data_get_string: Option<FnObsDataGetString>,
    pub obs_data_set_default_string: Option<FnObsDataSetDefaultString>,
    pub video_format_get_parameters_for_format: Option<FnVideoFormatGetParams>,
}

unsafe impl Send for ObsApi {}
unsafe impl Sync for ObsApi {}

static OBS_API: OnceLock<ObsApi> = OnceLock::new();

#[cfg(windows)]
mod dyn_resolve {
    use super::*;
    use std::ffi::CString;

    type HModule = *mut c_void;

    #[link(name = "kernel32")]
    extern "system" {
        fn GetModuleHandleW(name: *const u16) -> HModule;
        fn GetProcAddress(hmod: HModule, name: *const c_char) -> *const c_void;
    }

    pub fn resolve_host_api() -> Option<ObsApi> {
        let wide: Vec<u16> = "obs.dll".encode_utf16().chain(std::iter::once(0)).collect();
        let hmod = unsafe { GetModuleHandleW(wide.as_ptr()) };
        if hmod.is_null() {
            return None;
        }
        unsafe {
            let sym = |name: &str| -> *const c_void {
                let c = CString::new(name).unwrap();
                GetProcAddress(hmod, c.as_ptr())
            };
            let reg = sym("obs_register_source_s");
            let out = sym("obs_source_output_video");
            if reg.is_null() || out.is_null() {
                return None;
            }
            let opt_ptr = |p: *const c_void| if p.is_null() { None } else { Some(p) };
            Some(ObsApi {
                obs_register_source_s: std::mem::transmute(reg),
                obs_source_output_video: std::mem::transmute(out),
                obs_properties_create: opt_ptr(sym("obs_properties_create"))
                    .map(|p| std::mem::transmute(p)),
                obs_properties_add_text: opt_ptr(sym("obs_properties_add_text"))
                    .map(|p| std::mem::transmute(p)),
                obs_data_get_string: opt_ptr(sym("obs_data_get_string"))
                    .map(|p| std::mem::transmute(p)),
                obs_data_set_default_string: opt_ptr(sym("obs_data_set_default_string"))
                    .map(|p| std::mem::transmute(p)),
                video_format_get_parameters_for_format: opt_ptr(sym(
                    "video_format_get_parameters_for_format",
                ))
                .map(|p| std::mem::transmute(p)),
            })
        }
    }
}

#[cfg(unix)]
mod dyn_resolve {
    use super::*;
    use std::ffi::CString;

    #[cfg(target_os = "macos")]
    const RTLD_DEFAULT: *mut c_void = (-2isize) as *mut c_void;
    #[cfg(not(target_os = "macos"))]
    const RTLD_DEFAULT: *mut c_void = std::ptr::null_mut();

    const RTLD_LAZY: c_int = 1;
    #[cfg(target_os = "macos")]
    const RTLD_NOLOAD: c_int = 0x10;
    #[cfg(not(target_os = "macos"))]
    const RTLD_NOLOAD: c_int = 0x04;

    extern "C" {
        fn dlopen(filename: *const c_char, flags: c_int) -> *mut c_void;
        fn dlclose(handle: *mut c_void) -> c_int;
        fn dlsym(handle: *mut c_void, symbol: *const c_char) -> *const c_void;
    }

    unsafe fn resolve_from_handle(handle: *mut c_void) -> Option<ObsApi> {
        let sym = |name: &str| -> *const c_void {
            let c = CString::new(name).unwrap();
            dlsym(handle, c.as_ptr())
        };
        let reg = sym("obs_register_source_s");
        let out = sym("obs_source_output_video");
        if reg.is_null() || out.is_null() {
            return None;
        }
        let opt_ptr = |p: *const c_void| if p.is_null() { None } else { Some(p) };
        Some(ObsApi {
            obs_register_source_s: std::mem::transmute(reg),
            obs_source_output_video: std::mem::transmute(out),
            obs_properties_create: opt_ptr(sym("obs_properties_create"))
                .map(|p| std::mem::transmute(p)),
            obs_properties_add_text: opt_ptr(sym("obs_properties_add_text"))
                .map(|p| std::mem::transmute(p)),
            obs_data_get_string: opt_ptr(sym("obs_data_get_string"))
                .map(|p| std::mem::transmute(p)),
            obs_data_set_default_string: opt_ptr(sym("obs_data_set_default_string"))
                .map(|p| std::mem::transmute(p)),
            video_format_get_parameters_for_format: opt_ptr(sym(
                "video_format_get_parameters_for_format",
            ))
            .map(|p| std::mem::transmute(p)),
        })
    }

    pub fn resolve_host_api() -> Option<ObsApi> {
        unsafe {
            if let Some(api) = resolve_from_handle(RTLD_DEFAULT) {
                return Some(api);
            }
            // Fallback when host OBS loaded libobs with RTLD_LOCAL (observed on some Linux packages)
            #[cfg(target_os = "macos")]
            let candidates: &[&str] = &["libobs.0.dylib", "libobs.framework/libobs"];
            #[cfg(not(target_os = "macos"))]
            let candidates: &[&str] = &["libobs.so.0", "libobs.so"];
            for lib_name in candidates {
                let Ok(c_name) = CString::new(*lib_name) else {
                    continue;
                };
                let h = dlopen(c_name.as_ptr(), RTLD_LAZY | RTLD_NOLOAD);
                if h.is_null() {
                    continue;
                }
                let resolved = resolve_from_handle(h);
                // Keep refcount balanced; host OBS keeps libobs resident for process lifetime.
                dlclose(h);
                if resolved.is_some() {
                    return resolved;
                }
            }
            None
        }
    }
}

pub fn get_obs_api() -> Option<&'static ObsApi> {
    if let Some(api) = OBS_API.get() {
        return Some(api);
    }
    if let Some(resolved) = dyn_resolve::resolve_host_api() {
        let _ = OBS_API.set(resolved);
        return OBS_API.get();
    }
    None
}

/// Install a custom/mock `ObsApi` dispatch table (used by automated Gate C tests & benchmarks).
pub fn install_custom_obs_api(api: ObsApi) -> Result<(), ()> {
    OBS_API.set(api).map_err(|_| ())
}
