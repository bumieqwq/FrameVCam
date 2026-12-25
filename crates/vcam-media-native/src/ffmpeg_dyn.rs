//! ABI-stable runtime dynamic loader for bundled FFmpeg `avcodec` and `avutil` shared libraries.

use std::ffi::{c_char, c_int, c_uint, c_void, CStr};
use std::path::{Path, PathBuf};
use std::sync::{Arc, OnceLock};

use libloading::Library;
use thiserror::Error;

pub const AV_CODEC_ID_H264: c_int = 27;
pub const AV_CODEC_ID_HEVC: c_int = 173;
pub const AV_CODEC_ID_AV1: c_int = 226;

pub const AV_LOG_QUIET: c_int = -8;
pub const AV_LOG_ERROR: c_int = 16;

/// ABI-frozen leading header of `struct AVFrame` across FFmpeg 5 / 6 / 7 / 8 (verified on avutil 58-61).
#[repr(C)]
pub struct AvFrameHead {
    pub data: [*mut u8; 8],
    pub linesize: [c_int; 8],
    pub extended_data: *mut *mut u8,
    pub width: c_int,
    pub height: c_int,
    pub nb_samples: c_int,
    pub format: c_int,
}

/// ABI-frozen leading header of `struct AVPacket` across FFmpeg 5 / 6 / 7 / 8 (verified on avcodec 60-63).
#[repr(C)]
pub struct AvPacketHead {
    pub buf: *mut c_void,
    pub pts: i64,
    pub dts: i64,
    pub data: *mut u8,
    pub size: c_int,
}

#[derive(Debug, Error)]
pub enum FfmpegLoadError {
    #[error("FFmpeg shared libraries (avcodec/avutil) not found in search paths")]
    NotFound,
    #[error("failed loading shared library {0}: {1}")]
    LoadFailed(String, String),
    #[error("missing required FFmpeg symbol {0}: {1}")]
    MissingSymbol(&'static str, String),
}

pub struct FfmpegApi {
    _avutil_lib: Library,
    _avcodec_lib: Library,
    pub avcodec_version_str: String,
    pub pix_fmt_yuv420p: c_int,
    pub pix_fmt_yuvj420p: c_int,
    pub pix_fmt_nv12: c_int,

    // avutil symbols
    pub av_frame_alloc: unsafe extern "C" fn() -> *mut c_void,
    pub av_frame_free: unsafe extern "C" fn(*mut *mut c_void),
    pub av_frame_unref: unsafe extern "C" fn(*mut c_void),
    pub av_get_pix_fmt: unsafe extern "C" fn(*const c_char) -> c_int,
    pub av_opt_set: unsafe extern "C" fn(*mut c_void, *const c_char, *const c_char, c_int) -> c_int,
    pub av_log_set_level: unsafe extern "C" fn(c_int),

