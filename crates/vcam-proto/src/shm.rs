//! Cross-platform lock-free triple-buffered shared memory video queue (`VcamShmVideoQueue`).
//!
//! Shared by:
//! - Desktop Python (`vcam_core.RustShmVideoWriter` / `RustShmVideoReader`)
//! - Phase C OBS Studio native plugin (`crates/vcam-obs-plugin`, Windows & macOS 12.7+)
//! - Phase D Windows standalone DirectShow virtual camera (`crates/vcam-vcam-dshow`)
//!
//! Design:
//! - 3 independent frame slots (each 13,000,000 bytes, comfortably holding 4K 3840x2160 NV12 = 12.44 MB).
//! - Per-slot seqlock (`slot_seq`: odd while writer updates, even when stable) + per-slot metadata
//!   guarantees 100% tear-free snapshots across any number of concurrent readers with zero mutexes.
//! - Explicit `state` flag (`0 = idle/disconnected`, `1 = active`) ensures OBS and virtual camera
//!   consumers immediately clear or switch to standby when phone input stops (zero frozen frame).

use std::io;
use std::path::Path;
use std::ptr::NonNull;
use std::sync::atomic::{fence, AtomicU32, AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

pub const DEFAULT_SHM_NAME: &str = "VCamVideoShmV1";
pub const DEFAULT_VCAM_SHM_NAME: &str = "VCamVirtualCamShmV1";
pub const DEFAULT_MF_GLOBAL_SHM_NAME: &str = "Global\\VCamMfShmV1";
pub const DEFAULT_MF_SHM_FILENAME: &str = "vcam_mf.shm";
#[cfg(windows)]
const MF_GLOBAL_SDDL: &str = "D:(A;;GA;;;SY)(A;;GA;;;LS)(A;;GA;;;BA)(A;;GWGR;;;IU)";
pub const SHM_MAGIC: [u8; 4] = *b"VCSH";
pub const SHM_VERSION: u32 = 1;
pub const SHM_SLOT_COUNT: usize = 3;
/// Maximum payload per slot (4K 3840x2160 NV12 = 12,441,600 bytes; 2K RGB24 = 11.06 MB).
pub const SHM_SLOT_CAPACITY: usize = 13_000_000;

#[repr(u32)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ShmPixelFormat {
    Nv12 = 1,
    Uyvy = 2,
    Rgba = 3,
    Rgb24 = 4,
}

impl ShmPixelFormat {
    pub fn from_u32(v: u32) -> Option<Self> {
        match v {
            1 => Some(Self::Nv12),
            2 => Some(Self::Uyvy),
            3 => Some(Self::Rgba),
            4 => Some(Self::Rgb24),
            _ => None,
        }
    }

    pub fn parse(s: &str) -> Self {
        match s.trim().to_ascii_lowercase().as_str() {
            "nv12" => Self::Nv12,
            "uyvy" => Self::Uyvy,
            "rgba" => Self::Rgba,
            "rgb" | "rgb24" => Self::Rgb24,
            _ => Self::Nv12,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Nv12 => "nv12",
            Self::Uyvy => "uyvy",
            Self::Rgba => "rgba",
            Self::Rgb24 => "rgb",
        }
    }

