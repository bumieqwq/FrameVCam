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
use std::ptr::NonNull;
use std::sync::atomic::{fence, AtomicU32, AtomicU64, Ordering};
use std::time::{Duration, Instant};

pub const DEFAULT_SHM_NAME: &str = "VCamVideoShmV1";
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
    const PAGE_READWRITE: u32 = 0x04;
    const FILE_MAP_ALL_ACCESS: u32 = 0x000F_001F;
    const FILE_MAP_READ: u32 = 0x0004;

    #[link(name = "kernel32")]
    extern "system" {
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

    pub struct ShmMapping {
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
            let handle = unsafe {
                CreateFileMappingW(
                    INVALID_HANDLE_VALUE,
                    std::ptr::null(),
                    PAGE_READWRITE,
                    max_high,
                    max_low,
                    wide.as_ptr(),
                )
            };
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
            Ok(Self { handle, ptr, len })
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
            Ok(Self { handle, ptr, len })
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

    extern "C" {
        fn shm_open(name: *const c_char, oflag: c_int, ...) -> c_int;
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
        fn close(fd: c_int) -> c_int;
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
            let cname = to_posix_name(name)?;
            // Create exclusively first so ftruncate runs only once (macOS returns EINVAL on repeated ftruncate)
            let mut fd = unsafe { shm_open(cname.as_ptr(), O_CREAT | O_EXCL | O_RDWR, 0o600u32) };
            if fd >= 0 {
                if unsafe { ftruncate(fd, len as i64) } != 0 {
                    let err = io::Error::last_os_error();
                    unsafe {
                        close(fd);
                    }
                    return Err(err);
                }
            } else {
                let err = io::Error::last_os_error();
                if err.kind() != io::ErrorKind::AlreadyExists {
                    return Err(err);
                }
                fd = unsafe { shm_open(cname.as_ptr(), O_RDWR, 0u32) };
                if fd < 0 {
                    return Err(io::Error::last_os_error());
                }
            }
            let view = unsafe {
                mmap(
                    std::ptr::null_mut(),
                    len,
                    PROT_READ | PROT_WRITE,
                    MAP_SHARED,
                    fd,
                    0,
                )
            };
            unsafe {
                close(fd);
            }
            if view == MAP_FAILED || view.is_null() {
                return Err(io::Error::last_os_error());
            }
            Ok(Self {
                ptr: NonNull::new(view as *mut u8).unwrap(),
                len,
            })
        }

        pub fn open_readonly(name: &str, len: usize) -> io::Result<Self> {
            let cname = to_posix_name(name)?;
            let fd = unsafe { shm_open(cname.as_ptr(), O_RDONLY, 0u32) };
            if fd < 0 {
                return Err(io::Error::last_os_error());
            }
            let view = unsafe { mmap(std::ptr::null_mut(), len, PROT_READ, MAP_SHARED, fd, 0) };
            unsafe {
                close(fd);
            }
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

// ---------------------------------------------------------------------------
// Writer & Reader Public API
// ---------------------------------------------------------------------------
pub struct ShmVideoWriter {
    name: String,
    mapping: os_shm::ShmMapping,
    next_seq: u64,
    next_slot: usize,
}

impl ShmVideoWriter {
    pub fn create_or_open(name: &str) -> io::Result<Self> {
        let clean = if name.trim().is_empty() {
            DEFAULT_SHM_NAME
        } else {
            name.trim()
        };
        let mapping = os_shm::ShmMapping::create_or_open(clean, SHM_TOTAL_BYTES)?;
        let header = unsafe { &mut *(mapping.as_ptr() as *mut ShmHeader) };
        let existing_seq = if header.magic == SHM_MAGIC && header.version == SHM_VERSION {
            header.write_seq.load(Ordering::Acquire)
        } else {
            header.magic = SHM_MAGIC;
            header.version = SHM_VERSION;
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
            0
        };
        header.writer_pid.store(std::process::id(), Ordering::Release);

        Ok(Self {
            name: clean.to_string(),
            mapping,
            next_seq: existing_seq,
            next_slot: 0,
        })
    }

    pub fn name(&self) -> &str {
        &self.name
    }

    pub fn current_seq(&self) -> u64 {
        self.next_seq
    }

    pub fn is_active(&self) -> bool {
        let header = unsafe { &*(self.mapping.as_ptr() as *const ShmHeader) };
        header.state.load(Ordering::Acquire) == 1
    }

    /// Mark the channel inactive immediately (on disconnect/stop) so all readers clear/standby.
    pub fn set_inactive(&mut self) {
        let header = unsafe { &*(self.mapping.as_ptr() as *const ShmHeader) };
        header.state.store(0, Ordering::Release);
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

        let slot_idx = self.next_slot;
        self.next_slot = (self.next_slot + 1) % SHM_SLOT_COUNT;
        self.next_seq = self.next_seq.wrapping_add(1).max(1);
        let frame_seq = self.next_seq;

        let slot_base = unsafe { self.mapping.as_ptr().add(HEADER_SIZE + slot_idx * SLOT_STRIDE) };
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

        let header = unsafe { &*(self.mapping.as_ptr() as *const ShmHeader) };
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
}

impl ShmVideoReader {
    pub fn open(name: &str) -> io::Result<Self> {
        let clean = if name.trim().is_empty() {
            DEFAULT_SHM_NAME
        } else {
            name.trim()
        };
        let mapping = os_shm::ShmMapping::open_readonly(clean, SHM_TOTAL_BYTES)?;
        let header = unsafe { &*(mapping.as_ptr() as *const ShmHeader) };
        if header.magic != SHM_MAGIC || header.version != SHM_VERSION {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Invalid VCam SHM header magic/version",
            ));
        }
        Ok(Self {
            name: clean.to_string(),
            mapping,
        })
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

            if payload_len == 0 || payload_len > SHM_SLOT_CAPACITY || payload_len > self.mapping.len() {
                continue;
            }
            out_buf.resize(payload_len, 0);
            unsafe {
                std::ptr::copy_nonoverlapping(slot_data, out_buf.as_mut_ptr(), payload_len);
            }
            fence(Ordering::Acquire);
            let s2 = slot_hdr.slot_seq.load(Ordering::Acquire);
            if s1 == s2 {
                if frame_seq == last_seq {
                    return ShmReadOutcome::Unchanged;
                }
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
    fn shm_concurrent_multi_reader_stress_and_dynamic_res_switch() {
        let name = format!("VCamShmTestConc_{}", std::process::id());
        let mut writer = ShmVideoWriter::create_or_open(&name).expect("create writer");

        let stages: &[(u32, u32)] = &[(1280, 720), (1920, 1080), (3840, 2160), (1080, 1920)];
        let done = Arc::new(AtomicU32::new(0));

        let mut handles = Vec::new();
        for _ in 0..2 {
            let n = name.clone();
            let d = Arc::clone(&done);
            handles.push(thread::spawn(move || {
                let reader = ShmVideoReader::open(&n).expect("open reader");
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
                        }
                        ShmReadOutcome::Inactive | ShmReadOutcome::Unchanged => {}
                    }
                }
                frames_ok
            }));
        }

        for i in 0u64..40 {
            let (w, h) = stages[(i as usize / 10) % stages.len()];
            let len = ShmPixelFormat::Nv12.expected_bytes(w, h);
            let tag = ((i * 7 + 13) & 0xFF) as u8;
            let frame = vec![tag; len];
            writer
                .write_frame(&frame, w, h, 60, 1, ShmPixelFormat::Nv12, 0, false, i * 16_666_666)
                .expect("write frame");
            thread::sleep(Duration::from_millis(4));
        }

        writer.set_inactive();
        done.store(1, Ordering::Release);
        for h in handles {
            let cnt = h.join().expect("reader thread");
            assert!(cnt >= 5, "reader received too few frames: {}", cnt);
        }
    }
}