    // avcodec symbols
    pub avcodec_version: unsafe extern "C" fn() -> c_uint,
    pub avcodec_find_decoder_by_name: unsafe extern "C" fn(*const c_char) -> *const c_void,
    pub avcodec_alloc_context3: unsafe extern "C" fn(*const c_void) -> *mut c_void,
    pub avcodec_open2: unsafe extern "C" fn(*mut c_void, *const c_void, *mut *mut c_void) -> c_int,
    pub avcodec_free_context: unsafe extern "C" fn(*mut *mut c_void),
    pub avcodec_send_packet: unsafe extern "C" fn(*mut c_void, *const c_void) -> c_int,
    pub avcodec_receive_frame: unsafe extern "C" fn(*mut c_void, *mut c_void) -> c_int,
    pub avcodec_flush_buffers: unsafe extern "C" fn(*mut c_void),
    pub av_packet_alloc: unsafe extern "C" fn() -> *mut c_void,
    pub av_packet_free: unsafe extern "C" fn(*mut *mut c_void),
    pub av_packet_unref: unsafe extern "C" fn(*mut c_void),
    pub av_new_packet: unsafe extern "C" fn(*mut c_void, c_int) -> c_int,
    pub av_parser_init: unsafe extern "C" fn(c_int) -> *mut c_void,
    pub av_parser_parse2: unsafe extern "C" fn(
        *mut c_void,
        *mut c_void,
        *mut *mut u8,
        *mut c_int,
        *const u8,
        c_int,
        i64,
        i64,
        i64,
    ) -> c_int,
    pub av_parser_close: unsafe extern "C" fn(*mut c_void),
}

// FFmpeg function pointers and loaded shared library handles are immutable and thread-safe.
unsafe impl Send for FfmpegApi {}
unsafe impl Sync for FfmpegApi {}

#[cfg(any(test, all(not(target_os = "windows"), not(target_os = "macos"))))]
fn matches_lib_filename_linux(name_lower: &str, stem: &str) -> bool {
    name_lower == format!("lib{stem}.so")
        || name_lower.starts_with(&format!("lib{stem}.so."))
        || (name_lower.starts_with(&format!("lib{stem}-")) && name_lower.contains(".so"))
}

fn match_lib_in_dir(dir: &Path, stem: &str) -> Option<PathBuf> {
    let entries = std::fs::read_dir(dir).ok()?;
    let mut matched: Vec<PathBuf> = Vec::new();
    for entry in entries.flatten() {
        let path = entry.path();
        if !path.is_file() {
            continue;
        }
        let Some(fname) = path.file_name() else {
            continue;
        };
        let name = fname.to_string_lossy().to_ascii_lowercase();
        #[cfg(target_os = "windows")]
        let is_match = name.starts_with(&format!("{stem}-")) && name.ends_with(".dll");
        #[cfg(target_os = "macos")]
        let is_match = name.starts_with(&format!("lib{stem}.")) && name.ends_with(".dylib");
        #[cfg(all(not(target_os = "windows"), not(target_os = "macos")))]
        let is_match = matches_lib_filename_linux(&name, stem);
        if is_match {
            matched.push(path);
        }
    }
    matched.sort();
    matched.into_iter().next()
}

/// Locate bundled `(avutil, avcodec)` shared libraries given optional hint directories.
pub fn discover_ffmpeg_libs(hint_dirs: &[PathBuf]) -> Option<(PathBuf, PathBuf)> {
    let mut dirs: Vec<PathBuf> = Vec::new();
    if let Ok(env_dir) = std::env::var("VCAM_FFMPEG_LIB_DIR") {
        if !env_dir.trim().is_empty() {
            dirs.push(PathBuf::from(env_dir));
        }
    }
    dirs.extend(hint_dirs.iter().cloned());

    // Also inspect executable directory & sibling av.libs / _internal / av/.dylibs (PyInstaller + venv layouts)
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            dirs.push(parent.to_path_buf());
            dirs.push(parent.join("av.libs"));
            dirs.push(parent.join("_internal"));
            dirs.push(parent.join("_internal").join("av.libs"));
            dirs.push(parent.join("av").join(".dylibs"));
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        for base in [cwd.clone(), cwd.parent().map(Path::to_path_buf).unwrap_or(cwd)] {
            dirs.push(base.join("desktop").join(".venv").join("Lib").join("site-packages").join("av.libs"));
            dirs.push(base.join(".venv").join("Lib").join("site-packages").join("av.libs"));
            for venv_root in [base.join("desktop").join(".venv"), base.join(".venv")] {
                let lib_dir = venv_root.join("lib");
                if let Ok(entries) = std::fs::read_dir(&lib_dir) {
                    for ent in entries.flatten() {
                        let p = ent.path();
                        if p.is_dir() {
                            dirs.push(p.join("site-packages").join("av.libs"));
                        }
                    }
                }
            }
        }
    }

    #[cfg(target_os = "linux")]
    {
        for sys_dir in [
            "/usr/lib/x86_64-linux-gnu",
            "/usr/lib/aarch64-linux-gnu",
            "/usr/lib64",
            "/usr/lib",
            "/usr/local/lib",
        ] {
            dirs.push(PathBuf::from(sys_dir));
        }
    }

    for dir in dirs {
        if !dir.is_dir() {
            continue;
        }
        if let (Some(u), Some(c)) = (match_lib_in_dir(&dir, "avutil"), match_lib_in_dir(&dir, "avcodec")) {
            return Some((u, c));
        }
    }
    None
}

static GLOBAL_FFMPEG: OnceLock<Arc<FfmpegApi>> = OnceLock::new();

macro_rules! load_sym {
    ($lib:expr, $name:literal, $ty:ty) => {{
        let sym: libloading::Symbol<$ty> = $lib
            .get(concat!($name, "\0").as_bytes())
            .map_err(|e| FfmpegLoadError::MissingSymbol($name, e.to_string()))?;
        *sym
    }};
}