    pub fn expected_bytes(self, width: u32, height: u32) -> usize {
        let w = width as usize;
        let h = height as usize;
        match self {
            Self::Nv12 => w * h * 3 / 2,
            Self::Uyvy => w * h * 2,
            Self::Rgba => w * h * 4,
            Self::Rgb24 => w * h * 3,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ShmFrameMeta {
    pub seq: u64,
    pub width: u32,
    pub height: u32,
    pub fps_num: u32,
    pub fps_den: u32,
    pub format: ShmPixelFormat,
    pub rotation_deg: u32,
    pub mirror_h: bool,
    pub timestamp_ns: u64,
    pub payload_len: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ShmReadOutcome {
    Frame(ShmFrameMeta),
    Unchanged,
    Inactive,
}

#[repr(C, align(64))]
struct ShmHeader {
    magic: [u8; 4],
    version: u32,
    state: AtomicU32, // 0 = inactive/disconnected, 1 = active
    active_slot: AtomicU32,
    write_seq: AtomicU64,
    slot_capacity: u32,
    slot_count: u32,
    writer_pid: AtomicU32,
    _reserved: [u32; 7],
}

#[repr(C, align(64))]
struct ShmSlotHeader {
    /// Seqlock counter: odd while writer is mutating this slot, even when snapshot is complete.
    slot_seq: AtomicU64,
    frame_seq: u64,
    width: u32,
    height: u32,
    fps_num: u32,
    fps_den: u32,
    format: u32,
    rotation_deg: u32,
    mirror_h: u32,
    payload_len: u32,
    timestamp_ns: u64,
    _pad: u64,
}

const HEADER_SIZE: usize = 64;
const SLOT_HEADER_SIZE: usize = 64;
const SLOT_STRIDE: usize = SLOT_HEADER_SIZE + SHM_SLOT_CAPACITY;
pub const SHM_TOTAL_BYTES: usize = HEADER_SIZE + SHM_SLOT_COUNT * SLOT_STRIDE;

const _: () = {
    assert!(std::mem::size_of::<ShmHeader>() == HEADER_SIZE);
    assert!(std::mem::size_of::<ShmSlotHeader>() == SLOT_HEADER_SIZE);
};

// ---------------------------------------------------------------------------
// OS Shared Memory Mapping Backend (Windows kernel32 / POSIX shm_open + mmap)
// ---------------------------------------------------------------------------
#[cfg(windows)]
mod os_shm {
    use super::*;
    use std::ffi::c_void;

    type Handle = *mut c_void;
    const INVALID_HANDLE_VALUE: Handle = (-1isize) as Handle;
    const PAGE_READONLY: u32 = 0x02;
    const PAGE_READWRITE: u32 = 0x04;
    const FILE_MAP_ALL_ACCESS: u32 = 0x000F_001F;
    const FILE_MAP_WRITE: u32 = 0x0002;
    const FILE_MAP_READ: u32 = 0x0004;
    const FILE_MAP_RW: u32 = FILE_MAP_WRITE | FILE_MAP_READ;
    const GENERIC_READ: u32 = 0x8000_0000;
    const GENERIC_WRITE: u32 = 0x4000_0000;
    const FILE_SHARE_READ: u32 = 0x0000_0001;
    const FILE_SHARE_WRITE: u32 = 0x0000_0002;
    const FILE_SHARE_DELETE: u32 = 0x0000_0004;
    const OPEN_EXISTING: u32 = 3;
    const OPEN_ALWAYS: u32 = 4;
    const FILE_ATTRIBUTE_NORMAL: u32 = 0x0000_0080;
    const FILE_BEGIN: u32 = 0;
    const SDDL_REVISION_1: u32 = 1;
    const PROCESS_QUERY_LIMITED_INFORMATION: u32 = 0x1000;
    const STILL_ACTIVE: u32 = 259;
    const ERROR_ACCESS_DENIED: i32 = 5;

    #[repr(C)]
    struct SecurityAttributes {
        n_length: u32,
        lp_security_descriptor: *mut c_void,
        b_inherit_handle: i32,
    }

    #[link(name = "advapi32")]
    extern "system" {
        fn ConvertStringSecurityDescriptorToSecurityDescriptorW(
            string_sd: *const u16,
            string_sd_revision: u32,
            security_descriptor: *mut *mut c_void,
            security_descriptor_size: *mut u32,
        ) -> i32;
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn CreateFileW(
            file_name: *const u16,
            desired_access: u32,
            share_mode: u32,
            security_attributes: *const c_void,
            creation_disposition: u32,
            flags_and_attributes: u32,
            template_file: Handle,
        ) -> Handle;
        fn GetFileSizeEx(hfile: Handle, file_size: *mut i64) -> i32;
        fn SetFilePointerEx(
            hfile: Handle,
            distance: i64,
            new_file_pointer: *mut i64,
            move_method: u32,
        ) -> i32;
        fn SetEndOfFile(hfile: Handle) -> i32;
        fn CreateFileMappingW(
            hfile: Handle,
            attrs: *const c_void,
            flprotect: u32,
            max_high: u32,
            max_low: u32,
            name: *const u16,
        ) -> Handle;
        fn OpenFileMappingW(access: u32, inherit: i32, name: *const u16) -> Handle;
        fn MapViewOfFile(
            hmap: Handle,
            access: u32,
            off_high: u32,
            off_low: u32,
            num_bytes: usize,
        ) -> *mut c_void;
        fn UnmapViewOfFile(base: *const c_void) -> i32;
        fn CloseHandle(h: Handle) -> i32;
        fn LocalFree(hmem: *mut c_void) -> *mut c_void;
        fn OpenProcess(desired_access: u32, inherit: i32, process_id: u32) -> Handle;
        fn GetExitCodeProcess(hprocess: Handle, exit_code: *mut u32) -> i32;
    }

    struct SecurityDescriptorGuard(*mut c_void);
    impl Drop for SecurityDescriptorGuard {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe {
                    LocalFree(self.0);
                }
            }
        }
    }

    fn build_sd(sddl: &str) -> Option<SecurityDescriptorGuard> {
        let wide: Vec<u16> = sddl.encode_utf16().chain(std::iter::once(0)).collect();
        let mut sd: *mut c_void = std::ptr::null_mut();
        let ok = unsafe {
            ConvertStringSecurityDescriptorToSecurityDescriptorW(
                wide.as_ptr(),
                SDDL_REVISION_1,
                &mut sd,
                std::ptr::null_mut(),
            )
        };
        if ok != 0 && !sd.is_null() {
            Some(SecurityDescriptorGuard(sd))
        } else {
            None
        }
    }

    pub fn is_process_alive(pid: u32) -> bool {
        if pid == 0 {
            return false;
        }
        let h = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
        if h.is_null() {
            // ERROR_ACCESS_DENIED means the PID exists at a higher privilege level.
            return io::Error::last_os_error().raw_os_error() == Some(ERROR_ACCESS_DENIED);
        }
        let mut code: u32 = 0;
        let ok = unsafe { GetExitCodeProcess(h, &mut code) };
        unsafe {
            CloseHandle(h);
        }
        ok != 0 && code == STILL_ACTIVE
    }

    #[link(name = "winmm")]
    extern "system" {
        fn timeBeginPeriod(uperiod: u32) -> u32;
        fn timeEndPeriod(uperiod: u32) -> u32;
    }

    pub struct HighResTimerGuard;
    impl HighResTimerGuard {
        pub fn new() -> Self {
            unsafe {
                timeBeginPeriod(1);
            }
            Self
        }
    }
    impl Drop for HighResTimerGuard {
        fn drop(&mut self) {
            unsafe {
                timeEndPeriod(1);
            }
        }
    }

    fn to_wide_local(name: &str) -> Vec<u16> {
        let clean = name.trim().trim_start_matches('/');
        let prefixed = if clean.starts_with("Local\\") || clean.starts_with("Global\\") {
            clean.to_string()
        } else {
            format!("Local\\{clean}")
        };
        prefixed.encode_utf16().chain(std::iter::once(0)).collect()
    }

    fn path_to_wide(path: &Path) -> Vec<u16> {
        use std::os::windows::ffi::OsStrExt;
        path.as_os_str()
            .encode_wide()
            .chain(std::iter::once(0))
            .collect()
    }

    pub struct ShmMapping {
        file_handle: Handle,
        handle: Handle,
        ptr: NonNull<u8>,
        len: usize,
    }

    unsafe impl Send for ShmMapping {}
    unsafe impl Sync for ShmMapping {}

    impl ShmMapping {
        pub fn create_or_open(name: &str, len: usize) -> io::Result<Self> {
            let wide = to_wide_local(name);
            let max_high = ((len as u64) >> 32) as u32;
            let max_low = (len as u64 & 0xFFFF_FFFF) as u32;

            // Grant read-only access to Everyone (WD) and AppContainer (AC) plus Low mandatory
            // label so non-elevated/sandboxed browsers can read frames even if Desktop runs elevated.
            let mut handle: Handle = std::ptr::null_mut();
            for sddl in [
                "D:(A;;GR;;;WD)(A;;GR;;;AC)(A;;GA;;;OW)(A;;GA;;;BA)S:(ML;;NW;;;LW)",
                "D:(A;;GR;;;WD)(A;;GR;;;AC)(A;;GA;;;OW)(A;;GA;;;BA)",
            ] {
                if let Some(sd_guard) = build_sd(sddl) {
                    let sa = SecurityAttributes {
                        n_length: std::mem::size_of::<SecurityAttributes>() as u32,
                        lp_security_descriptor: sd_guard.0,
                        b_inherit_handle: 0,
                    };
                    handle = unsafe {
                        CreateFileMappingW(
                            INVALID_HANDLE_VALUE,
                            &sa as *const SecurityAttributes as *const c_void,
                            PAGE_READWRITE,
                            max_high,
                            max_low,
                            wide.as_ptr(),
                        )
                    };
                    if !handle.is_null() {
                        break;
                    }
                }
            }
            if handle.is_null() {
                handle = unsafe {
                    CreateFileMappingW(
                        INVALID_HANDLE_VALUE,
                        std::ptr::null(),
                        PAGE_READWRITE,
                        max_high,
                        max_low,
                        wide.as_ptr(),
                    )
                };
            }
            if handle.is_null() {
                return Err(io::Error::last_os_error());
            }
            let view = unsafe { MapViewOfFile(handle, FILE_MAP_ALL_ACCESS, 0, 0, len) };
            let Some(ptr) = NonNull::new(view as *mut u8) else {
                let err = io::Error::last_os_error();
                unsafe {
                    CloseHandle(handle);
                }
                return Err(err);
            };
            Ok(Self {
                file_handle: std::ptr::null_mut(),
                handle,
                ptr,
                len,
            })
        }

        pub fn open_readonly(name: &str, len: usize) -> io::Result<Self> {
            let wide = to_wide_local(name);
            let handle = unsafe { OpenFileMappingW(FILE_MAP_READ, 0, wide.as_ptr()) };
            if handle.is_null() {
                return Err(io::Error::last_os_error());
            }
            let view = unsafe { MapViewOfFile(handle, FILE_MAP_READ, 0, 0, len) };
            let Some(ptr) = NonNull::new(view as *mut u8) else {
                let err = io::Error::last_os_error();
                unsafe {
                    CloseHandle(handle);
                }
                return Err(err);
            };
            Ok(Self {
                file_handle: std::ptr::null_mut(),
                handle,
                ptr,
                len,
            })
        }

        /// Open an existing named pagefile-backed pure-RAM mapping with read+write access.
        /// Works for non-admin Session-1 processes opening `Global\...` created by `LOCAL SERVICE` or an admin helper.
        pub fn open_readwrite(name: &str, len: usize) -> io::Result<Self> {
            let wide = to_wide_local(name);
            let handle = unsafe { OpenFileMappingW(FILE_MAP_RW, 0, wide.as_ptr()) };
            if handle.is_null() {
                return Err(io::Error::last_os_error());
            }
            let view = unsafe { MapViewOfFile(handle, FILE_MAP_RW, 0, 0, len) };
            let Some(ptr) = NonNull::new(view as *mut u8) else {
                let err = io::Error::last_os_error();
                unsafe {
                    CloseHandle(handle);
                }
                return Err(err);
            };
            Ok(Self {
                file_handle: std::ptr::null_mut(),
                handle,
                ptr,
                len,
            })
        }

        /// Create or open a named pagefile-backed pure-RAM mapping with an explicit SDDL DACL.
        pub fn create_or_open_with_sddl(name: &str, len: usize, sddl: &str) -> io::Result<Self> {
            let wide = to_wide_local(name);
            let max_high = ((len as u64) >> 32) as u32;
            let max_low = (len as u64 & 0xFFFF_FFFF) as u32;
            let sd_guard = build_sd(sddl);
            let handle = if let Some(ref sd) = sd_guard {
                let sa = SecurityAttributes {
                    n_length: std::mem::size_of::<SecurityAttributes>() as u32,
                    lp_security_descriptor: sd.0,
                    b_inherit_handle: 0,
                };
                unsafe {
                    CreateFileMappingW(
                        INVALID_HANDLE_VALUE,
                        &sa as *const SecurityAttributes as *const c_void,
                        PAGE_READWRITE,
                        max_high,
                        max_low,
                        wide.as_ptr(),
                    )
                }
            } else {
                unsafe {
                    CreateFileMappingW(
                        INVALID_HANDLE_VALUE,
                        std::ptr::null(),
                        PAGE_READWRITE,
                        max_high,
                        max_low,
                        wide.as_ptr(),
                    )
                }
            };
            if handle.is_null() {
                return Err(io::Error::last_os_error());
            }
            let view = unsafe { MapViewOfFile(handle, FILE_MAP_RW, 0, 0, len) };
            let Some(ptr) = NonNull::new(view as *mut u8) else {
                let err = io::Error::last_os_error();
                unsafe {
                    CloseHandle(handle);
                }
                return Err(err);
            };
            Ok(Self {
                file_handle: std::ptr::null_mut(),
                handle,
                ptr,
                len,
            })
        }

        /// Open or create a file-backed unnamed shared mapping so non-admin Session-1 writers
        /// and Session-0 `LOCAL SERVICE` (Windows 11 Camera FrameServer) share frames without
        /// requiring `SeCreateGlobalPrivilege`.
        pub fn create_or_open_file_backed(path: &Path, len: usize) -> io::Result<Self> {
            if let Some(parent) = path.parent() {
                if !parent.as_os_str().is_empty() {
                    let _ = std::fs::create_dir_all(parent);
                }
            }
            let wide = path_to_wide(path);
            let hfile = unsafe {
                CreateFileW(
                    wide.as_ptr(),
                    GENERIC_READ | GENERIC_WRITE,
                    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                    std::ptr::null(),
                    OPEN_ALWAYS,
                    FILE_ATTRIBUTE_NORMAL,
                    std::ptr::null_mut(),
                )
            };
            if hfile.is_null() || hfile == INVALID_HANDLE_VALUE {
                return Err(io::Error::last_os_error());
            }

            let mut cur_size: i64 = 0;
            if unsafe { GetFileSizeEx(hfile, &mut cur_size) } == 0 {
                let err = io::Error::last_os_error();
                unsafe { CloseHandle(hfile) };
                return Err(err);
            }
            if cur_size < len as i64 {
                if unsafe { SetFilePointerEx(hfile, len as i64, std::ptr::null_mut(), FILE_BEGIN) } == 0
                    || unsafe { SetEndOfFile(hfile) } == 0
                {
                    let err = io::Error::last_os_error();
                    unsafe { CloseHandle(hfile) };
                    return Err(err);
                }
            }

            let max_high = ((len as u64) >> 32) as u32;
            let max_low = (len as u64 & 0xFFFF_FFFF) as u32;
            let handle = unsafe {
                CreateFileMappingW(
                    hfile,
                    std::ptr::null(),
                    PAGE_READWRITE,
                    max_high,
                    max_low,
                    std::ptr::null(),
                )
            };
            if handle.is_null() {
                let err = io::Error::last_os_error();
                unsafe { CloseHandle(hfile) };
                return Err(err);
            }
            let view = unsafe { MapViewOfFile(handle, FILE_MAP_ALL_ACCESS, 0, 0, len) };
            let Some(ptr) = NonNull::new(view as *mut u8) else {
                let err = io::Error::last_os_error();
                unsafe {
                    CloseHandle(handle);
                    CloseHandle(hfile);
                }
                return Err(err);
            };
            Ok(Self {
                file_handle: hfile,
                handle,
                ptr,
                len,
            })
        }

        pub fn open_file_backed_readonly(path: &Path, len: usize) -> io::Result<Self> {
            let wide = path_to_wide(path);
            let hfile = unsafe {
                CreateFileW(
                    wide.as_ptr(),
                    GENERIC_READ,
                    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                    std::ptr::null(),
                    OPEN_EXISTING,
                    FILE_ATTRIBUTE_NORMAL,
                    std::ptr::null_mut(),
                )
            };
            if hfile.is_null() || hfile == INVALID_HANDLE_VALUE {
                return Err(io::Error::last_os_error());
            }
            let mut cur_size: i64 = 0;
            if unsafe { GetFileSizeEx(hfile, &mut cur_size) } == 0 || cur_size < len as i64 {
                unsafe { CloseHandle(hfile) };
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "File-backed SHM file smaller than SHM_TOTAL_BYTES",
                ));
            }
            let handle = unsafe {
                CreateFileMappingW(hfile, std::ptr::null(), PAGE_READONLY, 0, 0, std::ptr::null())
            };
            if handle.is_null() {
                let err = io::Error::last_os_error();
                unsafe { CloseHandle(hfile) };
                return Err(err);
            }
            let view = unsafe { MapViewOfFile(handle, FILE_MAP_READ, 0, 0, len) };
            let Some(ptr) = NonNull::new(view as *mut u8) else {
                let err = io::Error::last_os_error();
                unsafe {
                    CloseHandle(handle);
                    CloseHandle(hfile);
                }
                return Err(err);
            };
            Ok(Self {
                file_handle: hfile,
                handle,
                ptr,
                len,
            })
        }

        #[inline]
        pub fn as_ptr(&self) -> *mut u8 {
            self.ptr.as_ptr()
        }

        #[inline]
        pub fn len(&self) -> usize {
            self.len
        }
    }

    impl Drop for ShmMapping {
        fn drop(&mut self) {
            unsafe {
                UnmapViewOfFile(self.ptr.as_ptr() as *const c_void);
                CloseHandle(self.handle);
                if !self.file_handle.is_null() && self.file_handle != INVALID_HANDLE_VALUE {
                    CloseHandle(self.file_handle);
                }
            }
        }
    }
}

#[cfg(unix)]
mod os_shm {
    use super::*;
    use std::ffi::{c_char, c_int, c_void, CString};

    const O_RDONLY: c_int = 0;
    const O_RDWR: c_int = 2;
    #[cfg(target_os = "macos")]
    const O_CREAT: c_int = 0x0200;
    #[cfg(not(target_os = "macos"))]
    const O_CREAT: c_int = 0x0040;
    #[cfg(target_os = "macos")]
    const O_EXCL: c_int = 0x0800;
    #[cfg(not(target_os = "macos"))]
    const O_EXCL: c_int = 0x0080;

    const PROT_READ: c_int = 1;
    const PROT_WRITE: c_int = 2;
    const MAP_SHARED: c_int = 1;
    const MAP_FAILED: *mut c_void = (-1isize) as *mut c_void;

    #[cfg_attr(target_os = "linux", link(name = "rt"))]
    extern "C" {
        fn shm_open(name: *const c_char, oflag: c_int, ...) -> c_int;
        fn shm_unlink(name: *const c_char) -> c_int;
    }

    extern "C" {
        fn ftruncate(fd: c_int, length: i64) -> c_int;
        fn mmap(
            addr: *mut c_void,
            length: usize,
            prot: c_int,
            flags: c_int,
            fd: c_int,
            offset: i64,
        ) -> *mut c_void;
        fn munmap(addr: *mut c_void, length: usize) -> c_int;
        fn kill(pid: c_int, sig: c_int) -> c_int;
    }

    pub fn unlink_shm(name: &str) -> io::Result<()> {
        let cname = to_posix_name(name)?;
        let rc = unsafe { shm_unlink(cname.as_ptr()) };
        if rc == 0 {
            return Ok(());
        }
        let err = io::Error::last_os_error();
        if err.kind() == io::ErrorKind::NotFound {
            Ok(())
        } else {
            Err(err)
        }
    }

    pub fn is_process_alive(pid: u32) -> bool {
        if pid == 0 {
            return false;
        }
        let rc = unsafe { kill(pid as c_int, 0) };
        if rc == 0 {
            return true;
        }
        io::Error::last_os_error().raw_os_error() == Some(1) // EPERM -> exists
    }