impl FfmpegApi {
    pub fn load_or_get(hint_dirs: &[PathBuf]) -> Result<Arc<Self>, FfmpegLoadError> {
        if let Some(existing) = GLOBAL_FFMPEG.get() {
            return Ok(Arc::clone(existing));
        }
        let loaded = if let Some((avutil_path, avcodec_path)) = discover_ffmpeg_libs(hint_dirs) {
            Self::load_from_paths(&avutil_path, &avcodec_path)?
        } else {
            #[cfg(target_os = "linux")]
            {
                Self::load_from_linux_soname_fallback()?
            }
            #[cfg(not(target_os = "linux"))]
            {
                return Err(FfmpegLoadError::NotFound);
            }
        };
        let api = Arc::new(loaded);
        let _ = GLOBAL_FFMPEG.set(Arc::clone(&api));
        Ok(GLOBAL_FFMPEG.get().map(Arc::clone).unwrap_or(api))
    }

    #[cfg(target_os = "linux")]
    fn load_from_linux_soname_fallback() -> Result<Self, FfmpegLoadError> {
        const PAIRS: &[(&str, &str)] = &[
            ("libavutil.so.60", "libavcodec.so.62"),
            ("libavutil.so.59", "libavcodec.so.61"),
            ("libavutil.so.58", "libavcodec.so.60"),
            ("libavutil.so.57", "libavcodec.so.59"),
            ("libavutil.so", "libavcodec.so"),
        ];
        for (u, c) in PAIRS {
            if let Ok(api) = Self::load_from_paths(Path::new(u), Path::new(c)) {
                return Ok(api);
            }
        }
        Err(FfmpegLoadError::NotFound)
    }