    pub struct HighResTimerGuard;
    impl HighResTimerGuard {
        pub fn new() -> Self {
            Self
        }
    }

    fn to_posix_name(name: &str) -> io::Result<CString> {
        let stripped = name
            .trim()
            .trim_start_matches("Local\\")
            .trim_start_matches("Global\\")
            .trim_start_matches('/');
        // macOS limits POSIX shm names to <= 31 chars including leading '/'
        let capped: String = stripped.chars().take(28).collect();
        CString::new(format!("/{capped}")).map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e))
    }

    pub struct ShmMapping {
        ptr: NonNull<u8>,
        len: usize,
    }

    unsafe impl Send for ShmMapping {}
    unsafe impl Sync for ShmMapping {}

    impl ShmMapping {
        pub fn create_or_open(name: &str, len: usize) -> io::Result<Self> {
            use std::os::unix::io::{AsRawFd, FromRawFd};
            let cname = to_posix_name(name)?;
            // Create exclusively first so ftruncate runs only once (macOS returns EINVAL on repeated ftruncate)
            let raw_fd = unsafe { shm_open(cname.as_ptr(), O_CREAT | O_EXCL | O_RDWR, 0o600u32) };
            let file = if raw_fd >= 0 {
                let f = unsafe { std::fs::File::from_raw_fd(raw_fd) };
                if unsafe { ftruncate(f.as_raw_fd(), len as i64) } != 0 {
                    let err = io::Error::last_os_error();
                    drop(f);
                    // Clean up 0-byte segment so subsequent openers never encounter an undersized file
                    unsafe {
                        shm_unlink(cname.as_ptr());
                    }
                    return Err(err);
                }
                f
            } else {
                let err = io::Error::last_os_error();
                if err.kind() != io::ErrorKind::AlreadyExists {
                    return Err(err);
                }
                let existing_fd = unsafe { shm_open(cname.as_ptr(), O_RDWR, 0u32) };
                if existing_fd < 0 {
                    return Err(io::Error::last_os_error());
                }
                let f = unsafe { std::fs::File::from_raw_fd(existing_fd) };
                // Guard against SIGBUS if an older or interrupted process left an undersized segment
                if f.metadata()?.len() < len as u64 {
                    if unsafe { ftruncate(f.as_raw_fd(), len as i64) } != 0
                        || f.metadata()?.len() < len as u64
                    {
                        return Err(io::Error::new(
                            io::ErrorKind::UnexpectedEof,
                            "Existing POSIX SHM object smaller than SHM_TOTAL_BYTES",
                        ));
                    }
                }
                f
            };
            let view = unsafe {
                mmap(
                    std::ptr::null_mut(),
                    len,
                    PROT_READ | PROT_WRITE,
                    MAP_SHARED,
                    file.as_raw_fd(),
                    0,
                )
            };
            drop(file);
            if view == MAP_FAILED || view.is_null() {
                return Err(io::Error::last_os_error());
            }
            Ok(Self {
                ptr: NonNull::new(view as *mut u8).unwrap(),
                len,
            })
        }

        pub fn open_readonly(name: &str, len: usize) -> io::Result<Self> {
            use std::os::unix::io::{AsRawFd, FromRawFd};
            let cname = to_posix_name(name)?;
            let fd = unsafe { shm_open(cname.as_ptr(), O_RDONLY, 0u32) };
            if fd < 0 {
                return Err(io::Error::last_os_error());
            }
            let file = unsafe { std::fs::File::from_raw_fd(fd) };
            // Validate size before mmap so readers never SIGBUS on a half-created or truncated segment
            if file.metadata()?.len() < len as u64 {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "POSIX SHM object smaller than SHM_TOTAL_BYTES",
                ));
            }
            let view = unsafe {
                mmap(
                    std::ptr::null_mut(),
                    len,
                    PROT_READ,
                    MAP_SHARED,
                    file.as_raw_fd(),
                    0,
                )
            };
            drop(file);
            if view == MAP_FAILED || view.is_null() {
                return Err(io::Error::last_os_error());
            }
            Ok(Self {
                ptr: NonNull::new(view as *mut u8).unwrap(),
                len,
            })
        }

        pub fn open_readwrite(name: &str, len: usize) -> io::Result<Self> {
            use std::os::unix::io::{AsRawFd, FromRawFd};
            let cname = to_posix_name(name)?;
            let fd = unsafe { shm_open(cname.as_ptr(), O_RDWR, 0u32) };
            if fd < 0 {
                return Err(io::Error::last_os_error());
            }
            let file = unsafe { std::fs::File::from_raw_fd(fd) };
            if file.metadata()?.len() < len as u64 {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "POSIX SHM object smaller than SHM_TOTAL_BYTES",
                ));
            }
            let view = unsafe {
                mmap(
                    std::ptr::null_mut(),
                    len,
                    PROT_READ | PROT_WRITE,
                    MAP_SHARED,
                    file.as_raw_fd(),
                    0,
                )
            };
            drop(file);
            if view == MAP_FAILED || view.is_null() {
                return Err(io::Error::last_os_error());
            }
            Ok(Self {
                ptr: NonNull::new(view as *mut u8).unwrap(),
                len,
            })
        }

        pub fn create_or_open_with_sddl(name: &str, len: usize, _sddl: &str) -> io::Result<Self> {
            Self::create_or_open(name, len)
        }

        pub fn create_or_open_file_backed(path: &Path, len: usize) -> io::Result<Self> {
            use std::os::unix::io::AsRawFd;
            if let Some(parent) = path.parent() {
                if !parent.as_os_str().is_empty() {
                    std::fs::create_dir_all(parent)?;
                }
            }
            let file = std::fs::OpenOptions::new()
                .read(true)
                .write(true)
                .create(true)
                .truncate(false)
                .open(path)?;
            if file.metadata()?.len() < len as u64 {
                file.set_len(len as u64)?;
            }
            let view = unsafe {
                mmap(
                    std::ptr::null_mut(),
                    len,
                    PROT_READ | PROT_WRITE,
                    MAP_SHARED,
                    file.as_raw_fd(),
                    0,
                )
            };
            if view == MAP_FAILED || view.is_null() {
                return Err(io::Error::last_os_error());
            }
            Ok(Self {
                ptr: NonNull::new(view as *mut u8).unwrap(),
                len,
            })
        }

        pub fn open_file_backed_readonly(path: &Path, len: usize) -> io::Result<Self> {
            use std::os::unix::io::AsRawFd;
            let file = std::fs::OpenOptions::new().read(true).open(path)?;
            if file.metadata()?.len() < len as u64 {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "File-backed SHM file smaller than SHM_TOTAL_BYTES",
                ));
            }
            let view = unsafe {
                mmap(
                    std::ptr::null_mut(),
                    len,
                    PROT_READ,
                    MAP_SHARED,
                    file.as_raw_fd(),
                    0,
                )
            };
            if view == MAP_FAILED || view.is_null() {
                return Err(io::Error::last_os_error());
            }
            Ok(Self {
                ptr: NonNull::new(view as *mut u8).unwrap(),
                len,
            })
        }

        #[inline]
        pub fn as_ptr(&self) -> *mut u8 {
            self.ptr.as_ptr()
        }

        #[inline]
        pub fn len(&self) -> usize {
            self.len
        }
    }

    impl Drop for ShmMapping {
        fn drop(&mut self) {
            unsafe {
                munmap(self.ptr.as_ptr() as *mut c_void, self.len);
            }
        }
    }
}

/// Remove a named shared memory object on POSIX (`/dev/shm/<name>`); no-op on Windows.
pub fn unlink_shm(name: &str) -> io::Result<()> {
    #[cfg(unix)]
    {
        os_shm::unlink_shm(name)
    }
    #[cfg(windows)]
    {
        let _ = name;
        Ok(())
    }
}

// ---------------------------------------------------------------------------
// Writer & Reader Public API
// ---------------------------------------------------------------------------
pub struct ShmVideoWriter {
    name: String,
    mapping: Option<os_shm::ShmMapping>,
    lazy_global: bool,
    next_seq: u64,
    next_slot: usize,
}

impl ShmVideoWriter {
    fn init_mapping_header(mapping: &os_shm::ShmMapping) -> u64 {
        let header = unsafe { &mut *(mapping.as_ptr() as *mut ShmHeader) };
        let existing_seq = if header.magic == SHM_MAGIC && header.version == SHM_VERSION {
            header.write_seq.load(Ordering::Acquire)
        } else {
            header.state.store(0, Ordering::Release);
            header.active_slot.store(0, Ordering::Release);
            header.write_seq.store(0, Ordering::Release);
            header.slot_capacity = SHM_SLOT_CAPACITY as u32;
            header.slot_count = SHM_SLOT_COUNT as u32;
            for i in 0..SHM_SLOT_COUNT {
                let slot = unsafe {
                    &mut *(mapping.as_ptr().add(HEADER_SIZE + i * SLOT_STRIDE) as *mut ShmSlotHeader)
                };
                slot.slot_seq.store(0, Ordering::Release);
            }
            header.writer_pid.store(std::process::id(), Ordering::Release);
            header.version = SHM_VERSION;
            fence(Ordering::Release);
            header.magic = SHM_MAGIC;
            0
        };
        header.writer_pid.store(std::process::id(), Ordering::Release);
        existing_seq
    }

    fn from_mapping(name: String, mapping: os_shm::ShmMapping) -> Self {
        let existing_seq = Self::init_mapping_header(&mapping);
        Self {
            name,
            mapping: Some(mapping),
            lazy_global: false,
            next_seq: existing_seq,
            next_slot: 0,
        }
    }

    pub fn create_or_open(name: &str) -> io::Result<Self> {
        let clean = if name.trim().is_empty() {
            DEFAULT_SHM_NAME
        } else {
            name.trim()
        };
        let mapping = os_shm::ShmMapping::create_or_open(clean, SHM_TOTAL_BYTES)?;
        Ok(Self::from_mapping(clean.to_string(), mapping))
    }

    /// Pure-RAM cross-session writer for `Global\VCamMfShmV1` (zero SSD writes).
    /// - If the section already exists (created by FrameServer `LOCAL SERVICE` or R2 UAC helper),
    ///   attaches immediately via `OpenFileMappingW(FILE_MAP_WRITE | FILE_MAP_READ)`.
    /// - If running elevated (possesses `SeCreateGlobalPrivilege`), creates it directly in RAM.
    /// - Otherwise stays lazily detached until FrameServer or R2 creates it, attaching automatically
    ///   on the very next `write_frame()` / `try_attach()` call (< 5us check).
    pub fn create_or_attach_global_lazy(name: &str) -> Self {
        let clean = if name.trim().is_empty() {
            DEFAULT_MF_GLOBAL_SHM_NAME
        } else {
            name.trim()
        };
        let mut writer = Self {
            name: clean.to_string(),
            mapping: None,
            lazy_global: true,
            next_seq: 0,
            next_slot: 0,
        };
        writer.try_attach();
        writer
    }

    pub fn create_or_open_file(path: &Path) -> io::Result<Self> {
        let mapping = os_shm::ShmMapping::create_or_open_file_backed(path, SHM_TOTAL_BYTES)?;
        Ok(Self::from_mapping(path.to_string_lossy().to_string(), mapping))
    }

    pub fn try_attach(&mut self) -> bool {
        if self.mapping.is_some() {
            return true;
        }
        if !self.lazy_global {
            return false;
        }
        if let Ok(m) = os_shm::ShmMapping::open_readwrite(&self.name, SHM_TOTAL_BYTES) {
            self.next_seq = Self::init_mapping_header(&m);
            self.mapping = Some(m);
            return true;
        }
        #[cfg(windows)]
        let created = os_shm::ShmMapping::create_or_open_with_sddl(&self.name, SHM_TOTAL_BYTES, MF_GLOBAL_SDDL);
        #[cfg(not(windows))]
        let created = os_shm::ShmMapping::create_or_open_with_sddl(&self.name, SHM_TOTAL_BYTES, "");
        if let Ok(m) = created {
            self.next_seq = Self::init_mapping_header(&m);
            self.mapping = Some(m);
            return true;
        }
        false
    }

    pub fn is_attached(&self) -> bool {
        self.mapping.is_some()
    }

    pub fn name(&self) -> &str {
        &self.name
    }

    pub fn current_seq(&self) -> u64 {
        self.next_seq
    }

    pub fn is_active(&self) -> bool {
        let Some(ref mapping) = self.mapping else {
            return false;
        };
        let header = unsafe { &*(mapping.as_ptr() as *const ShmHeader) };
        header.state.load(Ordering::Acquire) == 1
    }

    /// Mark the channel inactive immediately (on disconnect/stop) so all readers clear/standby.
    pub fn set_inactive(&mut self) {
        if let Some(ref mapping) = self.mapping {
            let header = unsafe { &*(mapping.as_ptr() as *const ShmHeader) };
            header.state.store(0, Ordering::Release);
        }
    }

    /// Write one video frame into the next ring slot with lock-free seqlock fencing.
    #[allow(clippy::too_many_arguments)]
    pub fn write_frame(
        &mut self,
        payload: &[u8],
        width: u32,
        height: u32,
        fps_num: u32,
        fps_den: u32,
        format: ShmPixelFormat,
        rotation_deg: u32,
        mirror_h: bool,
        timestamp_ns: u64,
    ) -> io::Result<u64> {
        if payload.is_empty() || payload.len() > SHM_SLOT_CAPACITY {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                format!(
                    "SHM payload size {} out of range (1..={})",
                    payload.len(),
                    SHM_SLOT_CAPACITY
                ),
            ));
        }
        if width < 16 || height < 16 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                format!("Invalid SHM dimensions {}x{}", width, height),
            ));
        }
        if self.mapping.is_none() && !self.try_attach() {
            // Waiting for Session-0 FrameServer (R1) or UAC helper (R2) to create the pure-RAM section.
            return Ok(0);
        }
        let mapping = self.mapping.as_ref().unwrap();

        let slot_idx = self.next_slot;
        self.next_slot = (self.next_slot + 1) % SHM_SLOT_COUNT;
        self.next_seq = self.next_seq.wrapping_add(1).max(1);
        let frame_seq = self.next_seq;

        let slot_base = unsafe { mapping.as_ptr().add(HEADER_SIZE + slot_idx * SLOT_STRIDE) };
        let slot_hdr = unsafe { &mut *(slot_base as *mut ShmSlotHeader) };
        let slot_data = unsafe { slot_base.add(SLOT_HEADER_SIZE) };

        // 1. Mark slot as being written (odd seqlock)
        let prev_s = slot_hdr.slot_seq.load(Ordering::Relaxed);
        let odd_s = (prev_s | 1).wrapping_add(2);
        slot_hdr.slot_seq.store(odd_s, Ordering::Release);
        fence(Ordering::Release);

        // 2. Write metadata + payload bytes
        slot_hdr.frame_seq = frame_seq;
        slot_hdr.width = width;
        slot_hdr.height = height;
        slot_hdr.fps_num = fps_num.max(1);
        slot_hdr.fps_den = fps_den.max(1);
        slot_hdr.format = format as u32;
        slot_hdr.rotation_deg = rotation_deg % 360;
        slot_hdr.mirror_h = u32::from(mirror_h);
        slot_hdr.payload_len = payload.len() as u32;
        slot_hdr.timestamp_ns = timestamp_ns;

        unsafe {
            std::ptr::copy_nonoverlapping(payload.as_ptr(), slot_data, payload.len());
        }

        // 3. Publish completed slot (even seqlock) and expose globally
        let even_s = odd_s.wrapping_add(1);
        slot_hdr.slot_seq.store(even_s, Ordering::Release);

        let header = unsafe { &*(mapping.as_ptr() as *const ShmHeader) };
        header.writer_pid.store(std::process::id(), Ordering::Release);
        header.active_slot.store(slot_idx as u32, Ordering::Release);
        header.write_seq.store(frame_seq, Ordering::Release);
        header.state.store(1, Ordering::Release);

        Ok(frame_seq)
    }
}