    pub fn load_from_paths(avutil_path: &Path, avcodec_path: &Path) -> Result<Self, FfmpegLoadError> {
        unsafe {
            let avutil_lib = Library::new(avutil_path).map_err(|e| {
                FfmpegLoadError::LoadFailed(avutil_path.display().to_string(), e.to_string())
            })?;
            let avcodec_lib = Library::new(avcodec_path).map_err(|e| {
                FfmpegLoadError::LoadFailed(avcodec_path.display().to_string(), e.to_string())
            })?;

            let av_frame_alloc = load_sym!(avutil_lib, "av_frame_alloc", unsafe extern "C" fn() -> *mut c_void);
            let av_frame_free = load_sym!(avutil_lib, "av_frame_free", unsafe extern "C" fn(*mut *mut c_void));
            let av_frame_unref = load_sym!(avutil_lib, "av_frame_unref", unsafe extern "C" fn(*mut c_void));
            let av_get_pix_fmt = load_sym!(avutil_lib, "av_get_pix_fmt", unsafe extern "C" fn(*const c_char) -> c_int);
            let av_opt_set = load_sym!(avutil_lib, "av_opt_set", unsafe extern "C" fn(*mut c_void, *const c_char, *const c_char, c_int) -> c_int);
            let av_log_set_level = load_sym!(avutil_lib, "av_log_set_level", unsafe extern "C" fn(c_int));

            let avcodec_version = load_sym!(avcodec_lib, "avcodec_version", unsafe extern "C" fn() -> c_uint);
            let avcodec_find_decoder_by_name = load_sym!(avcodec_lib, "avcodec_find_decoder_by_name", unsafe extern "C" fn(*const c_char) -> *const c_void);
            let avcodec_alloc_context3 = load_sym!(avcodec_lib, "avcodec_alloc_context3", unsafe extern "C" fn(*const c_void) -> *mut c_void);
            let avcodec_open2 = load_sym!(avcodec_lib, "avcodec_open2", unsafe extern "C" fn(*mut c_void, *const c_void, *mut *mut c_void) -> c_int);
            let avcodec_free_context = load_sym!(avcodec_lib, "avcodec_free_context", unsafe extern "C" fn(*mut *mut c_void));
            let avcodec_send_packet = load_sym!(avcodec_lib, "avcodec_send_packet", unsafe extern "C" fn(*mut c_void, *const c_void) -> c_int);
            let avcodec_receive_frame = load_sym!(avcodec_lib, "avcodec_receive_frame", unsafe extern "C" fn(*mut c_void, *mut c_void) -> c_int);
            let avcodec_flush_buffers = load_sym!(avcodec_lib, "avcodec_flush_buffers", unsafe extern "C" fn(*mut c_void));
            let av_packet_alloc = load_sym!(avcodec_lib, "av_packet_alloc", unsafe extern "C" fn() -> *mut c_void);
            let av_packet_free = load_sym!(avcodec_lib, "av_packet_free", unsafe extern "C" fn(*mut *mut c_void));
            let av_packet_unref = load_sym!(avcodec_lib, "av_packet_unref", unsafe extern "C" fn(*mut c_void));
            let av_new_packet = load_sym!(avcodec_lib, "av_new_packet", unsafe extern "C" fn(*mut c_void, c_int) -> c_int);
            let av_parser_init = load_sym!(avcodec_lib, "av_parser_init", unsafe extern "C" fn(c_int) -> *mut c_void);
            let av_parser_parse2 = load_sym!(
                avcodec_lib,
                "av_parser_parse2",
                unsafe extern "C" fn(*mut c_void, *mut c_void, *mut *mut u8, *mut c_int, *const u8, c_int, i64, i64, i64) -> c_int
            );
            let av_parser_close = load_sym!(avcodec_lib, "av_parser_close", unsafe extern "C" fn(*mut c_void));

            (av_log_set_level)(AV_LOG_QUIET);

            let ver = (avcodec_version)();
            let ver_str = format!("{}.{}.{}", ver >> 16, (ver >> 8) & 0xFF, ver & 0xFF);
            let pix_fmt_yuv420p = (av_get_pix_fmt)(CStr::from_bytes_with_nul_unchecked(b"yuv420p\0").as_ptr());
            let pix_fmt_yuvj420p = (av_get_pix_fmt)(CStr::from_bytes_with_nul_unchecked(b"yuvj420p\0").as_ptr());
            let pix_fmt_nv12 = (av_get_pix_fmt)(CStr::from_bytes_with_nul_unchecked(b"nv12\0").as_ptr());

            Ok(Self {
                _avutil_lib: avutil_lib,
                _avcodec_lib: avcodec_lib,
                avcodec_version_str: ver_str,
                pix_fmt_yuv420p,
                pix_fmt_yuvj420p,
                pix_fmt_nv12,
                av_frame_alloc,
                av_frame_free,
                av_frame_unref,
                av_get_pix_fmt,
                av_opt_set,
                av_log_set_level,
                avcodec_version,
                avcodec_find_decoder_by_name,
                avcodec_alloc_context3,
                avcodec_open2,
                avcodec_free_context,
                avcodec_send_packet,
                avcodec_receive_frame,
                avcodec_flush_buffers,
                av_packet_alloc,
                av_packet_free,
                av_packet_unref,
                av_new_packet,
                av_parser_init,
                av_parser_parse2,
                av_parser_close,
            })
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn linux_filename_matcher_accepts_standard_and_auditwheel_hashed_sonames() {
        assert!(matches_lib_filename_linux("libavcodec.so", "avcodec"));
        assert!(matches_lib_filename_linux("libavcodec.so.61", "avcodec"));
        assert!(matches_lib_filename_linux("libavcodec.so.61.19.101", "avcodec"));
        assert!(matches_lib_filename_linux(
            "libavcodec-a1b2c3d4.so.61.19.101",
            "avcodec"
        ));
        assert!(matches_lib_filename_linux(
            "libavutil-9f8e7d6c.so.59.39.100",
            "avutil"
        ));
        assert!(!matches_lib_filename_linux("libavformat-a1b2c3d4.so.61", "avcodec"));
        assert!(!matches_lib_filename_linux("libavcodec.a", "avcodec"));
        assert!(!matches_lib_filename_linux("avcodec-61.dll", "avcodec"));
    }

    #[test]
    fn discover_ffmpeg_libs_finds_pair_in_hint_dir() {
        let dir = std::env::temp_dir().join(format!("vcam_ffmpeg_dyn_test_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();

        #[cfg(target_os = "windows")]
        let (u_name, c_name) = ("avutil-59.dll", "avcodec-61.dll");
        #[cfg(target_os = "macos")]
        let (u_name, c_name) = ("libavutil.59.dylib", "libavcodec.61.dylib");
        #[cfg(all(not(target_os = "windows"), not(target_os = "macos")))]
        let (u_name, c_name) = ("libavutil-deadbeef.so.59.39.100", "libavcodec-cafebabe.so.61.19.101");

        std::fs::write(dir.join(u_name), b"stub").unwrap();
        std::fs::write(dir.join(c_name), b"stub").unwrap();

        let found = discover_ffmpeg_libs(std::slice::from_ref(&dir));
        let _ = std::fs::remove_dir_all(&dir);

        let (u_path, c_path) = found.expect("should discover stub avutil+avcodec pair");
        assert_eq!(u_path.file_name().unwrap().to_string_lossy(), u_name);
        assert_eq!(c_path.file_name().unwrap().to_string_lossy(), c_name);
    }
}