impl Drop for ShmVideoWriter {
    fn drop(&mut self) {
        self.set_inactive();
    }
}

pub struct ShmVideoReader {
    name: String,
    mapping: os_shm::ShmMapping,
    stage_buf: Mutex<Vec<u8>>,
}

impl ShmVideoReader {
    fn from_mapping(name: String, mapping: os_shm::ShmMapping) -> io::Result<Self> {
        let header = unsafe { &*(mapping.as_ptr() as *const ShmHeader) };
        if header.magic != SHM_MAGIC || header.version != SHM_VERSION {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Invalid VCam SHM header magic/version",
            ));
        }
        Ok(Self {
            name,
            mapping,
            stage_buf: Mutex::new(Vec::new()),
        })
    }

    pub fn open(name: &str) -> io::Result<Self> {
        let clean = if name.trim().is_empty() {
            DEFAULT_SHM_NAME
        } else {
            name.trim()
        };
        let mapping = os_shm::ShmMapping::open_readonly(clean, SHM_TOTAL_BYTES)?;
        Self::from_mapping(clean.to_string(), mapping)
    }

    pub fn open_file(path: &Path) -> io::Result<Self> {
        let mapping = os_shm::ShmMapping::open_file_backed_readonly(path, SHM_TOTAL_BYTES)?;
        Self::from_mapping(path.to_string_lossy().to_string(), mapping)
    }

    pub fn name(&self) -> &str {
        &self.name
    }

    pub fn is_active(&self) -> bool {
        let header = unsafe { &*(self.mapping.as_ptr() as *const ShmHeader) };
        header.state.load(Ordering::Acquire) == 1
    }

    pub fn latest_seq(&self) -> u64 {
        let header = unsafe { &*(self.mapping.as_ptr() as *const ShmHeader) };
        header.write_seq.load(Ordering::Acquire)
    }

    pub fn writer_pid(&self) -> u32 {
        let header = unsafe { &*(self.mapping.as_ptr() as *const ShmHeader) };
        header.writer_pid.load(Ordering::Acquire)
    }

    pub fn is_writer_alive(&self) -> bool {
        os_shm::is_process_alive(self.writer_pid())
    }

    /// Non-blocking lock-free snapshot read of the latest frame if `seq != last_seq`.
    pub fn try_read_latest(&self, last_seq: u64, out_buf: &mut Vec<u8>) -> ShmReadOutcome {
        let header = unsafe { &*(self.mapping.as_ptr() as *const ShmHeader) };
        if header.state.load(Ordering::Acquire) == 0 {
            return ShmReadOutcome::Inactive;
        }
        let seq = header.write_seq.load(Ordering::Acquire);
        if seq == 0 || seq == last_seq {
            return ShmReadOutcome::Unchanged;
        }

        let mut stage = self.stage_buf.lock().unwrap_or_else(|e| e.into_inner());

        // Up to 4 seqlock retries in case writer wrapped around on an ultra-fast stream
        for _ in 0..4 {
            let slot_idx = (header.active_slot.load(Ordering::Acquire) as usize) % SHM_SLOT_COUNT;
            let slot_base =
                unsafe { self.mapping.as_ptr().add(HEADER_SIZE + slot_idx * SLOT_STRIDE) };
            let slot_hdr = unsafe { &*(slot_base as *const ShmSlotHeader) };
            let slot_data = unsafe { slot_base.add(SLOT_HEADER_SIZE) };

            let s1 = slot_hdr.slot_seq.load(Ordering::Acquire);
            if s1 == 0 || (s1 & 1) == 1 {
                std::hint::spin_loop();
                continue;
            }

            let frame_seq = slot_hdr.frame_seq;
            let width = slot_hdr.width;
            let height = slot_hdr.height;
            let fps_num = slot_hdr.fps_num;
            let fps_den = slot_hdr.fps_den;
            let format = match ShmPixelFormat::from_u32(slot_hdr.format) {
                Some(f) => f,
                None => continue,
            };
            let rotation_deg = slot_hdr.rotation_deg;
            let mirror_h = slot_hdr.mirror_h != 0;
            let payload_len = slot_hdr.payload_len as usize;
            let timestamp_ns = slot_hdr.timestamp_ns;

            if width < 16 || height < 16 || width > 3840 || height > 3840 {
                continue;
            }
            let min_bytes = format.expected_bytes(width, height);
            if payload_len == 0
                || payload_len < min_bytes
                || payload_len > SHM_SLOT_CAPACITY
                || payload_len > self.mapping.len()
            {
                continue;
            }
            stage.resize(payload_len, 0);
            unsafe {
                std::ptr::copy_nonoverlapping(slot_data, stage.as_mut_ptr(), payload_len);
            }
            fence(Ordering::Acquire);
            let s2 = slot_hdr.slot_seq.load(Ordering::Acquire);
            if s1 == s2 {
                if frame_seq == last_seq {
                    return ShmReadOutcome::Unchanged;
                }
                // Atomic O(1) swap: caller's out_buf is NEVER corrupted by torn seqlock retries.
                std::mem::swap(out_buf, &mut *stage);
                return ShmReadOutcome::Frame(ShmFrameMeta {
                    seq: frame_seq,
                    width,
                    height,
                    fps_num,
                    fps_den,
                    format,
                    rotation_deg,
                    mirror_h,
                    timestamp_ns,
                    payload_len,
                });
            }
        }
        ShmReadOutcome::Unchanged
    }

    /// Adaptive low-latency wait (200us spin + 1ms high-res sleep) for next frame or inactive state.
    pub fn wait_next_frame(
        &self,
        last_seq: u64,
        timeout: Duration,
        out_buf: &mut Vec<u8>,
    ) -> ShmReadOutcome {
        let _timer = os_shm::HighResTimerGuard::new();
        let deadline = Instant::now() + timeout;
        let spin_until = Instant::now() + Duration::from_micros(250);
        loop {
            match self.try_read_latest(last_seq, out_buf) {
                ShmReadOutcome::Unchanged => {
                    let now = Instant::now();
                    if now >= deadline {
                        return ShmReadOutcome::Unchanged;
                    }
                    if now < spin_until {
                        std::hint::spin_loop();
                    } else {
                        std::thread::sleep(Duration::from_millis(1));
                    }
                }
                other => return other,
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;
    use std::thread;

    #[test]
    fn shm_triple_buffer_4k_roundtrip_and_disconnect() {
        let name = format!("VCamShmTest4K_{}", std::process::id());
        let mut writer = ShmVideoWriter::create_or_open(&name).expect("create shm writer");
        let reader = ShmVideoReader::open(&name).expect("open shm reader");

        // Initially inactive
        let mut buf = Vec::new();
        assert_eq!(reader.try_read_latest(0, &mut buf), ShmReadOutcome::Inactive);

        // Write 4K NV12 frame (3840x2160 * 3 / 2 = 12,441,600 bytes)
        let len_4k = ShmPixelFormat::Nv12.expected_bytes(3840, 2160);
        let mut payload = vec![0u8; len_4k];
        payload[0] = 0x12;
        payload[len_4k / 2] = 0xAB;
        payload[len_4k - 1] = 0xEF;

        let seq1 = writer
            .write_frame(&payload, 3840, 2160, 60, 1, ShmPixelFormat::Nv12, 0, false, 123456)
            .expect("write 4k frame");
        assert!(seq1 >= 1);

        match reader.try_read_latest(0, &mut buf) {
            ShmReadOutcome::Frame(meta) => {
                assert_eq!(meta.seq, seq1);
                assert_eq!((meta.width, meta.height), (3840, 2160));
                assert_eq!(meta.format, ShmPixelFormat::Nv12);
                assert_eq!(meta.timestamp_ns, 123456);
                assert_eq!(buf.len(), len_4k);
                assert_eq!(buf[0], 0x12);
                assert_eq!(buf[len_4k / 2], 0xAB);
                assert_eq!(buf[len_4k - 1], 0xEF);
            }
            other => panic!("expected 4K frame, got {:?}", other),
        }

        // Same seq returns Unchanged
        assert_eq!(reader.try_read_latest(seq1, &mut buf), ShmReadOutcome::Unchanged);

        // Disconnect clears immediately
        writer.set_inactive();
        assert_eq!(reader.try_read_latest(seq1, &mut buf), ShmReadOutcome::Inactive);
    }

    #[test]
    #[ignore = "stress test; run locally with `cargo test -p vcam-proto -- --ignored`"]
    fn shm_concurrent_multi_reader_stress_and_dynamic_res_switch() {
        let name = format!("VCamShmTestConc_{}", std::process::id());
        let mut writer = ShmVideoWriter::create_or_open(&name).expect("create writer");

        let stages: &[(u32, u32)] = &[(1280, 720), (1920, 1080), (3840, 2160), (1080, 1920)];
        let done = Arc::new(AtomicU32::new(0));
        let ready = Arc::new(std::sync::Barrier::new(3));
        let counts = Arc::new([
            std::sync::atomic::AtomicUsize::new(0),
            std::sync::atomic::AtomicUsize::new(0),
        ]);

        let mut handles = Vec::new();
        for idx in 0..2 {
            let n = name.clone();
            let d = Arc::clone(&done);
            let r = Arc::clone(&ready);
            let c = Arc::clone(&counts);
            handles.push(thread::spawn(move || {
                let reader = ShmVideoReader::open(&n).expect("open reader");
                r.wait();
                let mut buf = Vec::new();
                let mut last_seq = 0u64;
                let mut frames_ok = 0usize;
                while d.load(Ordering::Acquire) == 0 {
                    match reader.wait_next_frame(last_seq, Duration::from_millis(5), &mut buf) {
                        ShmReadOutcome::Frame(meta) => {
                            assert!(meta.seq > last_seq);
                            let expected = meta.format.expected_bytes(meta.width, meta.height);
                            assert_eq!(buf.len(), expected);
                            // Verify tear-free uniform fill tag (first == middle == last byte)
                            let tag = buf[0];
                            assert_eq!(buf[expected / 2], tag, "torn frame detected in middle");
                            assert_eq!(buf[expected - 1], tag, "torn frame detected at end");
                            last_seq = meta.seq;
                            frames_ok += 1;
                            c[idx].store(frames_ok, Ordering::Release);
                        }
                        ShmReadOutcome::Inactive | ShmReadOutcome::Unchanged => {}
                    }
                }
                frames_ok
            }));
        }

        ready.wait();
        let deadline = std::time::Instant::now() + Duration::from_secs(10);
        let mut i = 0u64;
        while i < 40
            || (counts.iter().any(|c| c.load(Ordering::Acquire) < 5)
                && std::time::Instant::now() < deadline)
        {
            let (w, h) = stages[(i as usize / 10) % stages.len()];
            let len = ShmPixelFormat::Nv12.expected_bytes(w, h);
            let tag = ((i * 7 + 13) & 0xFF) as u8;
            let frame = vec![tag; len];
            writer
                .write_frame(&frame, w, h, 60, 1, ShmPixelFormat::Nv12, 0, false, i * 16_666_666)
                .expect("write frame");
            thread::sleep(Duration::from_millis(if i < 40 { 8 } else { 15 }));
            i += 1;
        }

        writer.set_inactive();
        done.store(1, Ordering::Release);
        for h in handles {
            let cnt = h.join().expect("reader thread");
            assert!(cnt >= 5, "reader received too few frames: {}", cnt);
        }
    }

    #[test]
    fn shm_sddl_acl_dual_channel_and_writer_liveness() {
        let ch_obs = format!("VCamObsIso_{}", std::process::id());
        let ch_vcam = format!("VCamDShowIso_{}", std::process::id());
        assert_ne!(DEFAULT_SHM_NAME, DEFAULT_VCAM_SHM_NAME);

        let mut w_obs = ShmVideoWriter::create_or_open(&ch_obs).expect("create obs shm");
        let mut w_vcam = ShmVideoWriter::create_or_open(&ch_vcam).expect("create vcam shm");
        let r_obs = ShmVideoReader::open(&ch_obs).expect("open obs shm");
        let r_vcam = ShmVideoReader::open(&ch_vcam).expect("open vcam shm");

        assert_eq!(r_vcam.writer_pid(), std::process::id());
        assert!(r_vcam.is_writer_alive());
        assert!(!os_shm::is_process_alive(0));

        let payload_a = vec![0x22u8; ShmPixelFormat::Nv12.expected_bytes(640, 480)];
        let payload_b = vec![0x99u8; ShmPixelFormat::Nv12.expected_bytes(640, 480)];
        w_obs
            .write_frame(&payload_a, 640, 480, 30, 1, ShmPixelFormat::Nv12, 0, false, 100)
            .expect("write obs");
        w_vcam
            .write_frame(&payload_b, 640, 480, 30, 1, ShmPixelFormat::Nv12, 0, true, 200)
            .expect("write vcam");

        // Deactivating OBS channel must NOT affect isolated VCam channel
        w_obs.set_inactive();
        let mut buf_obs = Vec::new();
        let mut buf_vcam = Vec::new();
        assert_eq!(r_obs.try_read_latest(0, &mut buf_obs), ShmReadOutcome::Inactive);
        match r_vcam.try_read_latest(0, &mut buf_vcam) {
            ShmReadOutcome::Frame(meta) => {
                assert!(meta.mirror_h);
                assert_eq!(buf_vcam[0], 0x99);
            }
            other => panic!("expected active isolated vcam frame, got {:?}", other),
        }
    }

    #[test]
    fn shm_file_backed_roundtrip_disconnect_and_multi_reader() {
        let file_path = std::env::temp_dir().join(format!(
            "vcam_file_shm_test_{}_{}.shm",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        {
            let mut writer =
                ShmVideoWriter::create_or_open_file(&file_path).expect("create file-backed shm");
            let reader1 = ShmVideoReader::open_file(&file_path).expect("open file-backed reader1");
            let reader2 = ShmVideoReader::open_file(&file_path).expect("open file-backed reader2");
            assert!(reader1.is_writer_alive());
            assert_eq!(reader1.writer_pid(), std::process::id());

            let len = ShmPixelFormat::Nv12.expected_bytes(1920, 1080);
            let mut payload = vec![0x5Au8; len];
            payload[0] = 0xD1;
            payload[len - 1] = 0x7E;

            let seq = writer
                .write_frame(&payload, 1920, 1080, 60, 1, ShmPixelFormat::Nv12, 0, false, 99999)
                .expect("write file-backed frame");

            let mut buf1 = Vec::new();
            let mut buf2 = Vec::new();
            match reader1.try_read_latest(0, &mut buf1) {
                ShmReadOutcome::Frame(meta) => {
                    assert_eq!(meta.seq, seq);
                    assert_eq!((meta.width, meta.height), (1920, 1080));
                    assert_eq!(buf1[0], 0xD1);
                    assert_eq!(buf1[len - 1], 0x7E);
                }
                other => panic!("reader1 expected frame, got {:?}", other),
            }
            match reader2.try_read_latest(0, &mut buf2) {
                ShmReadOutcome::Frame(meta) => {
                    assert_eq!(meta.seq, seq);
                    assert_eq!(buf2.len(), len);
                }
                other => panic!("reader2 expected frame, got {:?}", other),
            }

            writer.set_inactive();
            assert_eq!(reader1.try_read_latest(seq, &mut buf1), ShmReadOutcome::Inactive);
        }
        let _ = std::fs::remove_file(&file_path);
    }

    #[test]
    fn shm_global_lazy_writer_attaches_pure_ram_and_switches_inactive() {
        // Simulates R1: consumer/FrameServer creates a blank pure-RAM section first,
        // then non-admin writer opens it via open_readwrite(), initializes VCSH, writes frames, and disconnects.
        let ch = format!("VCamPureRamLazy_{}", std::process::id());
        let blank_section =
            os_shm::ShmMapping::create_or_open(&ch, SHM_TOTAL_BYTES).expect("create pure-ram section");
        let mut writer = ShmVideoWriter::create_or_attach_global_lazy(&ch);
        assert!(writer.is_attached());

        let reader = ShmVideoReader::open(&ch).expect("open reader after lazy attach");
        let len = ShmPixelFormat::Nv12.expected_bytes(1280, 720);
        let mut payload = vec![0x77u8; len];
        payload[0] = 0xCC;
        let seq = writer
            .write_frame(&payload, 1280, 720, 60, 1, ShmPixelFormat::Nv12, 0, false, 77777)
            .expect("write pure-ram frame");
        assert!(seq >= 1);

        let mut buf = Vec::new();
        match reader.try_read_latest(0, &mut buf) {
            ShmReadOutcome::Frame(meta) => {
                assert_eq!(meta.seq, seq);
                assert_eq!((meta.width, meta.height), (1280, 720));
                assert_eq!(buf[0], 0xCC);
            }
            other => panic!("expected frame from pure-RAM lazy attach, got {:?}", other),
        }

        writer.set_inactive();
        assert_eq!(reader.try_read_latest(seq, &mut buf), ShmReadOutcome::Inactive);
        drop(blank_section);
    }

    #[test]
    #[ignore = "stress test; run locally with `cargo test -p vcam-proto -- --ignored`"]
    fn shm_eight_reader_torn_buffer_preservation_and_res_storm() {
        let name = format!("VCamShmStorm8R_{}", std::process::id());
        let mut writer = ShmVideoWriter::create_or_open(&name).expect("create storm writer");

        // Prime initial frame so readers always attach cleanly
        let init_len = ShmPixelFormat::Nv12.expected_bytes(640, 480);
        let init_payload = vec![0x42u8; init_len];
        writer
            .write_frame(&init_payload, 640, 480, 60, 1, ShmPixelFormat::Nv12, 0, false, 1)
            .expect("prime frame");

        let stages: &[(u32, u32)] = &[
            (640, 480),
            (1920, 1080),
            (3840, 2160),
            (1080, 1920),
            (1280, 720),
        ];
        let done = Arc::new(AtomicU32::new(0));
        let ready = Arc::new(std::sync::Barrier::new(9));
        let total_reads = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let mut handles = Vec::new();
        for _ in 0..8 {
            let n = name.clone();
            let d = Arc::clone(&done);
            let r = Arc::clone(&ready);
            let tr = Arc::clone(&total_reads);
            handles.push(thread::spawn(move || {
                let reader = ShmVideoReader::open(&n).expect("open storm reader");
                r.wait();
                let mut buf = Vec::new();
                let mut last_seq = 0u64;
                let mut last_expected_len = 0usize;
                let mut last_tag = 0u8;
                let mut frames_ok = 0usize;
                while d.load(Ordering::Acquire) == 0 {
                    match reader.try_read_latest(last_seq, &mut buf) {
                        ShmReadOutcome::Frame(meta) => {
                            assert!(meta.seq > last_seq);
                            let expected = meta.format.expected_bytes(meta.width, meta.height);
                            assert_eq!(buf.len(), expected);
                            let tag = buf[0];
                            assert_eq!(buf[expected / 3], tag, "torn byte at 1/3");
                            assert_eq!(buf[expected / 2], tag, "torn byte at 1/2");
                            assert_eq!(buf[expected - 1], tag, "torn byte at end");
                            last_seq = meta.seq;
                            last_expected_len = expected;
                            last_tag = tag;
                            frames_ok += 1;
                            tr.fetch_add(1, Ordering::Relaxed);
                        }
                        ShmReadOutcome::Unchanged => {
                            // Verify S4 invariant: Unchanged MUST NEVER mutate or shrink caller's cached buf!
                            if last_expected_len > 0 {
                                assert_eq!(buf.len(), last_expected_len, "out_buf shrunk/mutated on Unchanged");
                                assert_eq!(buf[0], last_tag);
                                assert_eq!(buf[last_expected_len - 1], last_tag);
                            }
                            thread::yield_now();
                        }
                        ShmReadOutcome::Inactive => {
                            thread::yield_now();
                        }
                    }
                }
                frames_ok
            }));
        }

        // Pre-allocate payloads once so the writer hammers SHM at maximum speed (maximum seqlock contention)
        let payloads: Vec<(u32, u32, Vec<u8>)> = stages
            .iter()
            .enumerate()
            .map(|(i, &(w, h))| {
                let len = ShmPixelFormat::Nv12.expected_bytes(w, h);
                (w, h, vec![((i * 37 + 19) & 0xFF) as u8; len])
            })
            .collect();

        ready.wait();
        let deadline = std::time::Instant::now() + Duration::from_secs(10);
        let mut i = 0u64;
        while i < 180
            || (total_reads.load(Ordering::Relaxed) < 40 && std::time::Instant::now() < deadline)
        {
            let (w, h, ref frame) = payloads[(i as usize) % payloads.len()];
            writer
                .write_frame(frame, w, h, 120, 1, ShmPixelFormat::Nv12, 0, false, (i + 2) * 8_333_333)
                .expect("write storm frame");
            if i >= 180 {
                thread::sleep(Duration::from_millis(5));
            } else if i % 10 == 0 {
                thread::sleep(Duration::from_millis(2));
            }
            i += 1;
        }

        writer.set_inactive();
        done.store(1, Ordering::Release);
        let mut total_ok = 0usize;
        for h in handles {
            total_ok += h.join().expect("reader thread panicked");
        }
        drop(writer);
        let _ = unlink_shm(&name);
        assert!(total_ok >= 40, "expected >=40 tear-free reads across 8 readers, got {total_ok}");
    }

    #[cfg(unix)]
    #[test]
    fn shm_posix_undersized_segment_rejected_without_sigbus() {
        use std::ffi::CString;
        let name = format!("VCamTrunc_{}", std::process::id());
        let _ = unlink_shm(&name);
        let cname = CString::new(format!("/{name}")).unwrap();
        #[cfg_attr(target_os = "linux", link(name = "rt"))]
        extern "C" {
            fn shm_open(name: *const std::ffi::c_char, oflag: std::ffi::c_int, ...) -> std::ffi::c_int;
            fn close(fd: std::ffi::c_int) -> std::ffi::c_int;
        }
        #[cfg(target_os = "macos")]
        let oflag = 0x0200 | 0x0800 | 2;
        #[cfg(not(target_os = "macos"))]
        let oflag = 0x0040 | 0x0080 | 2;
        let fd = unsafe { shm_open(cname.as_ptr(), oflag, 0o600u32) };
        assert!(fd >= 0, "failed to create 0-byte test shm");
        unsafe { close(fd) };

        // Reader MUST cleanly return UnexpectedEof instead of mapping & triggering SIGBUS
        let err = ShmVideoReader::open(&name).err().expect("0-byte shm must be rejected");
        assert_eq!(err.kind(), io::ErrorKind::UnexpectedEof);

        // Writer reopening undersized segment expands it safely and lets reader attach
        let mut writer = ShmVideoWriter::create_or_open(&name).expect("writer expands undersized shm");
        let reader = ShmVideoReader::open(&name).expect("reader opens expanded shm");
        let payload = vec![0x3Cu8; ShmPixelFormat::Nv12.expected_bytes(320, 240)];
        let seq = writer
            .write_frame(&payload, 320, 240, 30, 1, ShmPixelFormat::Nv12, 0, false, 1234)
            .expect("write after expand");
        let mut out = Vec::new();
        match reader.try_read_latest(0, &mut out) {
            ShmReadOutcome::Frame(meta) => {
                assert_eq!(meta.seq, seq);
                assert_eq!(out[0], 0x3C);
            }
            other => panic!("expected frame after writer expansion, got {:?}", other),
        }
        drop(reader);
        drop(writer);
        let _ = unlink_shm(&name);
    }
}
