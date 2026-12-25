//! Windows Standalone DirectShow Virtual Camera (`vcam_virtualcam64.dll` — "FrameVCam").
//!
//! Architecture modeled on OBS Studio's standalone `win-dshow/virtualcam-module` (GPL-2.0+ -> GPL-3.0),
//! implemented in pure Rust with zero `strmbase` bloat and zero conflict with `OBS Virtual Camera`.
//! Implements full DirectShow `DecideAllocator` (`CLSID_MemoryAllocator` fallback for Chromium/WebRTC),
//! `VFW_S_CANT_CUE` live-source state machine, `IReferenceClock` monotonic timestamps, and NV12/YUY2/I420/RGB24/RGB32.

#[cfg(windows)]
pub mod com_defs;
#[cfg(windows)]
mod standby_card;

#[cfg(not(windows))]
pub fn non_windows_stub() -> bool {
    true
}

#[cfg(windows)]
mod win_impl {
    use super::com_defs::*;
    use super::standby_card::SmpteStandbyCache;
    use std::ffi::{c_char, c_void, CStr};
    use std::sync::atomic::{AtomicBool, AtomicI32, AtomicI64, AtomicPtr, AtomicU32, Ordering};
    use std::sync::{Arc, Mutex, OnceLock};
    use std::thread::{self, JoinHandle};
    use std::time::{Duration, Instant};

    use vcam_proto::pixel::{
        nv12_to_rgb24_simd, transform_nv12_simd, CropSpec, OutputPixelFormat,
    };
    use vcam_proto::shm::{
        ShmFrameMeta, ShmPixelFormat, ShmReadOutcome, ShmVideoReader, DEFAULT_SHM_NAME,
        DEFAULT_VCAM_SHM_NAME,
    };

    static DLL_INSTANCE: AtomicPtr<c_void> = AtomicPtr::new(std::ptr::null_mut());
    static ACTIVE_OBJECTS: AtomicU32 = AtomicU32::new(0);
    static SERVER_LOCKS: AtomicU32 = AtomicU32::new(0);
    static SHM_CHANNEL_OVERRIDE: OnceLock<Mutex<String>> = OnceLock::new();

    #[inline]
    fn lock_unpoison<T>(m: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
        m.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn shm_channel_override() -> Option<String> {
        if let Some(m) = SHM_CHANNEL_OVERRIDE.get() {
            let s = lock_unpoison(m);
            if !s.is_empty() {
                return Some(s.clone());
            }
        }
        None
    }

    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    pub enum NegotiatedPixFmt {
        Nv12,
        Yuy2,
        I420,
        Rgb24,
        Rgb32,
    }

    impl NegotiatedPixFmt {
        fn subtype(self) -> GUID {
            match self {
                Self::Nv12 => MEDIASUBTYPE_NV12,
                Self::Yuy2 => MEDIASUBTYPE_YUY2,
                Self::I420 => MEDIASUBTYPE_I420,
                Self::Rgb24 => MEDIASUBTYPE_RGB24,
                Self::Rgb32 => MEDIASUBTYPE_RGB32,
            }
        }

        fn from_subtype(g: &GUID) -> Option<Self> {
            if *g == MEDIASUBTYPE_NV12 {
                Some(Self::Nv12)
            } else if *g == MEDIASUBTYPE_YUY2 {
                Some(Self::Yuy2)
            } else if *g == MEDIASUBTYPE_I420 {
                Some(Self::I420)
            } else if *g == MEDIASUBTYPE_RGB24 {
                Some(Self::Rgb24)
            } else if *g == MEDIASUBTYPE_RGB32 {
                Some(Self::Rgb32)
            } else {
                None
            }
        }

        fn is_rgb(self) -> bool {
            matches!(self, Self::Rgb24 | Self::Rgb32)
        }

        fn sample_size(self, w: u32, h: u32) -> usize {
            let wu = w as usize;
            let hu = h as usize;
            match self {
                Self::Nv12 | Self::I420 => wu * hu * 3 / 2,
                Self::Yuy2 => wu * hu * 2,
                Self::Rgb24 => wu * hu * 3,
                Self::Rgb32 => wu * hu * 4,
            }
        }
    }

    const ALL_FORMATS: &[NegotiatedPixFmt] = &[
        NegotiatedPixFmt::Nv12,
        NegotiatedPixFmt::Yuy2,
        NegotiatedPixFmt::I420,
        NegotiatedPixFmt::Rgb24,
        NegotiatedPixFmt::Rgb32,
    ];

    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    struct FormatPreset {
        width: u32,
        height: u32,
        fps: u32,
        fmt: NegotiatedPixFmt,
        top_down: bool,
    }

    const DEFAULT_FORMAT_PRESET: FormatPreset = FormatPreset {
        width: 1920,
        height: 1080,
        fps: 60,
        fmt: NegotiatedPixFmt::Nv12,
        top_down: false,
    };

    const STANDARD_RESOLUTIONS: &[(u32, u32, u32)] = &[
        (1920, 1080, 60),
        (1920, 1080, 30),
        (1280, 720, 60),
        (1280, 720, 30),
        (2560, 1440, 60),
        (3840, 2160, 60),
        (1080, 1920, 60),
        (720, 1280, 60),
        (848, 480, 30),
        (640, 480, 30),
    ];

    fn build_format_presets() -> Vec<FormatPreset> {
        let mut out = Vec::with_capacity(STANDARD_RESOLUTIONS.len() * ALL_FORMATS.len());
        for &fmt in ALL_FORMATS {
            for &(w, h, fps) in STANDARD_RESOLUTIONS {
                out.push(FormatPreset {
                    width: w,
                    height: h,
                    fps,
                    fmt,
                    top_down: false,
                });
            }
        }
        out
    }

    fn build_enum_presets(active: FormatPreset) -> Vec<FormatPreset> {
        let mut out = Vec::with_capacity(STANDARD_RESOLUTIONS.len() * ALL_FORMATS.len() + 1);
        out.push(active);
        for p in build_format_presets() {
            if p != active {
                out.push(p);
            }
        }
        out
    }

    fn parse_video_media_type(pmt: *const AM_MEDIA_TYPE) -> Option<FormatPreset> {
        if pmt.is_null() {
            return None;
        }
        let mt = unsafe { &*pmt };
        if mt.majortype != MEDIATYPE_VIDEO {
            return None;
        }
        let fmt = NegotiatedPixFmt::from_subtype(&mt.subtype)?;
        if mt.pbFormat.is_null() {
            return None;
        }
        let (avg_time, bmi) = if mt.formattype == FORMAT_VIDEOINFO {
            if (mt.cbFormat as usize) < std::mem::size_of::<VIDEOINFOHEADER>() {
                return None;
            }
            let vih = unsafe { &*(mt.pbFormat as *const VIDEOINFOHEADER) };
            (vih.AvgTimePerFrame, vih.bmiHeader)
        } else if mt.formattype == FORMAT_VIDEOINFO2 {
            if (mt.cbFormat as usize) < std::mem::size_of::<VIDEOINFOHEADER2>() {
                return None;
            }
            let vih2 = unsafe { &*(mt.pbFormat as *const VIDEOINFOHEADER2) };
            (vih2.AvgTimePerFrame, vih2.bmiHeader)
        } else {
            return None;
        };

        let w = bmi.biWidth;
        let raw_h = bmi.biHeight;
        let h = raw_h.abs();
        if w < 16 || h < 16 || w > 3840 || h > 3840 || (w % 2 != 0) || (h % 2 != 0) {
            return None;
        }
        let fps = if avg_time > 0 {
            ((10_000_000i64 / avg_time).clamp(1, 240)) as u32
        } else {
            60
        };
        let top_down = fmt.is_rgb() && raw_h < 0;
        Some(FormatPreset {
            width: w as u32,
            height: h as u32,
            fps,
            fmt,
            top_down,
        })
    }

    /// Resolve connection candidates strictly honoring explicit/partial `pmt` per DirectShow spec.
    /// Returns `Err(VFW_E_TYPE_NOT_ACCEPTED)` when a non-null `pmt` requests an unsupported type.
    fn resolve_connect_candidates(
        pmt: *const AM_MEDIA_TYPE,
        active: FormatPreset,
    ) -> Result<Vec<FormatPreset>, HRESULT> {
        if pmt.is_null() {
            return Ok(build_enum_presets(active));
        }
        let mt = unsafe { &*pmt };
        if mt.majortype != GUID_NULL && mt.majortype != MEDIATYPE_VIDEO {
            return Err(VFW_E_TYPE_NOT_ACCEPTED);
        }
        if mt.formattype != GUID_NULL {
            // Fully specified media type (or explicit format block)
            let parsed = parse_video_media_type(pmt).ok_or(VFW_E_TYPE_NOT_ACCEPTED)?;
            return Ok(vec![parsed]);
        }
        // Partial media type (formattype == GUID_NULL): filter by subtype if specified
        let wanted_fmt = if mt.subtype == GUID_NULL {
            None
        } else {
            Some(NegotiatedPixFmt::from_subtype(&mt.subtype).ok_or(VFW_E_TYPE_NOT_ACCEPTED)?)
        };
        let filtered: Vec<FormatPreset> = build_enum_presets(active)
            .into_iter()
            .filter(|c| wanted_fmt.map_or(true, |f| c.fmt == f))
            .collect();
        if filtered.is_empty() {
            Err(VFW_E_TYPE_NOT_ACCEPTED)
        } else {
            Ok(filtered)
        }
    }

    // -----------------------------------------------------------------------
    // Pixel Conversion Helpers (NV12 -> NV12 / YUY2 / I420 / BGR24 / BGRA32 + SMPTE Standby)
    // -----------------------------------------------------------------------
    fn fill_standby_frame(
        cache: &mut SmpteStandbyCache,
        dst: &mut [u8],
        w: usize,
        h: usize,
        fmt: NegotiatedPixFmt,
        top_down: bool,
    ) -> bool {
        let card = cache.next_frame_nv12(w, h);
        write_nv12_to_sample(card, w, h, dst, w, h, fmt, top_down)
    }

    fn nv12_to_yuy2(nv12: &[u8], w: usize, h: usize, dst: &mut [u8]) {
        let y_plane = &nv12[..w * h];
        let uv_plane = &nv12[w * h..w * h * 3 / 2];
        for row in 0..h {
            let y_row = &y_plane[row * w..(row + 1) * w];
            let uv_row = &uv_plane[(row / 2) * w..(row / 2 + 1) * w];
            let out_row = &mut dst[row * w * 2..(row + 1) * w * 2];
            for col in (0..w).step_by(2) {
                let o = col * 2;
                out_row[o] = y_row[col];
                out_row[o + 1] = uv_row[col];
                out_row[o + 2] = y_row[col + 1];
                out_row[o + 3] = uv_row[col + 1];
            }
        }
    }

    fn nv12_to_i420(nv12: &[u8], w: usize, h: usize, dst: &mut [u8]) {
        let y_len = w * h;
        let uv_plane_len = y_len / 4;
        dst[..y_len].copy_from_slice(&nv12[..y_len]);
        let src_uv = &nv12[y_len..y_len + y_len / 2];
        let (u_dst, v_dst) = dst[y_len..y_len + y_len / 2].split_at_mut(uv_plane_len);
        for (idx, pair) in src_uv.chunks_exact(2).enumerate() {
            u_dst[idx] = pair[0];
            v_dst[idx] = pair[1];
        }
    }

    fn write_nv12_to_sample(
        src_nv12: &[u8],
        src_w: usize,
        src_h: usize,
        dst: &mut [u8],
        dst_w: usize,
        dst_h: usize,
        dst_fmt: NegotiatedPixFmt,
        top_down: bool,
    ) -> bool {
        let need = dst_fmt.sample_size(dst_w as u32, dst_h as u32);
        if dst.len() < need || src_nv12.len() < src_w * src_h * 3 / 2 {
            return false;
        }
        let fitted: std::borrow::Cow<'_, [u8]> = if src_w == dst_w && src_h == dst_h {
            std::borrow::Cow::Borrowed(src_nv12)
        } else {
            let y = &src_nv12[..src_w * src_h];
            let uv = &src_nv12[src_w * src_h..src_w * src_h * 3 / 2];
            match transform_nv12_simd(
                y,
                uv,
                src_w,
                src_w,
                src_w,
                src_h,
                CropSpec {
                    x: 0.0,
                    y: 0.0,
                    w: 1.0,
                    h: 1.0,
                },
                0,
                false,
                true,
                dst_w,
                dst_h,
                OutputPixelFormat::Nv12,
            ) {
                Ok(v) => std::borrow::Cow::Owned(v),
                Err(_) => return false,
            }
        };

        match dst_fmt {
            NegotiatedPixFmt::Nv12 => {
                dst[..need].copy_from_slice(&fitted[..need]);
                true
            }
            NegotiatedPixFmt::Yuy2 => {
                nv12_to_yuy2(&fitted, dst_w, dst_h, &mut dst[..need]);
                true
            }
            NegotiatedPixFmt::I420 => {
                nv12_to_i420(&fitted, dst_w, dst_h, &mut dst[..need]);
                true
            }
            NegotiatedPixFmt::Rgb24 => {
                let y = &fitted[..dst_w * dst_h];
                let uv = &fitted[dst_w * dst_h..dst_w * dst_h * 3 / 2];
                let Ok(rgb) = nv12_to_rgb24_simd(y, uv, dst_w, dst_w, dst_w, dst_h) else {
                    return false;
                };
                // DirectShow RGB24: positive biHeight is bottom-up BGR24; negative biHeight is top-down BGR24
                let row_bytes = dst_w * 3;
                for row in 0..dst_h {
                    let src_idx = if top_down { row } else { dst_h - 1 - row };
                    let src_row = &rgb[src_idx * row_bytes..(src_idx + 1) * row_bytes];
                    let dst_row = &mut dst[row * row_bytes..(row + 1) * row_bytes];
                    for px in 0..dst_w {
                        let p = px * 3;
                        dst_row[p] = src_row[p + 2];
                        dst_row[p + 1] = src_row[p + 1];
                        dst_row[p + 2] = src_row[p];
                    }
                }
                true
            }
            NegotiatedPixFmt::Rgb32 => {
                let y = &fitted[..dst_w * dst_h];
                let uv = &fitted[dst_w * dst_h..dst_w * dst_h * 3 / 2];
                let Ok(rgb) = nv12_to_rgb24_simd(y, uv, dst_w, dst_w, dst_w, dst_h) else {
                    return false;
                };
                let src_row_bytes = dst_w * 3;
                let dst_row_bytes = dst_w * 4;
                for row in 0..dst_h {
                    let src_idx = if top_down { row } else { dst_h - 1 - row };
                    let src_row = &rgb[src_idx * src_row_bytes..(src_idx + 1) * src_row_bytes];
                    let dst_row = &mut dst[row * dst_row_bytes..(row + 1) * dst_row_bytes];
                    for px in 0..dst_w {
                        let sp = px * 3;
                        let dp = px * 4;
                        dst_row[dp] = src_row[sp + 2];
                        dst_row[dp + 1] = src_row[sp + 1];
                        dst_row[dp + 2] = src_row[sp];
                        dst_row[dp + 3] = 255;
                    }
                }
                true
            }
        }
    }

    struct ComThreadGuard(bool);
    impl ComThreadGuard {
        fn init_mta() -> Self {
            let hr = unsafe { CoInitializeEx(std::ptr::null_mut(), COINIT_MULTITHREADED) };
            Self(hr == S_OK || hr == S_FALSE)
        }
    }
    impl Drop for ComThreadGuard {
        fn drop(&mut self) {
            if self.0 {
                unsafe {
                    CoUninitialize();
                }
            }
        }
    }

    // -----------------------------------------------------------------------
    // Shared Filter & Pin State
    // -----------------------------------------------------------------------
    struct PinConnection {
        peer_pin: usize,      // *mut c_void (IPin*)
        mem_input_pin: usize, // *mut c_void (IMemInputPin*)
        allocator: usize,     // *mut c_void (IMemAllocator*)
    }

    struct VCamSharedState {
        state_lock: Mutex<()>,
        filter_state: AtomicI32,
        allocator_committed: AtomicBool,
        run_start_time: AtomicI64,
        run_instant: Mutex<Option<Instant>>,
        graph_ptr: Mutex<usize>,
        sync_clock: Mutex<usize>,
        filter_name: Mutex<String>,
        active_format: Mutex<FormatPreset>,
        connection: Mutex<Option<PinConnection>>,
        worker_stop: Arc<AtomicBool>,
        worker_handle: Mutex<Option<JoinHandle<()>>>,
        parent_filter_com: Mutex<usize>,
    }

    impl VCamSharedState {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                state_lock: Mutex::new(()),
                filter_state: AtomicI32::new(STATE_STOPPED),
                allocator_committed: AtomicBool::new(false),
                run_start_time: AtomicI64::new(0),
                run_instant: Mutex::new(None),
                graph_ptr: Mutex::new(0),
                sync_clock: Mutex::new(0),
                filter_name: Mutex::new(VCAM_FRIENDLY_NAME.to_string()),
                active_format: Mutex::new(DEFAULT_FORMAT_PRESET),
                connection: Mutex::new(None),
                worker_stop: Arc::new(AtomicBool::new(false)),
                worker_handle: Mutex::new(None),
                parent_filter_com: Mutex::new(0),
            })
        }

        fn commit_allocator_locked(&self) -> HRESULT {
            if self.allocator_committed.load(Ordering::Acquire) {
                return S_OK;
            }
            let alloc = {
                let guard = lock_unpoison(&self.connection);
                let Some(conn) = guard.as_ref() else {
                    return S_OK;
                };
                if conn.allocator == 0 {
                    return VFW_E_NOT_CONNECTED;
                }
                unsafe {
                    com_add_ref(conn.allocator as *mut c_void);
                }
                conn.allocator
            };
            let hr = unsafe {
                let alloc_ptr = alloc as *mut c_void;
                let vtbl = *(alloc_ptr as *const *const IMemAllocatorVtbl);
                let r = ((*vtbl).Commit)(alloc_ptr);
                com_release(alloc_ptr);
                r
            };
            if hr >= 0 {
                self.allocator_committed.store(true, Ordering::Release);
            }
            hr
        }

        fn decommit_allocator_locked(&self) {
            if !self.allocator_committed.swap(false, Ordering::AcqRel) {
                return;
            }
            let alloc = {
                let guard = lock_unpoison(&self.connection);
                match guard.as_ref() {
                    Some(conn) if conn.allocator != 0 => {
                        unsafe {
                            com_add_ref(conn.allocator as *mut c_void);
                        }
                        conn.allocator
                    }
                    _ => 0,
                }
            };
            if alloc != 0 {
                unsafe {
                    let alloc_ptr = alloc as *mut c_void;
                    let vtbl = *(alloc_ptr as *const *const IMemAllocatorVtbl);
                    ((*vtbl).Decommit)(alloc_ptr);
                    com_release(alloc_ptr);
                }
            }
        }

        fn compute_stream_time_100ns(&self) -> REFERENCE_TIME {
            // Acquire an owned COM reference under lock so concurrent SetSyncSource()
            // cannot release IReferenceClock while GetTime() is executing on the worker thread.
            let clk_owned: *mut c_void = {
                let g = lock_unpoison(&self.sync_clock);
                if *g != 0 {
                    let p = *g as *mut c_void;
                    unsafe {
                        com_add_ref(p);
                    }
                    p
                } else {
                    std::ptr::null_mut()
                }
            };
            if !clk_owned.is_null() {
                let res = unsafe {
                    let vtbl = *(clk_owned as *const *const IReferenceClockVtbl);
                    let mut now: REFERENCE_TIME = 0;
                    let hr = ((*vtbl).GetTime)(clk_owned, &mut now);
                    com_release(clk_owned);
                    if hr == S_OK { Some(now) } else { None }
                };
                if let Some(now) = res {
                    let start = self.run_start_time.load(Ordering::Acquire);
                    return now.saturating_sub(start).max(0);
                }
            }
            if let Some(inst) = *lock_unpoison(&self.run_instant) {
                (inst.elapsed().as_nanos() / 100) as REFERENCE_TIME
            } else {
                0
            }
        }

        fn pause_streaming(&self) -> HRESULT {
            let _lock = lock_unpoison(&self.state_lock);
            let cur = self.filter_state.load(Ordering::Acquire);
            if cur == STATE_STOPPED {
                let hr = self.commit_allocator_locked();
                if hr < 0 {
                    return hr;
                }
            }
            // On Running -> Paused, keep existing worker paused (no thread leak or duplicate spawn on resume)
            self.filter_state.store(STATE_PAUSED, Ordering::Release);
            S_OK
        }

        fn stop_streaming(&self) {
            let _lock = lock_unpoison(&self.state_lock);
            // CRITICAL DirectShow order:
            // 1) Signal stop & STATE_STOPPED
            // 2) Decommit allocator FIRST to immediately unblock any thread waiting in GetBuffer()
            // 3) Join worker thread cleanly (zero deadlock)
            self.worker_stop.store(true, Ordering::Release);
            self.filter_state.store(STATE_STOPPED, Ordering::Release);
            self.decommit_allocator_locked();
            if let Some(h) = lock_unpoison(&self.worker_handle).take() {
                let _ = h.join();
            }
            *lock_unpoison(&self.run_instant) = None;
        }

        fn start_streaming(self: &Arc<Self>, t_start: REFERENCE_TIME) -> HRESULT {
            let _lock = lock_unpoison(&self.state_lock);
            self.run_start_time.store(t_start, Ordering::Release);
            {
                let mut ri = lock_unpoison(&self.run_instant);
                if ri.is_none() {
                    *ri = Some(Instant::now());
                }
            }

            let cur = self.filter_state.load(Ordering::Acquire);
            if cur == STATE_RUNNING && lock_unpoison(&self.worker_handle).is_some() {
                return S_OK;
            }

            let (mem_in, alloc, fmt) = {
                let conn_guard = lock_unpoison(&self.connection);
                let Some(conn) = conn_guard.as_ref() else {
                    self.filter_state.store(STATE_RUNNING, Ordering::Release);
                    return S_OK;
                };
                if conn.mem_input_pin == 0 || conn.allocator == 0 {
                    return VFW_E_NOT_CONNECTED;
                }
                unsafe {
                    com_add_ref(conn.mem_input_pin as *mut c_void);
                    com_add_ref(conn.allocator as *mut c_void);
                }
                (conn.mem_input_pin, conn.allocator, *lock_unpoison(&self.active_format))
            };

            let commit_hr = self.commit_allocator_locked();
            if commit_hr < 0 {
                unsafe {
                    com_release(mem_in as *mut c_void);
                    com_release(alloc as *mut c_void);
                }
                return commit_hr;
            }

            self.filter_state.store(STATE_RUNNING, Ordering::Release);

            // If worker already exists (resuming from STATE_PAUSED), reuse it instead of spawning a duplicate
            if lock_unpoison(&self.worker_handle).is_some() {
                unsafe {
                    com_release(mem_in as *mut c_void);
                    com_release(alloc as *mut c_void);
                }
                return S_OK;
            }

            self.worker_stop.store(false, Ordering::Release);
            let stop = Arc::clone(&self.worker_stop);
            let shared = Arc::clone(self);
            let spawn_res = thread::Builder::new()
                .name("vcam-dshow-push".to_string())
                .spawn(move || {
                    let _com_guard = ComThreadGuard::init_mta();
                    let mem_in_ptr = mem_in as *mut c_void;
                    let alloc_ptr = alloc as *mut c_void;
                    let alloc_vtbl = unsafe { *(alloc_ptr as *const *const IMemAllocatorVtbl) };
                    let in_vtbl = unsafe { *(mem_in_ptr as *const *const IMemInputPinVtbl) };

                    let mut primary_reader: Option<ShmVideoReader> = None;
                    let mut fallback_reader: Option<ShmVideoReader> = None;
                    let mut using_fallback = false;
                    let mut last_seq = 0u64;
                    let mut shm_buf: Vec<u8> = Vec::new();
                    let mut last_valid_meta: Option<ShmFrameMeta> = None;
                    let mut last_valid_nv12: Vec<u8> = Vec::new();
                    let mut last_new_frame_ts = Instant::now();
                    let mut last_push_ts = Instant::now() - Duration::from_secs(1);
                    let frame_dur_100ns = (10_000_000i64 / (fmt.fps.max(1) as i64)).max(41_666);
                    let frame_interval = Duration::from_micros((frame_dur_100ns / 10).max(4_000) as u64);
                    let mut last_t_end: REFERENCE_TIME = 0;
                    let w = fmt.width as usize;
                    let h = fmt.height as usize;
                    let sample_bytes = fmt.fmt.sample_size(fmt.width, fmt.height);
                    let mut standby_cache = SmpteStandbyCache::new();

                    while !stop.load(Ordering::Acquire) {
                        if shared.filter_state.load(Ordering::Acquire) != STATE_RUNNING {
                            thread::sleep(Duration::from_millis(10));
                            continue;
                        }

                        // Select active SHM reader (override channel for tests, else dedicated VCam SHM with legacy fallback)
                        let active_reader: Option<&ShmVideoReader> =
                            if let Some(ov) = shm_channel_override() {
                                if primary_reader.as_ref().map(|r| r.name()) != Some(ov.as_str()) {
                                    primary_reader = ShmVideoReader::open(&ov).ok();
                                    last_seq = 0;
                                    last_valid_meta = None;
                                }
                                primary_reader.as_ref()
                            } else {
                                if primary_reader.is_none() {
                                    primary_reader = ShmVideoReader::open(DEFAULT_VCAM_SHM_NAME).ok();
                                }
                                if primary_reader.as_ref().map_or(false, |r| r.is_active()) {
                                    if using_fallback {
                                        using_fallback = false;
                                        last_seq = 0;
                                        last_valid_meta = None;
                                    }
                                    primary_reader.as_ref()
                                } else {
                                    if fallback_reader.is_none() {
                                        fallback_reader = ShmVideoReader::open(DEFAULT_SHM_NAME).ok();
                                    }
                                    if fallback_reader.as_ref().map_or(false, |r| r.is_active()) {
                                        if !using_fallback {
                                            using_fallback = true;
                                            last_seq = 0;
                                            last_valid_meta = None;
                                        }
                                        fallback_reader.as_ref()
                                    } else {
                                        if using_fallback {
                                            using_fallback = false;
                                            last_seq = 0;
                                        }
                                        primary_reader.as_ref().or(fallback_reader.as_ref())
                                    }
                                }
                            };

                        let outcome = if let Some(r) = active_reader {
                            r.wait_next_frame(last_seq, Duration::from_millis(25), &mut shm_buf)
                        } else {
                            thread::sleep(Duration::from_millis(25));
                            ShmReadOutcome::Inactive
                        };

                        if stop.load(Ordering::Acquire)
                            || shared.filter_state.load(Ordering::Acquire) != STATE_RUNNING
                        {
                            continue;
                        }

                        let mut push_active_frame = false;
                        match outcome {
                            ShmReadOutcome::Frame(meta) => {
                                last_seq = meta.seq;
                                last_new_frame_ts = Instant::now();
                                if meta.format == ShmPixelFormat::Nv12 {
                                    last_valid_nv12.clear();
                                    last_valid_nv12.extend_from_slice(&shm_buf);
                                    last_valid_meta = Some(meta);
                                    push_active_frame = true;
                                } else {
                                    last_valid_meta = None;
                                }
                            }
                            ShmReadOutcome::Inactive => {
                                last_seq = 0;
                                last_valid_meta = None;
                                if last_push_ts.elapsed() < Duration::from_millis(66) {
                                    continue;
                                }
                            }
                            ShmReadOutcome::Unchanged => {
                                if last_valid_meta.is_some() {
                                    // Detect crashed writer leaving state==1 stale in SHM
                                    if last_new_frame_ts.elapsed() >= Duration::from_millis(500)
                                        && active_reader.map_or(false, |r| !r.is_writer_alive())
                                    {
                                        last_valid_meta = None;
                                        last_seq = 0;
                                    } else if last_push_ts.elapsed() < frame_interval {
                                        continue;
                                    } else {
                                        push_active_frame = true;
                                    }
                                } else if last_push_ts.elapsed() < Duration::from_millis(66) {
                                    continue;
                                }
                            }
                        }

                        let mut sample_ptr: *mut c_void = std::ptr::null_mut();
                        let hr = unsafe {
                            ((*alloc_vtbl).GetBuffer)(
                                alloc_ptr,
                                &mut sample_ptr,
                                std::ptr::null_mut(),
                                std::ptr::null_mut(),
                                0,
                            )
                        };
                        if hr < 0 || sample_ptr.is_null() {
                            if stop.load(Ordering::Acquire) {
                                break;
                            }
                            thread::sleep(Duration::from_millis(5));
                            continue;
                        }

                        let mut should_break = false;
                        unsafe {
                            let s_vtbl = *(sample_ptr as *const *const IMediaSampleVtbl);
                            let mut dst_ptr: *mut u8 = std::ptr::null_mut();
                            let cap = ((*s_vtbl).GetSize)(sample_ptr) as usize;
                            if ((*s_vtbl).GetPointer)(sample_ptr, &mut dst_ptr) == S_OK
                                && !dst_ptr.is_null()
                                && cap >= sample_bytes
                            {
                                let dst_slice = std::slice::from_raw_parts_mut(dst_ptr, cap);
                                let wrote = if push_active_frame {
                                    if let Some(meta) = last_valid_meta {
                                        write_nv12_to_sample(
                                            &last_valid_nv12,
                                            meta.width as usize,
                                            meta.height as usize,
                                            dst_slice,
                                            w,
                                            h,
                                            fmt.fmt,
                                            fmt.top_down,
                                        )
                                    } else {
                                        fill_standby_frame(&mut standby_cache, dst_slice, w, h, fmt.fmt, fmt.top_down)
                                    }
                                } else {
                                    fill_standby_frame(&mut standby_cache, dst_slice, w, h, fmt.fmt, fmt.top_down)
                                };

                                if wrote {
                                    let raw_t = shared.compute_stream_time_100ns();
                                    let t_start = raw_t.max(last_t_end);
                                    let t_end = t_start + frame_dur_100ns;
                                    last_t_end = t_end;
                                    last_push_ts = Instant::now();

                                    ((*s_vtbl).SetActualDataLength)(sample_ptr, sample_bytes as LONG);
                                    ((*s_vtbl).SetSyncPoint)(sample_ptr, TRUE);
                                    ((*s_vtbl).SetTime)(sample_ptr, &t_start, &t_end);
                                    let recv_hr = ((*in_vtbl).Receive)(mem_in_ptr, sample_ptr);
                                    if recv_hr == S_FALSE || recv_hr == VFW_E_WRONG_STATE {
                                        // Transient flush/pause on downstream sink: sleep briefly instead of killing thread
                                        thread::sleep(Duration::from_millis(10));
                                    } else if recv_hr < 0 {
                                        should_break = true;
                                    }
                                }
                            }
                            com_release(sample_ptr);
                        }
                        if should_break {
                            break;
                        }
                    }

                    unsafe {
                        com_release(mem_in_ptr);
                        com_release(alloc_ptr);
                    }
                });

            match spawn_res {
                Ok(handle) => {
                    *lock_unpoison(&self.worker_handle) = Some(handle);
                    S_OK
                }
                Err(_) => {
                    self.filter_state.store(STATE_STOPPED, Ordering::Release);
                    unsafe {
                        com_release(mem_in as *mut c_void);
                        com_release(alloc as *mut c_void);
                    }
                    E_OUTOFMEMORY
                }
            }
        }
    }

    // -----------------------------------------------------------------------
    // COM Object: VCamPinCom (IPin + IAMStreamConfig + IKsPropertySet)
    // -----------------------------------------------------------------------
    #[repr(C)]
    struct VCamPinCom {
        pin_vtbl: *const IPinVtbl,
        stream_cfg_vtbl: *const IAMStreamConfigVtbl,
        ks_prop_vtbl: *const IKsPropertySetVtbl,
        ref_count: AtomicU32,
        shared: Arc<VCamSharedState>,
    }

    impl VCamPinCom {
        fn create(shared: Arc<VCamSharedState>) -> *mut Self {
            ACTIVE_OBJECTS.fetch_add(1, Ordering::AcqRel);
            Box::into_raw(Box::new(Self {
                pin_vtbl: &PIN_VTBL,
                stream_cfg_vtbl: &STREAM_CFG_VTBL,
                ks_prop_vtbl: &KS_PROP_VTBL,
                ref_count: AtomicU32::new(1),
                shared,
            }))
        }

        unsafe fn from_stream_cfg(this: *mut c_void) -> *mut Self {
            (this as *mut u8).sub(std::mem::offset_of!(Self, stream_cfg_vtbl)) as *mut Self
        }

        unsafe fn from_ks_prop(this: *mut c_void) -> *mut Self {
            (this as *mut u8).sub(std::mem::offset_of!(Self, ks_prop_vtbl)) as *mut Self
        }

        unsafe fn qi_impl(this: *mut Self, riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
            if ppv.is_null() || riid.is_null() {
                return E_POINTER;
            }
            let iid = *riid;
            if iid == IID_IUNKNOWN || iid == IID_IPIN {
                (*this).ref_count.fetch_add(1, Ordering::Relaxed);
                *ppv = this as *mut c_void;
                S_OK
            } else if iid == IID_IAMSTREAMCONFIG {
                (*this).ref_count.fetch_add(1, Ordering::Relaxed);
                *ppv = &mut (*this).stream_cfg_vtbl as *mut _ as *mut c_void;
                S_OK
            } else if iid == IID_IKSPROPERTYSET {
                (*this).ref_count.fetch_add(1, Ordering::Relaxed);
                *ppv = &mut (*this).ks_prop_vtbl as *mut _ as *mut c_void;
                S_OK
            } else {
                *ppv = std::ptr::null_mut();
                E_NOINTERFACE
            }
        }

        unsafe fn add_ref_impl(this: *mut Self) -> ULONG {
            (*this).ref_count.fetch_add(1, Ordering::Relaxed) + 1
        }

        unsafe fn release_impl(this: *mut Self) -> ULONG {
            let prev = (*this).ref_count.fetch_sub(1, Ordering::AcqRel);
            if prev == 1 {
                drop(Box::from_raw(this));
                ACTIVE_OBJECTS.fetch_sub(1, Ordering::AcqRel);
                0
            } else {
                prev - 1
            }
        }
    }

    // IPin callbacks
    unsafe extern "system" fn pin_qi(this: *mut c_void, riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
        VCamPinCom::qi_impl(this as *mut VCamPinCom, riid, ppv)
    }
    unsafe extern "system" fn pin_add_ref(this: *mut c_void) -> ULONG {
        VCamPinCom::add_ref_impl(this as *mut VCamPinCom)
    }
    unsafe extern "system" fn pin_release(this: *mut c_void) -> ULONG {
        VCamPinCom::release_impl(this as *mut VCamPinCom)
    }

    unsafe extern "system" fn pin_connect(
        this: *mut c_void,
        receive_pin: *mut c_void,
        pmt: *const AM_MEDIA_TYPE,
    ) -> HRESULT {
        if receive_pin.is_null() {
            return E_POINTER;
        }
        let pin = &*(this as *mut VCamPinCom);
        if lock_unpoison(&pin.shared.connection).is_some() {
            return VFW_E_ALREADY_CONNECTED;
        }

        let prev_fmt = *lock_unpoison(&pin.shared.active_format);
        let candidates = match resolve_connect_candidates(pmt, prev_fmt) {
            Ok(c) => c,
            Err(hr) => return hr,
        };

        let recv_vtbl = *(receive_pin as *const *const IPinVtbl);
        for cand in candidates {
            let mt = alloc_am_media_type_ex(
                cand.fmt.subtype(),
                cand.width as i32,
                cand.height as i32,
                cand.fps,
                cand.top_down,
            );
            if mt.is_null() {
                return E_OUTOFMEMORY;
            }
            *lock_unpoison(&pin.shared.active_format) = cand;
            let hr = ((*recv_vtbl).ReceiveConnection)(receive_pin, this, mt);
            free_am_media_type(mt);
            if hr == S_OK {
                // Full DirectShow CBaseOutputPin::DecideAllocator contract:
                // 1) QI IMemInputPin
                let mut mem_in: *mut c_void = std::ptr::null_mut();
                let qi_hr =
                    ((*recv_vtbl).base.QueryInterface)(receive_pin, &IID_IMEMINPUTPIN, &mut mem_in);
                if qi_hr != S_OK || mem_in.is_null() {
                    *lock_unpoison(&pin.shared.active_format) = prev_fmt;
                    ((*recv_vtbl).Disconnect)(receive_pin);
                    return VFW_E_NO_ACCEPTABLE_TYPES;
                }
                let in_vtbl = *(mem_in as *const *const IMemInputPinVtbl);

                // 2) Query downstream allocator requirements (E_NOTIMPL is valid and common)
                let mut down_req = ALLOCATOR_PROPERTIES::default();
                let _ = ((*in_vtbl).GetAllocatorRequirements)(mem_in, &mut down_req);

                // 3) Request downstream allocator; if VFW_E_NO_ALLOCATOR (Chromium/Electron/WebRTC!)
                //    or failure, instantiate standard CLSID_MemoryAllocator (or built-in fallback).
                let mut alloc: *mut c_void = std::ptr::null_mut();
                let ga_hr = ((*in_vtbl).GetAllocator)(mem_in, &mut alloc);
                if ga_hr < 0 || alloc.is_null() {
                    alloc = std::ptr::null_mut();
                    let ci_hr = CoCreateInstance(
                        &CLSID_MEMORY_ALLOCATOR,
                        std::ptr::null_mut(),
                        CLSCTX_INPROC_SERVER,
                        &IID_IMEMALLOCATOR,
                        &mut alloc,
                    );
                    if ci_hr < 0 || alloc.is_null() {
                        alloc = SimpleAllocatorCom::create() as *mut c_void;
                    }
                }

                // 4) Configure allocator properties honoring downstream requirements & sample size
                let need_bytes = cand.fmt.sample_size(cand.width, cand.height) as LONG;
                let req_props = ALLOCATOR_PROPERTIES {
                    cBuffers: down_req.cBuffers.max(3),
                    cbBuffer: down_req.cbBuffer.max(need_bytes),
                    cbAlign: down_req.cbAlign.max(1),
                    cbPrefix: down_req.cbPrefix.max(0),
                };
                let alloc_vtbl = *(alloc as *const *const IMemAllocatorVtbl);
                let mut actual_props = ALLOCATOR_PROPERTIES::default();
                let sp_hr = ((*alloc_vtbl).SetProperties)(alloc, &req_props, &mut actual_props);
                if sp_hr < 0 || actual_props.cbBuffer < need_bytes {
                    com_release(alloc);
                    com_release(mem_in);
                    *lock_unpoison(&pin.shared.active_format) = prev_fmt;
                    ((*recv_vtbl).Disconnect)(receive_pin);
                    return if sp_hr < 0 { sp_hr } else { E_FAIL };
                }

                // Provisionally record connection so re-entrant ConnectedTo/ConnectionMediaType
                // calls inside NotifyAllocator succeed cleanly, rolling back if NotifyAllocator fails.
                com_add_ref(receive_pin);
                *lock_unpoison(&pin.shared.connection) = Some(PinConnection {
                    peer_pin: receive_pin as usize,
                    mem_input_pin: mem_in as usize,
                    allocator: alloc as usize,
                });

                let na_hr = ((*in_vtbl).NotifyAllocator)(mem_in, alloc, FALSE);
                if na_hr < 0 {
                    let _ = lock_unpoison(&pin.shared.connection).take();
                    com_release(receive_pin);
                    com_release(alloc);
                    com_release(mem_in);
                    *lock_unpoison(&pin.shared.active_format) = prev_fmt;
                    ((*recv_vtbl).Disconnect)(receive_pin);
                    return na_hr;
                }
                return S_OK;
            }
        }
        *lock_unpoison(&pin.shared.active_format) = prev_fmt;
        VFW_E_NO_ACCEPTABLE_TYPES
    }

    unsafe extern "system" fn pin_receive_connection(
        _this: *mut c_void,
        _connector: *mut c_void,
        _pmt: *const AM_MEDIA_TYPE,
    ) -> HRESULT {
        E_NOTIMPL
    }

    unsafe extern "system" fn pin_disconnect(this: *mut c_void) -> HRESULT {
        let pin = &*(this as *mut VCamPinCom);
        if pin.shared.filter_state.load(Ordering::Acquire) != STATE_STOPPED {
            return VFW_E_NOT_STOPPED;
        }
        let conn = lock_unpoison(&pin.shared.connection).take();
        if let Some(c) = conn {
            if c.allocator != 0 {
                com_release(c.allocator as *mut c_void);
            }
            if c.mem_input_pin != 0 {
                com_release(c.mem_input_pin as *mut c_void);
            }
            if c.peer_pin != 0 {
                com_release(c.peer_pin as *mut c_void);
            }
            S_OK
        } else {
            S_FALSE
        }
    }

    unsafe extern "system" fn pin_connected_to(this: *mut c_void, pp_pin: *mut *mut c_void) -> HRESULT {
        if pp_pin.is_null() {
            return E_POINTER;
        }
        let pin = &*(this as *mut VCamPinCom);
        if let Some(c) = lock_unpoison(&pin.shared.connection).as_ref() {
            let p = c.peer_pin as *mut c_void;
            com_add_ref(p);
            *pp_pin = p;
            S_OK
        } else {
            *pp_pin = std::ptr::null_mut();
            VFW_E_NOT_CONNECTED
        }
    }

    unsafe extern "system" fn pin_connection_media_type(
        this: *mut c_void,
        pmt: *mut AM_MEDIA_TYPE,
    ) -> HRESULT {
        if pmt.is_null() {
            return E_POINTER;
        }
        let pin = &*(this as *mut VCamPinCom);
        if lock_unpoison(&pin.shared.connection).is_none() {
            return VFW_E_NOT_CONNECTED;
        }
        let fmt = *lock_unpoison(&pin.shared.active_format);
        let vih = CoTaskMemAlloc(std::mem::size_of::<VIDEOINFOHEADER>()) as *mut VIDEOINFOHEADER;
        if vih.is_null() {
            return E_OUTOFMEMORY;
        }
        fill_media_type_ex(
            pmt,
            vih,
            fmt.fmt.subtype(),
            fmt.width as i32,
            fmt.height as i32,
            fmt.fps,
            fmt.top_down,
        );
        S_OK
    }

    unsafe extern "system" fn pin_query_pin_info(this: *mut c_void, p_info: *mut PIN_INFO) -> HRESULT {
        if p_info.is_null() {
            return E_POINTER;
        }
        let pin = &*(this as *mut VCamPinCom);
        // Safely acquire parent filter only while ref_count > 0 (never resurrect a dying filter).
        let filter_ptr: *mut c_void = {
            let guard = lock_unpoison(&pin.shared.parent_filter_com);
            if *guard != 0 {
                let flt = *guard as *mut VCamFilterCom;
                if VCamFilterCom::try_add_ref_impl(flt) {
                    flt as *mut c_void
                } else {
                    std::ptr::null_mut()
                }
            } else {
                std::ptr::null_mut()
            }
        };
        let mut name_buf = [0u16; 128];
        let wide = to_wide("Capture");
        let n = wide.len().min(128);
        name_buf[..n].copy_from_slice(&wide[..n]);
        *p_info = PIN_INFO {
            pFilter: filter_ptr,
            dir: PINDIR_OUTPUT,
            achName: name_buf,
        };
        S_OK
    }

    unsafe extern "system" fn pin_query_direction(_this: *mut c_void, p_dir: *mut i32) -> HRESULT {
        if p_dir.is_null() {
            return E_POINTER;
        }
        *p_dir = PINDIR_OUTPUT;
        S_OK
    }

    unsafe extern "system" fn pin_query_id(_this: *mut c_void, id: *mut *mut u16) -> HRESULT {
        if id.is_null() {
            return E_POINTER;
        }
        *id = alloc_co_wide_str("Capture");
        if (*id).is_null() {
            E_OUTOFMEMORY
        } else {
            S_OK
        }
    }

    unsafe extern "system" fn pin_query_accept(_this: *mut c_void, pmt: *const AM_MEDIA_TYPE) -> HRESULT {
        if parse_video_media_type(pmt).is_some() {
            S_OK
        } else {
            S_FALSE
        }
    }

    unsafe extern "system" fn pin_enum_media_types(
        this: *mut c_void,
        pp_enum: *mut *mut c_void,
    ) -> HRESULT {
        if pp_enum.is_null() {
            return E_POINTER;
        }
        let pin = &*(this as *mut VCamPinCom);
        let active = *lock_unpoison(&pin.shared.active_format);
        *pp_enum = EnumMediaTypesCom::create(build_enum_presets(active), 0) as *mut c_void;
        S_OK
    }

    unsafe extern "system" fn pin_query_internal_connections(
        _this: *mut c_void,
        _ap_pin: *mut *mut c_void,
        _n_pin: *mut ULONG,
    ) -> HRESULT {
        E_NOTIMPL
    }
    unsafe extern "system" fn pin_end_of_stream(_this: *mut c_void) -> HRESULT {
        S_OK
    }
    unsafe extern "system" fn pin_begin_flush(_this: *mut c_void) -> HRESULT {
        S_OK
    }
    unsafe extern "system" fn pin_end_flush(_this: *mut c_void) -> HRESULT {
        S_OK
    }
    unsafe extern "system" fn pin_new_segment(
        _this: *mut c_void,
        _t_start: REFERENCE_TIME,
        _t_stop: REFERENCE_TIME,
        _d_rate: f64,
    ) -> HRESULT {
        S_OK
    }

    static PIN_VTBL: IPinVtbl = IPinVtbl {
        base: IUnknownVtbl {
            QueryInterface: pin_qi,
            AddRef: pin_add_ref,
            Release: pin_release,
        },
        Connect: pin_connect,
        ReceiveConnection: pin_receive_connection,
        Disconnect: pin_disconnect,
        ConnectedTo: pin_connected_to,
        ConnectionMediaType: pin_connection_media_type,
        QueryPinInfo: pin_query_pin_info,
        QueryDirection: pin_query_direction,
        QueryId: pin_query_id,
        QueryAccept: pin_query_accept,
        EnumMediaTypes: pin_enum_media_types,
        QueryInternalConnections: pin_query_internal_connections,
        EndOfStream: pin_end_of_stream,
        BeginFlush: pin_begin_flush,
        EndFlush: pin_end_flush,
        NewSegment: pin_new_segment,
    };

    // IAMStreamConfig callbacks
    unsafe extern "system" fn sc_qi(this: *mut c_void, riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
        VCamPinCom::qi_impl(VCamPinCom::from_stream_cfg(this), riid, ppv)
    }
    unsafe extern "system" fn sc_add_ref(this: *mut c_void) -> ULONG {
        VCamPinCom::add_ref_impl(VCamPinCom::from_stream_cfg(this))
    }
    unsafe extern "system" fn sc_release(this: *mut c_void) -> ULONG {
        VCamPinCom::release_impl(VCamPinCom::from_stream_cfg(this))
    }
    unsafe extern "system" fn sc_set_format(this: *mut c_void, pmt: *const AM_MEDIA_TYPE) -> HRESULT {
        let pin = &*VCamPinCom::from_stream_cfg(this);
        if pin.shared.filter_state.load(Ordering::Acquire) != STATE_STOPPED {
            return VFW_E_NOT_STOPPED;
        }
        if pmt.is_null() {
            *lock_unpoison(&pin.shared.active_format) = DEFAULT_FORMAT_PRESET;
            return S_OK;
        }
        let Some(parsed) = parse_video_media_type(pmt) else {
            return VFW_E_TYPE_NOT_ACCEPTED;
        };
        *lock_unpoison(&pin.shared.active_format) = parsed;
        S_OK
    }
    unsafe extern "system" fn sc_get_format(
        this: *mut c_void,
        ppmt: *mut *mut AM_MEDIA_TYPE,
    ) -> HRESULT {
        if ppmt.is_null() {
            return E_POINTER;
        }
        let pin = &*VCamPinCom::from_stream_cfg(this);
        let fmt = *lock_unpoison(&pin.shared.active_format);
        let mt = alloc_am_media_type_ex(
            fmt.fmt.subtype(),
            fmt.width as i32,
            fmt.height as i32,
            fmt.fps,
            fmt.top_down,
        );
        if mt.is_null() {
            return E_OUTOFMEMORY;
        }
        *ppmt = mt;
        S_OK
    }
    unsafe extern "system" fn sc_get_num_caps(
        _this: *mut c_void,
        pi_count: *mut i32,
        pi_size: *mut i32,
    ) -> HRESULT {
        if pi_count.is_null() || pi_size.is_null() {
            return E_POINTER;
        }
        *pi_count = (STANDARD_RESOLUTIONS.len() * ALL_FORMATS.len()) as i32;
        *pi_size = std::mem::size_of::<VIDEO_STREAM_CONFIG_CAPS>() as i32;
        S_OK
    }
    unsafe extern "system" fn sc_get_stream_caps(
        _this: *mut c_void,
        i_index: i32,
        ppmt: *mut *mut AM_MEDIA_TYPE,
        pscc: *mut u8,
    ) -> HRESULT {
        if ppmt.is_null() || pscc.is_null() {
            return E_POINTER;
        }
        let presets = build_format_presets();
        if i_index < 0 || (i_index as usize) >= presets.len() {
            return S_FALSE;
        }
        let p = presets[i_index as usize];
        let mt = alloc_am_media_type_ex(
            p.fmt.subtype(),
            p.width as i32,
            p.height as i32,
            p.fps,
            p.top_down,
        );
        if mt.is_null() {
            return E_OUTOFMEMORY;
        }
        *ppmt = mt;
        let sz = SIZE {
            cx: p.width as LONG,
            cy: p.height as LONG,
        };
        let caps = VIDEO_STREAM_CONFIG_CAPS {
            guid: FORMAT_VIDEOINFO,
            VideoStandard: 0,
            InputSize: sz,
            MinCroppingSize: sz,
            MaxCroppingSize: sz,
            CropGranularityX: 2,
            CropGranularityY: 2,
            CropAlignX: 2,
            CropAlignY: 2,
            MinOutputSize: SIZE { cx: 160, cy: 160 },
            MaxOutputSize: SIZE { cx: 3840, cy: 3840 },
            OutputGranularityX: 2,
            OutputGranularityY: 2,
            StretchTapsX: 0,
            StretchTapsY: 0,
            ShrinkTapsX: 0,
            ShrinkTapsY: 0,
            MinFrameInterval: 41_666,    // 240 FPS
            MaxFrameInterval: 1_000_000, // 10 FPS
            MinBitsPerSecond: 1_000_000,
            MaxBitsPerSecond: 2_000_000_000,
        };
        std::ptr::write_unaligned(pscc as *mut VIDEO_STREAM_CONFIG_CAPS, caps);
        S_OK
    }

    static STREAM_CFG_VTBL: IAMStreamConfigVtbl = IAMStreamConfigVtbl {
        base: IUnknownVtbl {
            QueryInterface: sc_qi,
            AddRef: sc_add_ref,
            Release: sc_release,
        },
        SetFormat: sc_set_format,
        GetFormat: sc_get_format,
        GetNumberOfCapabilities: sc_get_num_caps,
        GetStreamCaps: sc_get_stream_caps,
    };

    // IKsPropertySet callbacks (declares PIN_CATEGORY_CAPTURE)
    unsafe extern "system" fn ks_qi(this: *mut c_void, riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
        VCamPinCom::qi_impl(VCamPinCom::from_ks_prop(this), riid, ppv)
    }
    unsafe extern "system" fn ks_add_ref(this: *mut c_void) -> ULONG {
        VCamPinCom::add_ref_impl(VCamPinCom::from_ks_prop(this))
    }
    unsafe extern "system" fn ks_release(this: *mut c_void) -> ULONG {
        VCamPinCom::release_impl(VCamPinCom::from_ks_prop(this))
    }
    unsafe extern "system" fn ks_set(
        _this: *mut c_void,
        _guid: *const GUID,
        _id: DWORD,
        _inst: *mut c_void,
        _cb_inst: DWORD,
        _prop: *mut c_void,
        _cb_prop: DWORD,
    ) -> HRESULT {
        E_NOTIMPL
    }
    unsafe extern "system" fn ks_get(
        _this: *mut c_void,
        guid: *const GUID,
        prop_id: DWORD,
        _inst: *mut c_void,
        _cb_inst: DWORD,
        prop_data: *mut c_void,
        cb_prop_data: DWORD,
        pcb_returned: *mut DWORD,
    ) -> HRESULT {
        if guid.is_null() || pcb_returned.is_null() {
            return E_POINTER;
        }
        if *guid != AMPROPSETID_PIN {
            return E_PROP_SET_UNSUPPORTED;
        }
        if prop_id != AMPROPERTY_PIN_CATEGORY {
            return E_PROP_ID_UNSUPPORTED;
        }
        let sz = std::mem::size_of::<GUID>() as DWORD;
        *pcb_returned = sz;
        if prop_data.is_null() {
            return S_OK;
        }
        if cb_prop_data < sz {
            return E_INVALIDARG;
        }
        std::ptr::write_unaligned(prop_data as *mut GUID, PIN_CATEGORY_CAPTURE);
        S_OK
    }
    unsafe extern "system" fn ks_query_supported(
        _this: *mut c_void,
        guid: *const GUID,
        prop_id: DWORD,
        p_support: *mut DWORD,
    ) -> HRESULT {
        if guid.is_null() || p_support.is_null() {
            return E_POINTER;
        }
        if *guid != AMPROPSETID_PIN {
            return E_PROP_SET_UNSUPPORTED;
        }
        if prop_id != AMPROPERTY_PIN_CATEGORY {
            return E_PROP_ID_UNSUPPORTED;
        }
        *p_support = KSPROPERTY_SUPPORT_GET;
        S_OK
    }

    static KS_PROP_VTBL: IKsPropertySetVtbl = IKsPropertySetVtbl {
        base: IUnknownVtbl {
            QueryInterface: ks_qi,
            AddRef: ks_add_ref,
            Release: ks_release,
        },
        Set: ks_set,
        Get: ks_get,
        QuerySupported: ks_query_supported,
    };

    // -----------------------------------------------------------------------
    // COM Enumerators: EnumPinsCom & EnumMediaTypesCom
    // -----------------------------------------------------------------------
    #[repr(C)]
    struct EnumPinsCom {
        vtbl: *const IEnumPinsVtbl,
        ref_count: AtomicU32,
        pin: *mut VCamPinCom,
        index: AtomicU32,
    }

    impl EnumPinsCom {
        unsafe fn create(pin: *mut VCamPinCom, idx: u32) -> *mut Self {
            ACTIVE_OBJECTS.fetch_add(1, Ordering::AcqRel);
            VCamPinCom::add_ref_impl(pin);
            Box::into_raw(Box::new(Self {
                vtbl: &ENUM_PINS_VTBL,
                ref_count: AtomicU32::new(1),
                pin,
                index: AtomicU32::new(idx),
            }))
        }
    }

    unsafe extern "system" fn ep_qi(this: *mut c_void, riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
        if ppv.is_null() || riid.is_null() {
            return E_POINTER;
        }
        if *riid == IID_IUNKNOWN || *riid == IID_IENUMPINS {
            ep_add_ref(this);
            *ppv = this;
            S_OK
        } else {
            *ppv = std::ptr::null_mut();
            E_NOINTERFACE
        }
    }
    unsafe extern "system" fn ep_add_ref(this: *mut c_void) -> ULONG {
        (*(this as *mut EnumPinsCom)).ref_count.fetch_add(1, Ordering::Relaxed) + 1
    }
    unsafe extern "system" fn ep_release(this: *mut c_void) -> ULONG {
        let ep = this as *mut EnumPinsCom;
        let prev = (*ep).ref_count.fetch_sub(1, Ordering::AcqRel);
        if prev == 1 {
            VCamPinCom::release_impl((*ep).pin);
            drop(Box::from_raw(ep));
            ACTIVE_OBJECTS.fetch_sub(1, Ordering::AcqRel);
            0
        } else {
            prev - 1
        }
    }
    unsafe extern "system" fn ep_next(
        this: *mut c_void,
        c_pins: ULONG,
        pp_pins: *mut *mut c_void,
        pc_fetched: *mut ULONG,
    ) -> HRESULT {
        if pp_pins.is_null() {
            return E_POINTER;
        }
        let ep = &*(this as *mut EnumPinsCom);
        let mut fetched = 0u32;
        if c_pins > 0 && ep.index.swap(1, Ordering::AcqRel) == 0 {
            VCamPinCom::add_ref_impl(ep.pin);
            *pp_pins = ep.pin as *mut c_void;
            fetched = 1;
        }
        if !pc_fetched.is_null() {
            *pc_fetched = fetched;
        }
        if fetched == c_pins { S_OK } else { S_FALSE }
    }
    unsafe extern "system" fn ep_skip(this: *mut c_void, c_pins: ULONG) -> HRESULT {
        let ep = &*(this as *mut EnumPinsCom);
        let cur = ep.index.load(Ordering::Acquire);
        let next = cur.saturating_add(c_pins).min(1);
        ep.index.store(next, Ordering::Release);
        if cur + c_pins <= 1 { S_OK } else { S_FALSE }
    }
    unsafe extern "system" fn ep_reset(this: *mut c_void) -> HRESULT {
        (*(this as *mut EnumPinsCom)).index.store(0, Ordering::Release);
        S_OK
    }
    unsafe extern "system" fn ep_clone(this: *mut c_void, pp_enum: *mut *mut c_void) -> HRESULT {
        if pp_enum.is_null() {
            return E_POINTER;
        }
        let ep = &*(this as *mut EnumPinsCom);
        *pp_enum = EnumPinsCom::create(ep.pin, ep.index.load(Ordering::Acquire)) as *mut c_void;
        S_OK
    }

    static ENUM_PINS_VTBL: IEnumPinsVtbl = IEnumPinsVtbl {
        base: IUnknownVtbl {
            QueryInterface: ep_qi,
            AddRef: ep_add_ref,
            Release: ep_release,
        },
        Next: ep_next,
        Skip: ep_skip,
        Reset: ep_reset,
        Clone: ep_clone,
    };

    #[repr(C)]
    struct EnumMediaTypesCom {
        vtbl: *const IEnumMediaTypesVtbl,
        ref_count: AtomicU32,
        presets: Vec<FormatPreset>,
        index: AtomicU32,
    }

    impl EnumMediaTypesCom {
        fn create(presets: Vec<FormatPreset>, idx: u32) -> *mut Self {
            ACTIVE_OBJECTS.fetch_add(1, Ordering::AcqRel);
            Box::into_raw(Box::new(Self {
                vtbl: &ENUM_MT_VTBL,
                ref_count: AtomicU32::new(1),
                presets,
                index: AtomicU32::new(idx),
            }))
        }
    }

    unsafe extern "system" fn emt_qi(this: *mut c_void, riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
        if ppv.is_null() || riid.is_null() {
            return E_POINTER;
        }
        if *riid == IID_IUNKNOWN || *riid == IID_IENUMMEDIATYPES {
            emt_add_ref(this);
            *ppv = this;
            S_OK
        } else {
            *ppv = std::ptr::null_mut();
            E_NOINTERFACE
        }
    }
    unsafe extern "system" fn emt_add_ref(this: *mut c_void) -> ULONG {
        (*(this as *mut EnumMediaTypesCom)).ref_count.fetch_add(1, Ordering::Relaxed) + 1
    }
    unsafe extern "system" fn emt_release(this: *mut c_void) -> ULONG {
        let e = this as *mut EnumMediaTypesCom;
        let prev = (*e).ref_count.fetch_sub(1, Ordering::AcqRel);
        if prev == 1 {
            drop(Box::from_raw(e));
            ACTIVE_OBJECTS.fetch_sub(1, Ordering::AcqRel);
            0
        } else {
            prev - 1
        }
    }
    unsafe extern "system" fn emt_next(
        this: *mut c_void,
        c_mt: ULONG,
        pp_mt: *mut *mut AM_MEDIA_TYPE,
        pc_fetched: *mut ULONG,
    ) -> HRESULT {
        if pp_mt.is_null() {
            return E_POINTER;
        }
        let e = &*(this as *mut EnumMediaTypesCom);
        let mut fetched = 0u32;
        while fetched < c_mt {
            let idx = e.index.load(Ordering::Acquire) as usize;
            if idx >= e.presets.len() {
                break;
            }
            e.index.store((idx + 1) as u32, Ordering::Release);
            let p = e.presets[idx];
            let mt = alloc_am_media_type_ex(
                p.fmt.subtype(),
                p.width as i32,
                p.height as i32,
                p.fps,
                p.top_down,
            );
            if mt.is_null() {
                return E_OUTOFMEMORY;
            }
            *pp_mt.add(fetched as usize) = mt;
            fetched += 1;
        }
        if !pc_fetched.is_null() {
            *pc_fetched = fetched;
        }
        if fetched == c_mt { S_OK } else { S_FALSE }
    }
    unsafe extern "system" fn emt_skip(this: *mut c_void, c_mt: ULONG) -> HRESULT {
        let e = &*(this as *mut EnumMediaTypesCom);
        let cur = e.index.load(Ordering::Acquire);
        let max_n = e.presets.len() as u32;
        e.index.store(cur.saturating_add(c_mt).min(max_n), Ordering::Release);
        if cur + c_mt <= max_n { S_OK } else { S_FALSE }
    }
    unsafe extern "system" fn emt_reset(this: *mut c_void) -> HRESULT {
        (*(this as *mut EnumMediaTypesCom)).index.store(0, Ordering::Release);
        S_OK
    }
    unsafe extern "system" fn emt_clone(this: *mut c_void, pp_enum: *mut *mut c_void) -> HRESULT {
        if pp_enum.is_null() {
            return E_POINTER;
        }
        let e = &*(this as *mut EnumMediaTypesCom);
        *pp_enum = EnumMediaTypesCom::create(e.presets.clone(), e.index.load(Ordering::Acquire)) as *mut c_void;
        S_OK
    }

    static ENUM_MT_VTBL: IEnumMediaTypesVtbl = IEnumMediaTypesVtbl {
        base: IUnknownVtbl {
            QueryInterface: emt_qi,
            AddRef: emt_add_ref,
            Release: emt_release,
        },
        Next: emt_next,
        Skip: emt_skip,
        Reset: emt_reset,
        Clone: emt_clone,
    };

    // -----------------------------------------------------------------------
    // COM Object: VCamFilterCom (IBaseFilter + IAMFilterMiscFlags)
    // -----------------------------------------------------------------------
    #[repr(C)]
    struct VCamFilterCom {
        filter_vtbl: *const IBaseFilterVtbl,
        misc_vtbl: *const IAMFilterMiscFlagsVtbl,
        ref_count: AtomicU32,
        shared: Arc<VCamSharedState>,
        pin: *mut VCamPinCom,
    }

    impl VCamFilterCom {
        fn create() -> *mut Self {
            ACTIVE_OBJECTS.fetch_add(1, Ordering::AcqRel);
            let shared = VCamSharedState::new();
            let pin = VCamPinCom::create(Arc::clone(&shared));
            let raw = Box::into_raw(Box::new(Self {
                filter_vtbl: &FILTER_VTBL,
                misc_vtbl: &MISC_VTBL,
                ref_count: AtomicU32::new(1),
                shared: Arc::clone(&shared),
                pin,
            }));
            *lock_unpoison(&shared.parent_filter_com) = raw as usize;
            raw
        }

        unsafe fn from_misc(this: *mut c_void) -> *mut Self {
            (this as *mut u8).sub(std::mem::offset_of!(Self, misc_vtbl)) as *mut Self
        }

        unsafe fn try_add_ref_impl(this: *mut Self) -> bool {
            let mut cur = (*this).ref_count.load(Ordering::Acquire);
            while cur > 0 {
                match (*this).ref_count.compare_exchange_weak(
                    cur,
                    cur + 1,
                    Ordering::AcqRel,
                    Ordering::Acquire,
                ) {
                    Ok(_) => return true,
                    Err(actual) => cur = actual,
                }
            }
            false
        }

        unsafe fn qi_impl(this: *mut Self, riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
            if ppv.is_null() || riid.is_null() {
                return E_POINTER;
            }
            let iid = *riid;
            if iid == IID_IUNKNOWN || iid == IID_IPERSIST || iid == IID_IMEDIAFILTER || iid == IID_IBASEFILTER {
                (*this).ref_count.fetch_add(1, Ordering::Relaxed);
                *ppv = this as *mut c_void;
                S_OK
            } else if iid == IID_IAMFILTERMISCFLAGS {
                (*this).ref_count.fetch_add(1, Ordering::Relaxed);
                *ppv = &mut (*this).misc_vtbl as *mut _ as *mut c_void;
                S_OK
            } else {
                *ppv = std::ptr::null_mut();
                E_NOINTERFACE
            }
        }

        unsafe fn add_ref_impl(this: *mut Self) -> ULONG {
            (*this).ref_count.fetch_add(1, Ordering::Relaxed) + 1
        }

        unsafe fn release_impl(this: *mut Self) -> ULONG {
            let prev = (*this).ref_count.fetch_sub(1, Ordering::AcqRel);
            if prev == 1 {
                let boxed = Box::from_raw(this);
                // Detach weak back-pointer immediately under lock so concurrent QueryPinInfo
                // observes null before teardown begins.
                *lock_unpoison(&boxed.shared.parent_filter_com) = 0;
                boxed.shared.stop_streaming();
                let _ = pin_disconnect(boxed.pin as *mut c_void);
                VCamPinCom::release_impl(boxed.pin);
                let old_clk = {
                    let mut g = lock_unpoison(&boxed.shared.sync_clock);
                    std::mem::replace(&mut *g, 0)
                };
                if old_clk != 0 {
                    com_release(old_clk as *mut c_void);
                }
                drop(boxed);
                ACTIVE_OBJECTS.fetch_sub(1, Ordering::AcqRel);
                0
            } else {
                prev - 1
            }
        }
    }

    unsafe extern "system" fn flt_qi(this: *mut c_void, riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
        VCamFilterCom::qi_impl(this as *mut VCamFilterCom, riid, ppv)
    }
    unsafe extern "system" fn flt_add_ref(this: *mut c_void) -> ULONG {
        VCamFilterCom::add_ref_impl(this as *mut VCamFilterCom)
    }
    unsafe extern "system" fn flt_release(this: *mut c_void) -> ULONG {
        VCamFilterCom::release_impl(this as *mut VCamFilterCom)
    }
    unsafe extern "system" fn flt_get_class_id(_this: *mut c_void, p_clsid: *mut GUID) -> HRESULT {
        if p_clsid.is_null() {
            return E_POINTER;
        }
        *p_clsid = CLSID_VCAM_VIRTUAL_CAMERA;
        S_OK
    }
    unsafe extern "system" fn flt_stop(this: *mut c_void) -> HRESULT {
        let f = &*(this as *mut VCamFilterCom);
        f.shared.stop_streaming();
        S_OK
    }
    unsafe extern "system" fn flt_pause(this: *mut c_void) -> HRESULT {
        let f = &*(this as *mut VCamFilterCom);
        f.shared.pause_streaming()
    }
    unsafe extern "system" fn flt_run(this: *mut c_void, t_start: REFERENCE_TIME) -> HRESULT {
        let f = &*(this as *mut VCamFilterCom);
        f.shared.start_streaming(t_start)
    }
    unsafe extern "system" fn flt_get_state(
        this: *mut c_void,
        _dw_ms: DWORD,
        p_state: *mut i32,
    ) -> HRESULT {
        if p_state.is_null() {
            return E_POINTER;
        }
        let f = &*(this as *mut VCamFilterCom);
        let st = f.shared.filter_state.load(Ordering::Acquire);
        *p_state = st;
        // Per DirectShow Live Source spec: live capture filters cannot cue preroll frames while paused.
        if st == STATE_PAUSED {
            VFW_S_CANT_CUE
        } else {
            S_OK
        }
    }
    unsafe extern "system" fn flt_set_sync_source(this: *mut c_void, p_clock: *mut c_void) -> HRESULT {
        let f = &*(this as *mut VCamFilterCom);
        if !p_clock.is_null() {
            com_add_ref(p_clock);
        }
        let old = {
            let mut g = lock_unpoison(&f.shared.sync_clock);
            std::mem::replace(&mut *g, p_clock as usize)
        };
        if old != 0 {
            com_release(old as *mut c_void);
        }
        S_OK
    }
    unsafe extern "system" fn flt_get_sync_source(
        this: *mut c_void,
        pp_clock: *mut *mut c_void,
    ) -> HRESULT {
        if pp_clock.is_null() {
            return E_POINTER;
        }
        let f = &*(this as *mut VCamFilterCom);
        let clk: *mut c_void = {
            let g = lock_unpoison(&f.shared.sync_clock);
            if *g != 0 {
                let p = *g as *mut c_void;
                com_add_ref(p);
                p
            } else {
                std::ptr::null_mut()
            }
        };
        *pp_clock = clk;
        S_OK
    }
    unsafe extern "system" fn flt_enum_pins(this: *mut c_void, pp_enum: *mut *mut c_void) -> HRESULT {
        if pp_enum.is_null() {
            return E_POINTER;
        }
        let f = &*(this as *mut VCamFilterCom);
        *pp_enum = EnumPinsCom::create(f.pin, 0) as *mut c_void;
        S_OK
    }
    unsafe extern "system" fn flt_find_pin(
        this: *mut c_void,
        id: *const u16,
        pp_pin: *mut *mut c_void,
    ) -> HRESULT {
        if pp_pin.is_null() || id.is_null() {
            return E_POINTER;
        }
        let f = &*(this as *mut VCamFilterCom);
        let mut len = 0usize;
        while *id.add(len) != 0 && len < 64 {
            len += 1;
        }
        let s = String::from_utf16_lossy(std::slice::from_raw_parts(id, len));
        if s.eq_ignore_ascii_case("Capture") {
            VCamPinCom::add_ref_impl(f.pin);
            *pp_pin = f.pin as *mut c_void;
            S_OK
        } else {
            *pp_pin = std::ptr::null_mut();
            VFW_E_NOT_FOUND
        }
    }
    unsafe extern "system" fn flt_query_filter_info(
        this: *mut c_void,
        p_info: *mut FILTER_INFO,
    ) -> HRESULT {
        if p_info.is_null() {
            return E_POINTER;
        }
        let f = &*(this as *mut VCamFilterCom);
        let name = lock_unpoison(&f.shared.filter_name).clone();
        let wide = to_wide(&name);
        let mut buf = [0u16; 128];
        let n = wide.len().min(128);
        buf[..n].copy_from_slice(&wide[..n]);
        let g: *mut c_void = {
            let guard = lock_unpoison(&f.shared.graph_ptr);
            if *guard != 0 {
                let p = *guard as *mut c_void;
                com_add_ref(p);
                p
            } else {
                std::ptr::null_mut()
            }
        };
        *p_info = FILTER_INFO {
            achName: buf,
            pGraph: g,
        };
        S_OK
    }
    unsafe extern "system" fn flt_join_filter_graph(
        this: *mut c_void,
        p_graph: *mut c_void,
        p_name: *const u16,
    ) -> HRESULT {
        let f = &*(this as *mut VCamFilterCom);
        // Weak reference to graph per DirectShow spec (do NOT AddRef)
        *lock_unpoison(&f.shared.graph_ptr) = p_graph as usize;
        if !p_name.is_null() {
            let mut len = 0usize;
            while *p_name.add(len) != 0 && len < 127 {
                len += 1;
            }
            let s = String::from_utf16_lossy(std::slice::from_raw_parts(p_name, len));
            *lock_unpoison(&f.shared.filter_name) = s;
        }
        S_OK
    }
    unsafe extern "system" fn flt_query_vendor_info(
        _this: *mut c_void,
        pp_vendor: *mut *mut u16,
    ) -> HRESULT {
        if pp_vendor.is_null() {
            return E_POINTER;
        }
        *pp_vendor = alloc_co_wide_str("FrameVCam");
        S_OK
    }

    static FILTER_VTBL: IBaseFilterVtbl = IBaseFilterVtbl {
        base: IUnknownVtbl {
            QueryInterface: flt_qi,
            AddRef: flt_add_ref,
            Release: flt_release,
        },
        GetClassID: flt_get_class_id,
        Stop: flt_stop,
        Pause: flt_pause,
        Run: flt_run,
        GetState: flt_get_state,
        SetSyncSource: flt_set_sync_source,
        GetSyncSource: flt_get_sync_source,
        EnumPins: flt_enum_pins,
        FindPin: flt_find_pin,
        QueryFilterInfo: flt_query_filter_info,
        JoinFilterGraph: flt_join_filter_graph,
        QueryVendorInfo: flt_query_vendor_info,
    };

    unsafe extern "system" fn misc_qi(this: *mut c_void, riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
        VCamFilterCom::qi_impl(VCamFilterCom::from_misc(this), riid, ppv)
    }
    unsafe extern "system" fn misc_add_ref(this: *mut c_void) -> ULONG {
        VCamFilterCom::add_ref_impl(VCamFilterCom::from_misc(this))
    }
    unsafe extern "system" fn misc_release(this: *mut c_void) -> ULONG {
        VCamFilterCom::release_impl(VCamFilterCom::from_misc(this))
    }
    unsafe extern "system" fn misc_get_flags(_this: *mut c_void) -> ULONG {
        AM_FILTER_MISC_FLAGS_IS_SOURCE
    }

    static MISC_VTBL: IAMFilterMiscFlagsVtbl = IAMFilterMiscFlagsVtbl {
        base: IUnknownVtbl {
            QueryInterface: misc_qi,
            AddRef: misc_add_ref,
            Release: misc_release,
        },
        GetMiscFlags: misc_get_flags,
    };

    // -----------------------------------------------------------------------
    // COM ClassFactory
    // -----------------------------------------------------------------------
    #[repr(C)]
    struct ClassFactoryCom {
        vtbl: *const IClassFactoryVtbl,
        ref_count: AtomicU32,
    }

    impl ClassFactoryCom {
        fn create() -> *mut Self {
            ACTIVE_OBJECTS.fetch_add(1, Ordering::AcqRel);
            Box::into_raw(Box::new(Self {
                vtbl: &CF_VTBL,
                ref_count: AtomicU32::new(1),
            }))
        }
    }

    unsafe extern "system" fn cf_qi(this: *mut c_void, riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
        if ppv.is_null() || riid.is_null() {
            return E_POINTER;
        }
        if *riid == IID_IUNKNOWN || *riid == IID_ICLASSFACTORY {
            cf_add_ref(this);
            *ppv = this;
            S_OK
        } else {
            *ppv = std::ptr::null_mut();
            E_NOINTERFACE
        }
    }
    unsafe extern "system" fn cf_add_ref(this: *mut c_void) -> ULONG {
        (*(this as *mut ClassFactoryCom)).ref_count.fetch_add(1, Ordering::Relaxed) + 1
    }
    unsafe extern "system" fn cf_release(this: *mut c_void) -> ULONG {
        let cf = this as *mut ClassFactoryCom;
        let prev = (*cf).ref_count.fetch_sub(1, Ordering::AcqRel);
        if prev == 1 {
            drop(Box::from_raw(cf));
            ACTIVE_OBJECTS.fetch_sub(1, Ordering::AcqRel);
            0
        } else {
            prev - 1
        }
    }
    unsafe extern "system" fn cf_create_instance(
        _this: *mut c_void,
        p_unk_outer: *mut c_void,
        riid: *const GUID,
        ppv: *mut *mut c_void,
    ) -> HRESULT {
        if ppv.is_null() || riid.is_null() {
            return E_POINTER;
        }
        if !p_unk_outer.is_null() {
            *ppv = std::ptr::null_mut();
            return CLASS_E_NOAGGREGATION;
        }
        let filter = VCamFilterCom::create();
        let hr = VCamFilterCom::qi_impl(filter, riid, ppv);
        VCamFilterCom::release_impl(filter);
        hr
    }
    unsafe extern "system" fn cf_lock_server(_this: *mut c_void, f_lock: BOOL) -> HRESULT {
        if f_lock != 0 {
            SERVER_LOCKS.fetch_add(1, Ordering::AcqRel);
        } else {
            SERVER_LOCKS.fetch_sub(1, Ordering::AcqRel);
        }
        S_OK
    }

    static CF_VTBL: IClassFactoryVtbl = IClassFactoryVtbl {
        base: IUnknownVtbl {
            QueryInterface: cf_qi,
            AddRef: cf_add_ref,
            Release: cf_release,
        },
        CreateInstance: cf_create_instance,
        LockServer: cf_lock_server,
    };

    // -----------------------------------------------------------------------
    // Standard Windows DLL Exports
    // -----------------------------------------------------------------------
    #[no_mangle]
    pub unsafe extern "system" fn DllMain(
        hinst: HINSTANCE,
        reason: DWORD,
        _reserved: *mut c_void,
    ) -> BOOL {
        if reason == 1 {
            // DLL_PROCESS_ATTACH
            DLL_INSTANCE.store(hinst, Ordering::Release);
        }
        TRUE
    }

    #[no_mangle]
    pub unsafe extern "system" fn DllCanUnloadNow() -> HRESULT {
        if ACTIVE_OBJECTS.load(Ordering::Acquire) == 0 && SERVER_LOCKS.load(Ordering::Acquire) == 0 {
            S_OK
        } else {
            S_FALSE
        }
    }

    #[no_mangle]
    pub unsafe extern "system" fn DllGetClassObject(
        rclsid: *const GUID,
        riid: *const GUID,
        ppv: *mut *mut c_void,
    ) -> HRESULT {
        if rclsid.is_null() || riid.is_null() || ppv.is_null() {
            return E_POINTER;
        }
        if *rclsid != CLSID_VCAM_VIRTUAL_CAMERA {
            *ppv = std::ptr::null_mut();
            return CLASS_E_CLASSNOTAVAILABLE;
        }
        let cf = ClassFactoryCom::create();
        let hr = cf_qi(cf as *mut c_void, riid, ppv);
        cf_release(cf as *mut c_void);
        hr
    }

    fn write_reg_sz(subkey: &str, value_name: Option<&str>, data: &str) -> Result<(), HRESULT> {
        let sk_w = to_wide(subkey);
        let mut hkey: HKEY = std::ptr::null_mut();
        let rc = unsafe {
            RegCreateKeyExW(
                HKEY_LOCAL_MACHINE,
                sk_w.as_ptr(),
                0,
                std::ptr::null(),
                REG_OPTION_NON_VOLATILE,
                KEY_WRITE,
                std::ptr::null(),
                &mut hkey,
                std::ptr::null_mut(),
            )
        };
        if rc != 0 {
            return Err(E_FAIL);
        }
        let val_w = value_name.map(to_wide);
        let data_w = to_wide(data);
        let rc2 = unsafe {
            RegSetValueExW(
                hkey,
                val_w.as_ref().map(|v| v.as_ptr()).unwrap_or(std::ptr::null()),
                0,
                REG_SZ,
                data_w.as_ptr() as *const u8,
                (data_w.len() * std::mem::size_of::<u16>()) as DWORD,
            )
        };
        unsafe {
            RegCloseKey(hkey);
        }
        if rc2 != 0 {
            Err(E_FAIL)
        } else {
            Ok(())
        }
    }

    #[no_mangle]
    pub unsafe extern "system" fn DllRegisterServer() -> HRESULT {
        let mut path_buf = [0u16; 1024];
        let hinst = DLL_INSTANCE.load(Ordering::Acquire);
        let len = GetModuleFileNameW(hinst, path_buf.as_mut_ptr(), path_buf.len() as DWORD) as usize;
        if len == 0 {
            return E_FAIL;
        }
        let dll_path = String::from_utf16_lossy(&path_buf[..len]);

        let clsid_key = format!("SOFTWARE\\Classes\\CLSID\\{CLSID_VCAM_VIRTUAL_CAMERA_STR}");
        let inproc_key = format!("{clsid_key}\\InprocServer32");
        if write_reg_sz(&clsid_key, None, VCAM_FRIENDLY_NAME).is_err()
            || write_reg_sz(&inproc_key, None, &dll_path).is_err()
            || write_reg_sz(&inproc_key, Some("ThreadingModel"), "Both").is_err()
        {
            return E_FAIL;
        }

        let co_hr = CoInitializeEx(std::ptr::null_mut(), 0);
        let mut fm_ptr: *mut c_void = std::ptr::null_mut();
        let hr = CoCreateInstance(
            &CLSID_FILTERMAPPER2,
            std::ptr::null_mut(),
            CLSCTX_INPROC_SERVER,
            &IID_IFILTERMAPPER2,
            &mut fm_ptr,
        );
        if hr >= 0 && !fm_ptr.is_null() {
            let media_types = [
                REGPINTYPES {
                    clsMajorType: &MEDIATYPE_VIDEO,
                    clsMinorType: &MEDIASUBTYPE_NV12,
                },
                REGPINTYPES {
                    clsMajorType: &MEDIATYPE_VIDEO,
                    clsMinorType: &MEDIASUBTYPE_YUY2,
                },
                REGPINTYPES {
                    clsMajorType: &MEDIATYPE_VIDEO,
                    clsMinorType: &MEDIASUBTYPE_I420,
                },
                REGPINTYPES {
                    clsMajorType: &MEDIATYPE_VIDEO,
                    clsMinorType: &MEDIASUBTYPE_RGB24,
                },
                REGPINTYPES {
                    clsMajorType: &MEDIATYPE_VIDEO,
                    clsMinorType: &MEDIASUBTYPE_RGB32,
                },
            ];
            let pin = REGFILTERPINS2 {
                dwFlags: REG_PINFLAG_B_OUTPUT,
                cInstances: 1,
                nMediaTypes: media_types.len() as u32,
                lpMediaType: media_types.as_ptr(),
                nMediums: 0,
                lpMedium: std::ptr::null(),
                clsPinCategory: &PIN_CATEGORY_CAPTURE,
            };
            let rf2 = REGFILTER2 {
                dwVersion: 2,
                dwMerit: MERIT_DO_NOT_USE,
                cPins2: 1,
                rgPins2: &pin,
            };
            let name_w = to_wide(VCAM_FRIENDLY_NAME);
            let fm_vtbl = *(fm_ptr as *const *const IFilterMapper2Vtbl);
            // Unregister any prior registration for the same CLSID first so FriendlyName
            // upgrades cleanly in-place (e.g. "VCam Virtual Camera" -> "FrameVCam") with zero stale cache.
            let _ = ((*fm_vtbl).UnregisterFilter)(
                fm_ptr,
                &CLSID_VIDEO_INPUT_DEVICE_CATEGORY,
                std::ptr::null(),
                &CLSID_VCAM_VIRTUAL_CAMERA,
            );
            let reg_hr = ((*fm_vtbl).RegisterFilter)(
                fm_ptr,
                &CLSID_VCAM_VIRTUAL_CAMERA,
                name_w.as_ptr(),
                std::ptr::null_mut(),
                &CLSID_VIDEO_INPUT_DEVICE_CATEGORY,
                std::ptr::null(),
                &rf2,
            );
            com_release(fm_ptr);
            if co_hr == S_OK || co_hr == S_FALSE {
                CoUninitialize();
            }
            return reg_hr;
        }
        if co_hr == S_OK || co_hr == S_FALSE {
            CoUninitialize();
        }
        hr
    }

    #[no_mangle]
    pub unsafe extern "system" fn DllUnregisterServer() -> HRESULT {
        let co_hr = CoInitializeEx(std::ptr::null_mut(), 0);
        let mut fm_ptr: *mut c_void = std::ptr::null_mut();
        if CoCreateInstance(
            &CLSID_FILTERMAPPER2,
            std::ptr::null_mut(),
            CLSCTX_INPROC_SERVER,
            &IID_IFILTERMAPPER2,
            &mut fm_ptr,
        ) >= 0
            && !fm_ptr.is_null()
        {
            let fm_vtbl = *(fm_ptr as *const *const IFilterMapper2Vtbl);
            let _ = ((*fm_vtbl).UnregisterFilter)(
                fm_ptr,
                &CLSID_VIDEO_INPUT_DEVICE_CATEGORY,
                std::ptr::null(),
                &CLSID_VCAM_VIRTUAL_CAMERA,
            );
            com_release(fm_ptr);
        }
        if co_hr == S_OK || co_hr == S_FALSE {
            CoUninitialize();
        }

        let clsid_key = to_wide(&format!(
            "SOFTWARE\\Classes\\CLSID\\{CLSID_VCAM_VIRTUAL_CAMERA_STR}"
        ));
        let _ = RegDeleteTreeW(HKEY_LOCAL_MACHINE, clsid_key.as_ptr());
        S_OK
    }

    /// Test/benchmark helper: override the SHM channel name read by the DirectShow push thread.
    /// Pass NULL or empty string to restore default dual-channel mode.
    #[no_mangle]
    pub unsafe extern "C" fn vcam_dshow_set_shm_channel(name: *const c_char) {
        let s = if name.is_null() {
            String::new()
        } else {
            CStr::from_ptr(name).to_str().unwrap_or("").to_string()
        };
        let m = SHM_CHANNEL_OVERRIDE.get_or_init(|| Mutex::new(String::new()));
        *lock_unpoison(m) = s;
    }

    /// In-process benchmark helper: run a real DirectShow COM FilterGraph (IPin -> IMemInputPin)
    /// against `channel` at `width x height @ fps` for `max_frames` frames, returning received count.
    #[no_mangle]
    pub unsafe extern "C" fn vcam_dshow_inproc_benchmark_run(
        channel: *const c_char,
        width: u32,
        height: u32,
        fps: u32,
        duration_ms: u32,
        on_sample: Option<unsafe extern "C" fn(*const u8, u32, i64, *mut c_void)>,
        user_ctx: *mut c_void,
    ) -> u32 {
        vcam_dshow_set_shm_channel(channel);
        let mut cf: *mut c_void = std::ptr::null_mut();
        if DllGetClassObject(&CLSID_VCAM_VIRTUAL_CAMERA, &IID_ICLASSFACTORY, &mut cf) != S_OK {
            return 0;
        }
        let cf_vtbl = *(cf as *const *const IClassFactoryVtbl);
        let mut flt: *mut c_void = std::ptr::null_mut();
        let hr = ((*cf_vtbl).CreateInstance)(cf, std::ptr::null_mut(), &IID_IBASEFILTER, &mut flt);
        com_release(cf);
        if hr != S_OK || flt.is_null() {
            return 0;
        }

        let flt_vtbl = *(flt as *const *const IBaseFilterVtbl);
        let mut out_pin: *mut c_void = std::ptr::null_mut();
        let cap_id = to_wide("Capture");
        if ((*flt_vtbl).FindPin)(flt, cap_id.as_ptr(), &mut out_pin) != S_OK {
            com_release(flt);
            return 0;
        }

        let sink_state = Arc::new(InprocSinkState {
            received_count: AtomicU32::new(0),
            on_sample,
            user_ctx: user_ctx as usize,
        });
        let sink = InprocSinkPinCom::create(Arc::clone(&sink_state));
        let mt = alloc_am_media_type(MEDIASUBTYPE_NV12, width as i32, height as i32, fps);

        let pin_vtbl = *(out_pin as *const *const IPinVtbl);
        let conn_hr = ((*pin_vtbl).Connect)(out_pin, sink as *mut c_void, mt);
        free_am_media_type(mt);

        if conn_hr == S_OK && ((*flt_vtbl).Run)(flt, 0) == S_OK {
            thread::sleep(Duration::from_millis(duration_ms as u64));
            ((*flt_vtbl).Stop)(flt);
            ((*pin_vtbl).Disconnect)(out_pin);
        }

        let total = sink_state.received_count.load(Ordering::Acquire);
        com_release(sink as *mut c_void);
        com_release(out_pin);
        com_release(flt);
        total
    }

    // -----------------------------------------------------------------------
    // Real COM Downstream Sink (IPin + IMemInputPin + IMemAllocator + IMediaSample)
    // Used by both Gate D unit tests and Phase E DirectShow latency benchmark!
    // -----------------------------------------------------------------------
    struct InprocSinkState {
        received_count: AtomicU32,
        on_sample: Option<unsafe extern "C" fn(*const u8, u32, i64, *mut c_void)>,
        user_ctx: usize,
    }

    #[repr(C)]
    struct SimpleSampleCom {
        vtbl: *const IMediaSampleVtbl,
        ref_count: AtomicU32,
        buf: Vec<u8>,
        actual_len: AtomicI32,
        t_start: Mutex<REFERENCE_TIME>,
        t_end: Mutex<REFERENCE_TIME>,
        sync_point: AtomicBool,
    }

    impl SimpleSampleCom {
        fn create(size: usize) -> *mut Self {
            Box::into_raw(Box::new(Self {
                vtbl: &SAMPLE_VTBL,
                ref_count: AtomicU32::new(1),
                buf: vec![0u8; size],
                actual_len: AtomicI32::new(0),
                t_start: Mutex::new(0),
                t_end: Mutex::new(0),
                sync_point: AtomicBool::new(false),
            }))
        }
    }

    unsafe extern "system" fn smp_qi(this: *mut c_void, _riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
        smp_add_ref(this);
        *ppv = this;
        S_OK
    }
    unsafe extern "system" fn smp_add_ref(this: *mut c_void) -> ULONG {
        (*(this as *mut SimpleSampleCom)).ref_count.fetch_add(1, Ordering::Relaxed) + 1
    }
    unsafe extern "system" fn smp_release(this: *mut c_void) -> ULONG {
        let s = this as *mut SimpleSampleCom;
        let prev = (*s).ref_count.fetch_sub(1, Ordering::AcqRel);
        if prev == 1 {
            drop(Box::from_raw(s));
            0
        } else {
            prev - 1
        }
    }
    unsafe extern "system" fn smp_get_ptr(this: *mut c_void, pp: *mut *mut u8) -> HRESULT {
        let s = &mut *(this as *mut SimpleSampleCom);
        *pp = s.buf.as_mut_ptr();
        S_OK
    }
    unsafe extern "system" fn smp_get_size(this: *mut c_void) -> LONG {
        (*(this as *mut SimpleSampleCom)).buf.len() as LONG
    }
    unsafe extern "system" fn smp_get_time(
        this: *mut c_void,
        ps: *mut REFERENCE_TIME,
        pe: *mut REFERENCE_TIME,
    ) -> HRESULT {
        let s = &*(this as *mut SimpleSampleCom);
        if !ps.is_null() {
            *ps = *lock_unpoison(&s.t_start);
        }
        if !pe.is_null() {
            *pe = *lock_unpoison(&s.t_end);
        }
        S_OK
    }
    unsafe extern "system" fn smp_set_time(
        this: *mut c_void,
        ps: *const REFERENCE_TIME,
        pe: *const REFERENCE_TIME,
    ) -> HRESULT {
        let s = &*(this as *mut SimpleSampleCom);
        if !ps.is_null() {
            *lock_unpoison(&s.t_start) = *ps;
        }
        if !pe.is_null() {
            *lock_unpoison(&s.t_end) = *pe;
        }
        S_OK
    }
    unsafe extern "system" fn smp_is_sync(this: *mut c_void) -> HRESULT {
        if (*(this as *mut SimpleSampleCom)).sync_point.load(Ordering::Relaxed) {
            S_OK
        } else {
            S_FALSE
        }
    }
    unsafe extern "system" fn smp_set_sync(this: *mut c_void, b: BOOL) -> HRESULT {
        (*(this as *mut SimpleSampleCom)).sync_point.store(b != 0, Ordering::Relaxed);
        S_OK
    }
    unsafe extern "system" fn smp_false(_this: *mut c_void) -> HRESULT {
        S_FALSE
    }
    unsafe extern "system" fn smp_noop_b(_this: *mut c_void, _b: BOOL) -> HRESULT {
        S_OK
    }
    unsafe extern "system" fn smp_get_len(this: *mut c_void) -> LONG {
        (*(this as *mut SimpleSampleCom)).actual_len.load(Ordering::Acquire)
    }
    unsafe extern "system" fn smp_set_len(this: *mut c_void, len: LONG) -> HRESULT {
        (*(this as *mut SimpleSampleCom)).actual_len.store(len, Ordering::Release);
        S_OK
    }
    unsafe extern "system" fn smp_get_mt(_this: *mut c_void, ppmt: *mut *mut AM_MEDIA_TYPE) -> HRESULT {
        if !ppmt.is_null() {
            *ppmt = std::ptr::null_mut();
        }
        S_FALSE
    }
    unsafe extern "system" fn smp_set_mt(_this: *mut c_void, _pmt: *const AM_MEDIA_TYPE) -> HRESULT {
        S_OK
    }
    unsafe extern "system" fn smp_get_mt_time(_this: *mut c_void, _s: *mut i64, _e: *mut i64) -> HRESULT {
        E_NOTIMPL
    }
    unsafe extern "system" fn smp_set_mt_time(_this: *mut c_void, _s: *const i64, _e: *const i64) -> HRESULT {
        S_OK
    }

    static SAMPLE_VTBL: IMediaSampleVtbl = IMediaSampleVtbl {
        base: IUnknownVtbl {
            QueryInterface: smp_qi,
            AddRef: smp_add_ref,
            Release: smp_release,
        },
        GetPointer: smp_get_ptr,
        GetSize: smp_get_size,
        GetTime: smp_get_time,
        SetTime: smp_set_time,
        IsSyncPoint: smp_is_sync,
        SetSyncPoint: smp_set_sync,
        IsPreroll: smp_false,
        SetPreroll: smp_noop_b,
        GetActualDataLength: smp_get_len,
        SetActualDataLength: smp_set_len,
        GetMediaType: smp_get_mt,
        SetMediaType: smp_set_mt,
        IsDiscontinuity: smp_false,
        SetDiscontinuity: smp_noop_b,
        GetMediaTime: smp_get_mt_time,
        SetMediaTime: smp_set_mt_time,
    };

    #[repr(C)]
    struct SimpleAllocatorCom {
        vtbl: *const IMemAllocatorVtbl,
        ref_count: AtomicU32,
        buf_size: AtomicI32,
        committed: AtomicBool,
    }

    impl SimpleAllocatorCom {
        fn create() -> *mut Self {
            Box::into_raw(Box::new(Self {
                vtbl: &ALLOC_VTBL,
                ref_count: AtomicU32::new(1),
                buf_size: AtomicI32::new(1920 * 1080 * 3 / 2),
                committed: AtomicBool::new(false),
            }))
        }
    }

    unsafe extern "system" fn alc_qi(this: *mut c_void, _riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
        alc_add_ref(this);
        *ppv = this;
        S_OK
    }
    unsafe extern "system" fn alc_add_ref(this: *mut c_void) -> ULONG {
        (*(this as *mut SimpleAllocatorCom)).ref_count.fetch_add(1, Ordering::Relaxed) + 1
    }
    unsafe extern "system" fn alc_release(this: *mut c_void) -> ULONG {
        let a = this as *mut SimpleAllocatorCom;
        let prev = (*a).ref_count.fetch_sub(1, Ordering::AcqRel);
        if prev == 1 {
            drop(Box::from_raw(a));
            0
        } else {
            prev - 1
        }
    }
    unsafe extern "system" fn alc_set_props(
        this: *mut c_void,
        req: *const ALLOCATOR_PROPERTIES,
        act: *mut ALLOCATOR_PROPERTIES,
    ) -> HRESULT {
        let a = &*(this as *mut SimpleAllocatorCom);
        a.buf_size.store((*req).cbBuffer.max(4096), Ordering::Release);
        if !act.is_null() {
            *act = *req;
        }
        S_OK
    }
    unsafe extern "system" fn alc_get_props(this: *mut c_void, p: *mut ALLOCATOR_PROPERTIES) -> HRESULT {
        let a = &*(this as *mut SimpleAllocatorCom);
        *p = ALLOCATOR_PROPERTIES {
            cBuffers: 3,
            cbBuffer: a.buf_size.load(Ordering::Acquire),
            cbAlign: 16,
            cbPrefix: 0,
        };
        S_OK
    }
    unsafe extern "system" fn alc_commit(this: *mut c_void) -> HRESULT {
        (*(this as *mut SimpleAllocatorCom)).committed.store(true, Ordering::Release);
        S_OK
    }
    unsafe extern "system" fn alc_decommit(this: *mut c_void) -> HRESULT {
        (*(this as *mut SimpleAllocatorCom)).committed.store(false, Ordering::Release);
        S_OK
    }
    unsafe extern "system" fn alc_get_buf(
        this: *mut c_void,
        pp_sample: *mut *mut c_void,
        _ps: *mut REFERENCE_TIME,
        _pe: *mut REFERENCE_TIME,
        _flags: DWORD,
    ) -> HRESULT {
        let a = &*(this as *mut SimpleAllocatorCom);
        if !a.committed.load(Ordering::Acquire) {
            return E_FAIL;
        }
        let sz = a.buf_size.load(Ordering::Acquire) as usize;
        *pp_sample = SimpleSampleCom::create(sz) as *mut c_void;
        S_OK
    }
    unsafe extern "system" fn alc_rel_buf(_this: *mut c_void, sample: *mut c_void) -> HRESULT {
        com_release(sample);
        S_OK
    }

    static ALLOC_VTBL: IMemAllocatorVtbl = IMemAllocatorVtbl {
        base: IUnknownVtbl {
            QueryInterface: alc_qi,
            AddRef: alc_add_ref,
            Release: alc_release,
        },
        SetProperties: alc_set_props,
        GetProperties: alc_get_props,
        Commit: alc_commit,
        Decommit: alc_decommit,
        GetBuffer: alc_get_buf,
        ReleaseBuffer: alc_rel_buf,
    };

    #[repr(C)]
    struct InprocSinkPinCom {
        pin_vtbl: *const IPinVtbl,
        mem_in_vtbl: *const IMemInputPinVtbl,
        ref_count: AtomicU32,
        alloc: *mut SimpleAllocatorCom,
        state: Arc<InprocSinkState>,
    }

    impl InprocSinkPinCom {
        fn create(state: Arc<InprocSinkState>) -> *mut Self {
            Box::into_raw(Box::new(Self {
                pin_vtbl: &SINK_PIN_VTBL,
                mem_in_vtbl: &SINK_MEM_IN_VTBL,
                ref_count: AtomicU32::new(1),
                alloc: SimpleAllocatorCom::create(),
                state,
            }))
        }

        unsafe fn from_mem_in(this: *mut c_void) -> *mut Self {
            (this as *mut u8).sub(std::mem::offset_of!(Self, mem_in_vtbl)) as *mut Self
        }

        unsafe fn qi_impl(this: *mut Self, riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
            if *riid == IID_IUNKNOWN || *riid == IID_IPIN {
                (*this).ref_count.fetch_add(1, Ordering::Relaxed);
                *ppv = this as *mut c_void;
                S_OK
            } else if *riid == IID_IMEMINPUTPIN {
                (*this).ref_count.fetch_add(1, Ordering::Relaxed);
                *ppv = &mut (*this).mem_in_vtbl as *mut _ as *mut c_void;
                S_OK
            } else {
                *ppv = std::ptr::null_mut();
                E_NOINTERFACE
            }
        }

        unsafe fn release_impl(this: *mut Self) -> ULONG {
            let prev = (*this).ref_count.fetch_sub(1, Ordering::AcqRel);
            if prev == 1 {
                com_release((*this).alloc as *mut c_void);
                drop(Box::from_raw(this));
                0
            } else {
                prev - 1
            }
        }
    }

    unsafe extern "system" fn sk_pin_qi(this: *mut c_void, riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
        InprocSinkPinCom::qi_impl(this as *mut InprocSinkPinCom, riid, ppv)
    }
    unsafe extern "system" fn sk_pin_add(this: *mut c_void) -> ULONG {
        (*(this as *mut InprocSinkPinCom)).ref_count.fetch_add(1, Ordering::Relaxed) + 1
    }
    unsafe extern "system" fn sk_pin_rel(this: *mut c_void) -> ULONG {
        InprocSinkPinCom::release_impl(this as *mut InprocSinkPinCom)
    }
    unsafe extern "system" fn sk_pin_recv_conn(
        _this: *mut c_void,
        _conn: *mut c_void,
        _pmt: *const AM_MEDIA_TYPE,
    ) -> HRESULT {
        S_OK
    }
    unsafe extern "system" fn sk_pin_ok(_this: *mut c_void) -> HRESULT {
        S_OK
    }
    unsafe extern "system" fn sk_pin_notimpl_ptr(_this: *mut c_void, _p: *mut *mut c_void) -> HRESULT {
        E_NOTIMPL
    }
    unsafe extern "system" fn sk_pin_conn(
        _this: *mut c_void,
        _p: *mut c_void,
        _mt: *const AM_MEDIA_TYPE,
    ) -> HRESULT {
        E_NOTIMPL
    }
    unsafe extern "system" fn sk_pin_mt(_this: *mut c_void, _mt: *mut AM_MEDIA_TYPE) -> HRESULT {
        E_NOTIMPL
    }
    unsafe extern "system" fn sk_pin_info(_this: *mut c_void, _i: *mut PIN_INFO) -> HRESULT {
        E_NOTIMPL
    }
    unsafe extern "system" fn sk_pin_dir(_this: *mut c_void, p: *mut i32) -> HRESULT {
        *p = PINDIR_INPUT;
        S_OK
    }
    unsafe extern "system" fn sk_pin_id(_this: *mut c_void, p: *mut *mut u16) -> HRESULT {
        *p = alloc_co_wide_str("In");
        S_OK
    }
    unsafe extern "system" fn sk_pin_accept(_this: *mut c_void, _mt: *const AM_MEDIA_TYPE) -> HRESULT {
        S_OK
    }
    unsafe extern "system" fn sk_pin_ic(
        _this: *mut c_void,
        _a: *mut *mut c_void,
        _n: *mut ULONG,
    ) -> HRESULT {
        E_NOTIMPL
    }
    unsafe extern "system" fn sk_pin_seg(
        _this: *mut c_void,
        _a: REFERENCE_TIME,
        _b: REFERENCE_TIME,
        _c: f64,
    ) -> HRESULT {
        S_OK
    }

    static SINK_PIN_VTBL: IPinVtbl = IPinVtbl {
        base: IUnknownVtbl {
            QueryInterface: sk_pin_qi,
            AddRef: sk_pin_add,
            Release: sk_pin_rel,
        },
        Connect: sk_pin_conn,
        ReceiveConnection: sk_pin_recv_conn,
        Disconnect: sk_pin_ok,
        ConnectedTo: sk_pin_notimpl_ptr,
        ConnectionMediaType: sk_pin_mt,
        QueryPinInfo: sk_pin_info,
        QueryDirection: sk_pin_dir,
        QueryId: sk_pin_id,
        QueryAccept: sk_pin_accept,
        EnumMediaTypes: sk_pin_notimpl_ptr,
        QueryInternalConnections: sk_pin_ic,
        EndOfStream: sk_pin_ok,
        BeginFlush: sk_pin_ok,
        EndFlush: sk_pin_ok,
        NewSegment: sk_pin_seg,
    };

    unsafe extern "system" fn sk_mi_qi(this: *mut c_void, riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
        InprocSinkPinCom::qi_impl(InprocSinkPinCom::from_mem_in(this), riid, ppv)
    }
    unsafe extern "system" fn sk_mi_add(this: *mut c_void) -> ULONG {
        (*InprocSinkPinCom::from_mem_in(this)).ref_count.fetch_add(1, Ordering::Relaxed) + 1
    }
    unsafe extern "system" fn sk_mi_rel(this: *mut c_void) -> ULONG {
        InprocSinkPinCom::release_impl(InprocSinkPinCom::from_mem_in(this))
    }
    unsafe extern "system" fn sk_mi_get_alloc(this: *mut c_void, pp: *mut *mut c_void) -> HRESULT {
        let sk = &*InprocSinkPinCom::from_mem_in(this);
        com_add_ref(sk.alloc as *mut c_void);
        *pp = sk.alloc as *mut c_void;
        S_OK
    }
    unsafe extern "system" fn sk_mi_notify_alloc(
        _this: *mut c_void,
        _a: *mut c_void,
        _ro: BOOL,
    ) -> HRESULT {
        S_OK
    }
    unsafe extern "system" fn sk_mi_req(
        _this: *mut c_void,
        _p: *mut ALLOCATOR_PROPERTIES,
    ) -> HRESULT {
        E_NOTIMPL
    }
    unsafe extern "system" fn sk_mi_recv(this: *mut c_void, sample: *mut c_void) -> HRESULT {
        let sk = &*InprocSinkPinCom::from_mem_in(this);
        sk.state.received_count.fetch_add(1, Ordering::AcqRel);
        if let Some(cb) = sk.state.on_sample {
            let s_vtbl = *(sample as *const *const IMediaSampleVtbl);
            let mut ptr: *mut u8 = std::ptr::null_mut();
            let len = ((*s_vtbl).GetActualDataLength)(sample) as u32;
            let mut ts = 0i64;
            let mut te = 0i64;
            let _ = ((*s_vtbl).GetTime)(sample, &mut ts, &mut te);
            if ((*s_vtbl).GetPointer)(sample, &mut ptr) == S_OK && !ptr.is_null() {
                cb(ptr, len, ts, sk.state.user_ctx as *mut c_void);
            }
        }
        S_OK
    }
    unsafe extern "system" fn sk_mi_recv_multi(
        this: *mut c_void,
        samples: *mut *mut c_void,
        n: LONG,
        processed: *mut LONG,
    ) -> HRESULT {
        let mut cnt = 0;
        for i in 0..n {
            if sk_mi_recv(this, *samples.add(i as usize)) != S_OK {
                break;
            }
            cnt += 1;
        }
        if !processed.is_null() {
            *processed = cnt;
        }
        S_OK
    }
    unsafe extern "system" fn sk_mi_can_block(_this: *mut c_void) -> HRESULT {
        S_FALSE
    }

    static SINK_MEM_IN_VTBL: IMemInputPinVtbl = IMemInputPinVtbl {
        base: IUnknownVtbl {
            QueryInterface: sk_mi_qi,
            AddRef: sk_mi_add,
            Release: sk_mi_rel,
        },
        GetAllocator: sk_mi_get_alloc,
        NotifyAllocator: sk_mi_notify_alloc,
        GetAllocatorRequirements: sk_mi_req,
        Receive: sk_mi_recv,
        ReceiveMultiple: sk_mi_recv_multi,
        ReceiveCanBlock: sk_mi_can_block,
    };

    // -----------------------------------------------------------------------
    // Gate D Unit Tests (Zero-UAC Real COM & DirectShow FilterGraph Loopback)
    // -----------------------------------------------------------------------
    #[cfg(test)]
    mod tests {
        use super::*;
        use std::ffi::CString;
        use vcam_proto::shm::ShmVideoWriter;

        #[test]
        fn gate_d_com_filter_pin_stream_config_and_property_set() {
            unsafe {
                let objs_before = ACTIVE_OBJECTS.load(Ordering::Acquire);
                let mut cf: *mut c_void = std::ptr::null_mut();
                assert_eq!(
                    DllGetClassObject(&CLSID_VCAM_VIRTUAL_CAMERA, &IID_ICLASSFACTORY, &mut cf),
                    S_OK
                );
                assert!(!cf.is_null());

                let cf_vtbl = *(cf as *const *const IClassFactoryVtbl);
                let mut flt: *mut c_void = std::ptr::null_mut();
                assert_eq!(
                    ((*cf_vtbl).CreateInstance)(cf, std::ptr::null_mut(), &IID_IBASEFILTER, &mut flt),
                    S_OK
                );
                assert!(!flt.is_null());

                // Verify IAMFilterMiscFlags -> IS_SOURCE
                let flt_vtbl = *(flt as *const *const IBaseFilterVtbl);
                let mut misc: *mut c_void = std::ptr::null_mut();
                assert_eq!(
                    ((*flt_vtbl).base.QueryInterface)(flt, &IID_IAMFILTERMISCFLAGS, &mut misc),
                    S_OK
                );
                let misc_vtbl = *(misc as *const *const IAMFilterMiscFlagsVtbl);
                assert_eq!(((*misc_vtbl).GetMiscFlags)(misc), AM_FILTER_MISC_FLAGS_IS_SOURCE);
                com_release(misc);

                // Verify IEnumPins returns 1 output capture pin
                let mut ep: *mut c_void = std::ptr::null_mut();
                assert_eq!(((*flt_vtbl).EnumPins)(flt, &mut ep), S_OK);
                let ep_vtbl = *(ep as *const *const IEnumPinsVtbl);
                let mut pin: *mut c_void = std::ptr::null_mut();
                let mut fetched = 0u32;
                assert_eq!(((*ep_vtbl).Next)(ep, 1, &mut pin, &mut fetched), S_OK);
                assert_eq!(fetched, 1);
                com_release(ep);

                // Verify IKsPropertySet -> PIN_CATEGORY_CAPTURE
                let pin_vtbl = *(pin as *const *const IPinVtbl);
                let mut ks: *mut c_void = std::ptr::null_mut();
                assert_eq!(
                    ((*pin_vtbl).base.QueryInterface)(pin, &IID_IKSPROPERTYSET, &mut ks),
                    S_OK
                );
                let ks_vtbl = *(ks as *const *const IKsPropertySetVtbl);
                let mut cat = GUID_NULL;
                let mut ret_len = 0u32;
                assert_eq!(
                    ((*ks_vtbl).Get)(
                        ks,
                        &AMPROPSETID_PIN,
                        AMPROPERTY_PIN_CATEGORY,
                        std::ptr::null_mut(),
                        0,
                        &mut cat as *mut _ as *mut c_void,
                        std::mem::size_of::<GUID>() as u32,
                        &mut ret_len,
                    ),
                    S_OK
                );
                assert_eq!(cat, PIN_CATEGORY_CAPTURE);
                com_release(ks);

                // Verify IAMStreamConfig supports 4K, 2K, 1080p, 720p, and Portrait 1080x1920 in NV12/YUY2/I420/RGB24/RGB32
                let mut sc: *mut c_void = std::ptr::null_mut();
                assert_eq!(
                    ((*pin_vtbl).base.QueryInterface)(pin, &IID_IAMSTREAMCONFIG, &mut sc),
                    S_OK
                );
                let sc_vtbl = *(sc as *const *const IAMStreamConfigVtbl);
                let mut count = 0i32;
                let mut sz = 0i32;
                assert_eq!(((*sc_vtbl).GetNumberOfCapabilities)(sc, &mut count, &mut sz), S_OK);
                assert_eq!(count, (STANDARD_RESOLUTIONS.len() * ALL_FORMATS.len()) as i32);
                assert_eq!(sz as usize, std::mem::size_of::<VIDEO_STREAM_CONFIG_CAPS>());

                let mut seen_4k_nv12 = false;
                let mut seen_portrait_nv12 = false;
                let mut seen_i420 = false;
                let mut seen_rgb32 = false;
                for idx in 0..count {
                    let mut pmt: *mut AM_MEDIA_TYPE = std::ptr::null_mut();
                    let mut caps_buf = vec![0u8; sz as usize];
                    assert_eq!(((*sc_vtbl).GetStreamCaps)(sc, idx, &mut pmt, caps_buf.as_mut_ptr()), S_OK);
                    let parsed = parse_video_media_type(pmt).unwrap();
                    if parsed.fmt == NegotiatedPixFmt::Nv12 && parsed.width == 3840 && parsed.height == 2160 {
                        seen_4k_nv12 = true;
                        assert_eq!(((*sc_vtbl).SetFormat)(sc, pmt), S_OK);
                    }
                    if parsed.fmt == NegotiatedPixFmt::Nv12 && parsed.width == 1080 && parsed.height == 1920 {
                        seen_portrait_nv12 = true;
                    }
                    if parsed.fmt == NegotiatedPixFmt::I420 {
                        seen_i420 = true;
                    }
                    if parsed.fmt == NegotiatedPixFmt::Rgb32 {
                        seen_rgb32 = true;
                    }
                    free_am_media_type(pmt);
                }
                assert!(seen_4k_nv12 && seen_portrait_nv12 && seen_i420 && seen_rgb32);
                com_release(sc);

                com_release(pin);
                com_release(flt);
                com_release(cf);
                assert!(ACTIVE_OBJECTS.load(Ordering::Acquire) <= objs_before + 3);
                if objs_before == 0 && ACTIVE_OBJECTS.load(Ordering::Acquire) == 0 {
                    assert_eq!(DllCanUnloadNow(), S_OK);
                }
            }
        }

        fn test_shm_guard() -> std::sync::MutexGuard<'static, ()> {
            static LOCK: OnceLock<Mutex<()>> = OnceLock::new();
            LOCK.get_or_init(|| Mutex::new(())).lock().unwrap_or_else(|e| e.into_inner())
        }

        #[test]
        fn gate_d_directshow_inproc_pin_receive_4k_nv12_and_disconnect() {
            let _guard = test_shm_guard();
            let ch_name = format!("VCamDShowTest4K_{}", std::process::id());
            let mut writer = ShmVideoWriter::create_or_open(&ch_name).expect("create shm writer");
            let ch_c = CString::new(ch_name.clone()).unwrap();

            struct CaptureLog {
                samples: Mutex<Vec<(u32, u8, u8)>>, // (len, first_y, first_uv)
            }
            let log = Arc::new(CaptureLog {
                samples: Mutex::new(Vec::new()),
            });

            unsafe extern "C" fn on_sample(ptr: *const u8, len: u32, _ts: i64, ctx: *mut c_void) {
                let l = &*(ctx as *const CaptureLog);
                let sl = std::slice::from_raw_parts(ptr, len as usize);
                let y_len = 3840 * 2160;
                if sl.len() >= y_len + 1 {
                    l.samples.lock().unwrap().push((len, sl[0], sl[y_len]));
                }
            }

            let log_ptr = Arc::as_ptr(&log) as usize;
            let runner = thread::spawn(move || unsafe {
                vcam_dshow_inproc_benchmark_run(
                    ch_c.as_ptr(),
                    3840,
                    2160,
                    60,
                    1200,
                    Some(on_sample),
                    log_ptr as *mut c_void,
                )
            });

            // Push distinct 4K NV12 frames until the DirectShow sink actually receives at least
            // one active frame (avoids calling set_inactive() before COM/allocator setup finishes
            // on slow 32-bit CI runners), then disconnect and verify SMPTE standby takeover.
            let y_len = 3840 * 2160;
            let mut nv12 = vec![0u8; y_len + y_len / 2];
            let active_deadline = std::time::Instant::now() + Duration::from_millis(900);
            let mut i = 0u64;
            loop {
                let y_val = 100u8 + ((i % 5) as u8) * 20;
                let uv_val = 140u8 + ((i % 5) as u8) * 5;
                nv12[..y_len].fill(y_val);
                nv12[y_len..].fill(uv_val);
                writer
                    .write_frame(&nv12, 3840, 2160, 60, 1, ShmPixelFormat::Nv12, 0, false, (i + 1) * 16_666_666)
                    .expect("write 4k");
                i += 1;
                let saw_active = {
                    let s = log.samples.lock().unwrap();
                    s.iter().any(|&(len, y, uv)| len as usize == y_len * 3 / 2 && y >= 100 && uv >= 140)
                };
                if saw_active || std::time::Instant::now() >= active_deadline {
                    break;
                }
                thread::sleep(Duration::from_millis(25));
            }
            writer.set_inactive();
            let total_received = runner.join().expect("runner thread");
            unsafe { vcam_dshow_set_shm_channel(std::ptr::null()); }
            assert!(total_received >= 2, "expected >=2 DirectShow samples, got {}", total_received);

            let samples = log.samples.lock().unwrap();
            let got_active = samples.iter().any(|&(len, y, uv)| len as usize == y_len * 3 / 2 && y >= 100 && uv >= 140);
            // SMPTE bar 0 (75% Silver-White) at pixel (0, 0) has Y=180, U=128
            let got_standby = samples.iter().any(|&(len, y, uv)| len as usize == y_len * 3 / 2 && y == 180 && uv == 128);
            assert!(got_active, "DirectShow sink never received active 4K NV12 frame: {:?}", &*samples);
            assert!(got_standby, "DirectShow sink did not switch to SMPTE standby after disconnect: {:?}", &*samples);
        }

        #[test]
        fn dshow_smpte_standby_color_bars_all_formats() {
            let mut cache = SmpteStandbyCache::new();
            let (w, h) = (1280usize, 720usize);
            let nv12 = cache.next_frame_nv12(w, h).to_vec();
            assert_eq!(nv12.len(), w * h * 3 / 2);
            let y_len = w * h;
            let row = 40usize;
            // Sample 7 SMPTE bars across the top region
            let expected: &[(u8, u8, u8)] = &[
                (180, 128, 128), // Silver
                (162, 44, 142),  // Yellow
                (131, 156, 44),  // Cyan
                (112, 72, 58),   // Green
                (84, 184, 198),  // Magenta
                (65, 100, 212),  // Red
                (35, 212, 114),  // Blue
            ];
            for (idx, &(ey, eu, ev)) in expected.iter().enumerate() {
                let x = ((idx * w) / 7 + w / 14) & !1;
                let yv = nv12[row * w + x];
                let uv_off = y_len + (row / 2) * w + x;
                assert_eq!((yv, nv12[uv_off], nv12[uv_off + 1]), (ey, eu, ev), "SMPTE bar {idx} mismatch");
            }
            // Verify conversion into all 5 DirectShow pixel formats succeeds cleanly
            for &fmt in ALL_FORMATS {
                let mut out = vec![0u8; fmt.sample_size(w as u32, h as u32)];
                assert!(fill_standby_frame(&mut cache, &mut out, w, h, fmt, false));
                assert!(out.iter().any(|&b| b != 0));
            }
        }

        // -------------------------------------------------------------------
        // Gate C1 Test 1: Chromium / WebRTC SinkInputPin (GetAllocator -> VFW_E_NO_ALLOCATOR)
        // -------------------------------------------------------------------
        #[repr(C)]
        struct ChromiumSinkPinCom {
            pin_vtbl: *const IPinVtbl,
            mem_in_vtbl: *const IMemInputPinVtbl,
            ref_count: AtomicU32,
            notified_alloc: AtomicBool,
            req_queried: AtomicBool,
            received_frames: AtomicU32,
            first_bytes: Mutex<Vec<u8>>,
        }

        impl ChromiumSinkPinCom {
            fn create() -> *mut Self {
                Box::into_raw(Box::new(Self {
                    pin_vtbl: &CHR_PIN_VTBL,
                    mem_in_vtbl: &CHR_MI_VTBL,
                    ref_count: AtomicU32::new(1),
                    notified_alloc: AtomicBool::new(false),
                    req_queried: AtomicBool::new(false),
                    received_frames: AtomicU32::new(0),
                    first_bytes: Mutex::new(Vec::new()),
                }))
            }
            unsafe fn from_mi(this: *mut c_void) -> *mut Self {
                (this as *mut u8).sub(std::mem::offset_of!(Self, mem_in_vtbl)) as *mut Self
            }
            unsafe fn qi(this: *mut Self, riid: *const GUID, ppv: *mut *mut c_void) -> HRESULT {
                if *riid == IID_IUNKNOWN || *riid == IID_IPIN {
                    (*this).ref_count.fetch_add(1, Ordering::Relaxed);
                    *ppv = this as *mut c_void;
                    S_OK
                } else if *riid == IID_IMEMINPUTPIN {
                    (*this).ref_count.fetch_add(1, Ordering::Relaxed);
                    *ppv = &mut (*this).mem_in_vtbl as *mut _ as *mut c_void;
                    S_OK
                } else {
                    *ppv = std::ptr::null_mut();
                    E_NOINTERFACE
                }
            }
            unsafe fn release(this: *mut Self) -> ULONG {
                let prev = (*this).ref_count.fetch_sub(1, Ordering::AcqRel);
                if prev == 1 {
                    drop(Box::from_raw(this));
                    0
                } else {
                    prev - 1
                }
            }
        }

        unsafe extern "system" fn chr_pin_qi(t: *mut c_void, r: *const GUID, p: *mut *mut c_void) -> HRESULT {
            ChromiumSinkPinCom::qi(t as *mut ChromiumSinkPinCom, r, p)
        }
        unsafe extern "system" fn chr_pin_add(t: *mut c_void) -> ULONG {
            (*(t as *mut ChromiumSinkPinCom)).ref_count.fetch_add(1, Ordering::Relaxed) + 1
        }
        unsafe extern "system" fn chr_pin_rel(t: *mut c_void) -> ULONG {
            ChromiumSinkPinCom::release(t as *mut ChromiumSinkPinCom)
        }
        unsafe extern "system" fn chr_mi_qi(t: *mut c_void, r: *const GUID, p: *mut *mut c_void) -> HRESULT {
            ChromiumSinkPinCom::qi(ChromiumSinkPinCom::from_mi(t), r, p)
        }
        unsafe extern "system" fn chr_mi_add(t: *mut c_void) -> ULONG {
            (*ChromiumSinkPinCom::from_mi(t)).ref_count.fetch_add(1, Ordering::Relaxed) + 1
        }
        unsafe extern "system" fn chr_mi_rel(t: *mut c_void) -> ULONG {
            ChromiumSinkPinCom::release(ChromiumSinkPinCom::from_mi(t))
        }
        unsafe extern "system" fn chr_mi_get_alloc(_t: *mut c_void, pp: *mut *mut c_void) -> HRESULT {
            if !pp.is_null() {
                *pp = std::ptr::null_mut();
            }
            VFW_E_NO_ALLOCATOR
        }
        unsafe extern "system" fn chr_mi_req(t: *mut c_void, p: *mut ALLOCATOR_PROPERTIES) -> HRESULT {
            let s = &*ChromiumSinkPinCom::from_mi(t);
            s.req_queried.store(true, Ordering::Release);
            if !p.is_null() {
                *p = ALLOCATOR_PROPERTIES {
                    cBuffers: 4,
                    cbBuffer: 0,
                    cbAlign: 1,
                    cbPrefix: 0,
                };
            }
            S_OK
        }
        unsafe extern "system" fn chr_mi_notify(t: *mut c_void, alloc: *mut c_void, _ro: BOOL) -> HRESULT {
            let s = &*ChromiumSinkPinCom::from_mi(t);
            assert!(!alloc.is_null());
            s.notified_alloc.store(true, Ordering::Release);
            S_OK
        }
        unsafe extern "system" fn chr_mi_recv(t: *mut c_void, sample: *mut c_void) -> HRESULT {
            let s = &*ChromiumSinkPinCom::from_mi(t);
            s.received_frames.fetch_add(1, Ordering::AcqRel);
            let s_vtbl = *(sample as *const *const IMediaSampleVtbl);
            let mut ptr: *mut u8 = std::ptr::null_mut();
            if ((*s_vtbl).GetPointer)(sample, &mut ptr) == S_OK && !ptr.is_null() {
                s.first_bytes.lock().unwrap().push(*ptr);
            }
            S_OK
        }

        static CHR_PIN_VTBL: IPinVtbl = IPinVtbl {
            base: IUnknownVtbl {
                QueryInterface: chr_pin_qi,
                AddRef: chr_pin_add,
                Release: chr_pin_rel,
            },
            Connect: sk_pin_conn,
            ReceiveConnection: sk_pin_recv_conn,
            Disconnect: sk_pin_ok,
            ConnectedTo: sk_pin_notimpl_ptr,
            ConnectionMediaType: sk_pin_mt,
            QueryPinInfo: sk_pin_info,
            QueryDirection: sk_pin_dir,
            QueryId: sk_pin_id,
            QueryAccept: sk_pin_accept,
            EnumMediaTypes: sk_pin_notimpl_ptr,
            QueryInternalConnections: sk_pin_ic,
            EndOfStream: sk_pin_ok,
            BeginFlush: sk_pin_ok,
            EndFlush: sk_pin_ok,
            NewSegment: sk_pin_seg,
        };
        static CHR_MI_VTBL: IMemInputPinVtbl = IMemInputPinVtbl {
            base: IUnknownVtbl {
                QueryInterface: chr_mi_qi,
                AddRef: chr_mi_add,
                Release: chr_mi_rel,
            },
            GetAllocator: chr_mi_get_alloc,
            NotifyAllocator: chr_mi_notify,
            GetAllocatorRequirements: chr_mi_req,
            Receive: chr_mi_recv,
            ReceiveMultiple: sk_mi_recv_multi,
            ReceiveCanBlock: sk_mi_can_block,
        };

        #[test]
        fn dshow_chromium_sink_pin_no_allocator_connect_and_stream() {
            let _guard = test_shm_guard();
            let _com = ComThreadGuard::init_mta();
            let ch_name = format!("VCamDShowChrome_{}", std::process::id());
            let mut writer = ShmVideoWriter::create_or_open(&ch_name).expect("create shm writer");
            let ch_c = CString::new(ch_name).unwrap();

            unsafe {
                vcam_dshow_set_shm_channel(ch_c.as_ptr());
                let flt = VCamFilterCom::create() as *mut c_void;
                let flt_vtbl = *(flt as *const *const IBaseFilterVtbl);
                let mut out_pin: *mut c_void = std::ptr::null_mut();
                let cap_id = to_wide("Capture");
                assert_eq!(((*flt_vtbl).FindPin)(flt, cap_id.as_ptr(), &mut out_pin), S_OK);
                let pin_vtbl = *(out_pin as *const *const IPinVtbl);

                let chr_sink = ChromiumSinkPinCom::create();
                let mt = alloc_am_media_type(MEDIASUBTYPE_NV12, 1280, 720, 60);
                let hr = ((*pin_vtbl).Connect)(out_pin, chr_sink as *mut c_void, mt);
                free_am_media_type(mt);
                assert_eq!(hr, S_OK, "Chromium SinkPin Connect must succeed via CLSID_MemoryAllocator");
                assert!((*chr_sink).req_queried.load(Ordering::Acquire));
                assert!((*chr_sink).notified_alloc.load(Ordering::Acquire));

                // Start streaming and push 3 real NV12 frames
                assert_eq!(((*flt_vtbl).Run)(flt, 0), S_OK);
                let y_len = 1280 * 720;
                let mut nv12 = vec![0u8; y_len * 3 / 2];
                let deadline = Instant::now() + Duration::from_millis(2000);
                let mut i = 0u64;
                loop {
                    let y_val = 140u8 + ((i % 3) as u8) * 20;
                    nv12[..y_len].fill(y_val);
                    nv12[y_len..].fill(128);
                    writer
                        .write_frame(&nv12, 1280, 720, 60, 1, ShmPixelFormat::Nv12, 0, false, (i + 1) * 16_666_666)
                        .expect("write");
                    i += 1;
                    let got_now = (*chr_sink).received_frames.load(Ordering::Acquire);
                    let has_active = (*chr_sink).first_bytes.lock().unwrap().iter().any(|&b| b >= 140);
                    if (got_now >= 3 && has_active) || Instant::now() >= deadline {
                        break;
                    }
                    thread::sleep(Duration::from_millis(20));
                }
                assert_eq!(((*flt_vtbl).Stop)(flt), S_OK);
                assert_eq!(((*pin_vtbl).Disconnect)(out_pin), S_OK);

                let got = (*chr_sink).received_frames.load(Ordering::Acquire);
                let bytes = (*chr_sink).first_bytes.lock().unwrap().clone();
                assert!(got >= 3, "expected >=3 frames via CLSID_MemoryAllocator, got {}", got);
                assert!(bytes.iter().any(|&b| b >= 140), "never received active frame byte: {:?}", bytes);

                com_release(chr_sink as *mut c_void);
                com_release(out_pin);
                com_release(flt);
                vcam_dshow_set_shm_channel(std::ptr::null());
            }
        }

        // -------------------------------------------------------------------
        // Gate C1 Test 2: Pause -> VFW_S_CANT_CUE, Resume (no dup thread), Blocking GetBuffer Stop (no deadlock!)
        // -------------------------------------------------------------------
        #[repr(C)]
        struct BlockingAllocatorCom {
            vtbl: *const IMemAllocatorVtbl,
            ref_count: AtomicU32,
            committed: Arc<AtomicBool>,
            decommit_called: Arc<AtomicBool>,
            entered_get_buffer: Arc<AtomicBool>,
        }

        impl BlockingAllocatorCom {
            fn create(decommit_called: Arc<AtomicBool>, entered_get_buffer: Arc<AtomicBool>) -> *mut Self {
                Box::into_raw(Box::new(Self {
                    vtbl: &BLK_ALLOC_VTBL,
                    ref_count: AtomicU32::new(1),
                    committed: Arc::new(AtomicBool::new(false)),
                    decommit_called,
                    entered_get_buffer,
                }))
            }
        }

        unsafe extern "system" fn blk_qi(t: *mut c_void, _r: *const GUID, p: *mut *mut c_void) -> HRESULT {
            blk_add(t);
            *p = t;
            S_OK
        }
        unsafe extern "system" fn blk_add(t: *mut c_void) -> ULONG {
            (*(t as *mut BlockingAllocatorCom)).ref_count.fetch_add(1, Ordering::Relaxed) + 1
        }
        unsafe extern "system" fn blk_rel(t: *mut c_void) -> ULONG {
            let a = t as *mut BlockingAllocatorCom;
            let prev = (*a).ref_count.fetch_sub(1, Ordering::AcqRel);
            if prev == 1 {
                drop(Box::from_raw(a));
                0
            } else {
                prev - 1
            }
        }
        unsafe extern "system" fn blk_set_props(
            _t: *mut c_void,
            req: *const ALLOCATOR_PROPERTIES,
            act: *mut ALLOCATOR_PROPERTIES,
        ) -> HRESULT {
            if !act.is_null() {
                *act = *req;
            }
            S_OK
        }
        unsafe extern "system" fn blk_get_props(_t: *mut c_void, p: *mut ALLOCATOR_PROPERTIES) -> HRESULT {
            *p = ALLOCATOR_PROPERTIES { cBuffers: 3, cbBuffer: 1920 * 1080 * 3 / 2, cbAlign: 1, cbPrefix: 0 };
            S_OK
        }
        unsafe extern "system" fn blk_commit(t: *mut c_void) -> HRESULT {
            (*(t as *mut BlockingAllocatorCom)).committed.store(true, Ordering::Release);
            S_OK
        }
        unsafe extern "system" fn blk_decommit(t: *mut c_void) -> HRESULT {
            let a = &*(t as *mut BlockingAllocatorCom);
            a.committed.store(false, Ordering::Release);
            a.decommit_called.store(true, Ordering::Release);
            S_OK
        }
        unsafe extern "system" fn blk_get_buf(
            t: *mut c_void,
            pp: *mut *mut c_void,
            _s: *mut REFERENCE_TIME,
            _e: *mut REFERENCE_TIME,
            _f: DWORD,
        ) -> HRESULT {
            let a = &*(t as *mut BlockingAllocatorCom);
            a.entered_get_buffer.store(true, Ordering::Release);
            // Block like a real DirectShow allocator until Decommit() is called!
            while a.committed.load(Ordering::Acquire) {
                thread::sleep(Duration::from_millis(2));
            }
            *pp = std::ptr::null_mut();
            E_FAIL
        }
        unsafe extern "system" fn blk_rel_buf(_t: *mut c_void, s: *mut c_void) -> HRESULT {
            com_release(s);
            S_OK
        }

        static BLK_ALLOC_VTBL: IMemAllocatorVtbl = IMemAllocatorVtbl {
            base: IUnknownVtbl { QueryInterface: blk_qi, AddRef: blk_add, Release: blk_rel },
            SetProperties: blk_set_props,
            GetProperties: blk_get_props,
            Commit: blk_commit,
            Decommit: blk_decommit,
            GetBuffer: blk_get_buf,
            ReleaseBuffer: blk_rel_buf,
        };

        #[test]
        fn dshow_pause_getstate_cant_cue_resume_and_stop_no_deadlock() {
            let _guard = test_shm_guard();
            unsafe {
                let flt = VCamFilterCom::create() as *mut c_void;
                let flt_vtbl = *(flt as *const *const IBaseFilterVtbl);
                let mut out_pin: *mut c_void = std::ptr::null_mut();
                let cap_id = to_wide("Capture");
                assert_eq!(((*flt_vtbl).FindPin)(flt, cap_id.as_ptr(), &mut out_pin), S_OK);
                let pin_vtbl = *(out_pin as *const *const IPinVtbl);

                // 1) Verify Pause -> GetState returns VFW_S_CANT_CUE and Run -> Pause -> Run works cleanly
                let sink_state = Arc::new(InprocSinkState {
                    received_count: AtomicU32::new(0),
                    on_sample: None,
                    user_ctx: 0,
                });
                let sink = InprocSinkPinCom::create(Arc::clone(&sink_state));
                let mt = alloc_am_media_type(MEDIASUBTYPE_NV12, 640, 480, 30);
                assert_eq!(((*pin_vtbl).Connect)(out_pin, sink as *mut c_void, mt), S_OK);
                free_am_media_type(mt);

                assert_eq!(((*flt_vtbl).Pause)(flt), S_OK);
                let mut st = -1i32;
                assert_eq!(((*flt_vtbl).GetState)(flt, 100, &mut st), VFW_S_CANT_CUE);
                assert_eq!(st, STATE_PAUSED);

                assert_eq!(((*flt_vtbl).Run)(flt, 0), S_OK);
                assert_eq!(((*flt_vtbl).GetState)(flt, 100, &mut st), S_OK);
                assert_eq!(st, STATE_RUNNING);
                thread::sleep(Duration::from_millis(120));
                let c1 = sink_state.received_count.load(Ordering::Acquire);
                assert!(c1 >= 1, "expected standby frames while running");

                // Pause from Running must freeze sample delivery and keep single thread on resume
                assert_eq!(((*flt_vtbl).Pause)(flt), S_OK);
                assert_eq!(((*flt_vtbl).GetState)(flt, 100, &mut st), VFW_S_CANT_CUE);
                thread::sleep(Duration::from_millis(80));
                let c_paused_1 = sink_state.received_count.load(Ordering::Acquire);
                thread::sleep(Duration::from_millis(120));
                let c_paused_2 = sink_state.received_count.load(Ordering::Acquire);
                assert_eq!(c_paused_1, c_paused_2, "samples must not be delivered while paused");

                assert_eq!(((*flt_vtbl).Run)(flt, 0), S_OK);
                thread::sleep(Duration::from_millis(120));
                let c_resumed = sink_state.received_count.load(Ordering::Acquire);
                assert!(c_resumed > c_paused_2, "frames must resume after Pause -> Run");
                assert_eq!(((*flt_vtbl).Stop)(flt), S_OK);
                assert_eq!(((*pin_vtbl).Disconnect)(out_pin), S_OK);
                com_release(sink as *mut c_void);

                // 2) Verify Blocking GetBuffer() does NOT deadlock on Stop() (Decommit BEFORE join!)
                let decommit_called = Arc::new(AtomicBool::new(false));
                let entered_get_buf = Arc::new(AtomicBool::new(false));
                let blk_alloc = BlockingAllocatorCom::create(
                    Arc::clone(&decommit_called),
                    Arc::clone(&entered_get_buf),
                );
                let raw_flt = &*(flt as *const VCamFilterCom);
                let dummy_sink = InprocSinkPinCom::create(Arc::clone(&sink_state));
                *raw_flt.shared.connection.lock().unwrap() = Some(PinConnection {
                    peer_pin: dummy_sink as usize,
                    mem_input_pin: (&mut (*dummy_sink).mem_in_vtbl as *mut _ as usize),
                    allocator: blk_alloc as usize,
                });
                com_add_ref(dummy_sink as *mut c_void);
                com_add_ref(&mut (*dummy_sink).mem_in_vtbl as *mut _ as *mut c_void);
                com_add_ref(blk_alloc as *mut c_void);

                assert_eq!(((*flt_vtbl).Run)(flt, 0), S_OK);
                let wait_deadline = Instant::now() + Duration::from_millis(400);
                while !entered_get_buf.load(Ordering::Acquire) && Instant::now() < wait_deadline {
                    thread::sleep(Duration::from_millis(5));
                }
                assert!(entered_get_buf.load(Ordering::Acquire), "worker never entered blocking GetBuffer");

                let t_stop = Instant::now();
                assert_eq!(((*flt_vtbl).Stop)(flt), S_OK);
                let stop_ms = t_stop.elapsed().as_millis();
                assert!(decommit_called.load(Ordering::Acquire), "Decommit must be called on Stop");
                assert!(stop_ms < 500, "Stop() deadlocked or took too long: {}ms", stop_ms);

                assert_eq!(((*pin_vtbl).Disconnect)(out_pin), S_OK);
                com_release(blk_alloc as *mut c_void);
                com_release(dummy_sink as *mut c_void);
                com_release(out_pin);
                com_release(flt);
            }
        }

        // -------------------------------------------------------------------
        // Gate C1 Test 3: I420, YUY2, RGB24 (Bottom-Up & Top-Down), RGB32, VideoInfo2, Partial MT, SetFormat -> EnumMediaTypes
        // -------------------------------------------------------------------
        #[test]
        fn dshow_media_types_i420_yuy2_rgb24_topdown_rgb32_and_partial_mt() {
            // 1) Pixel conversion verification including top-down vs bottom-up row order
            let w = 4usize;
            let h = 4usize;
            let mut nv12 = vec![0u8; w * h * 3 / 2];
            // Top half bright (Y=220), bottom half dark (Y=20), neutral chroma (128)
            nv12[..w * 2].fill(220);
            nv12[w * 2..w * h].fill(20);
            nv12[w * h..].fill(128);
            // Set distinct U/V in NV12 interleaved UV plane
            for i in (0..w * h / 2).step_by(2) {
                nv12[w * h + i] = 90;     // U
                nv12[w * h + i + 1] = 170; // V
            }

            let mut i420 = vec![0u8; w * h * 3 / 2];
            assert!(write_nv12_to_sample(&nv12, w, h, &mut i420, w, h, NegotiatedPixFmt::I420, false));
            assert_eq!(i420[0], 220);
            assert_eq!(i420[w * h - 1], 20);
            assert_eq!(i420[w * h], 90);                  // U plane
            assert_eq!(i420[w * h + w * h / 4], 170);     // V plane

            let mut yuy2 = vec![0u8; w * h * 2];
            assert!(write_nv12_to_sample(&nv12, w, h, &mut yuy2, w, h, NegotiatedPixFmt::Yuy2, false));
            assert_eq!(&yuy2[0..4], &[220, 90, 220, 170]);

            let mut rgb24_bu = vec![0u8; w * h * 3];
            let mut rgb24_td = vec![0u8; w * h * 3];
            assert!(write_nv12_to_sample(&nv12, w, h, &mut rgb24_bu, w, h, NegotiatedPixFmt::Rgb24, false));
            assert!(write_nv12_to_sample(&nv12, w, h, &mut rgb24_td, w, h, NegotiatedPixFmt::Rgb24, true));
            // Bottom-up row 0 is dark (<60), top-down row 0 is bright (>160)
            assert!(rgb24_bu[1] < 80 && rgb24_td[1] > 160);

            let mut rgb32_td = vec![0u8; w * h * 4];
            assert!(write_nv12_to_sample(&nv12, w, h, &mut rgb32_td, w, h, NegotiatedPixFmt::Rgb32, true));
            assert_eq!(rgb32_td[3], 255); // Alpha = 0xFF
            assert!(rgb32_td[1] > 160);

            // 2) FORMAT_VIDEOINFO2 parsing + top-down RGB negative biHeight preservation
            unsafe {
                let mut vih2 = VIDEOINFOHEADER2::default();
                vih2.AvgTimePerFrame = 333_333; // 30 fps
                vih2.bmiHeader.biWidth = 1280;
                vih2.bmiHeader.biHeight = -720; // top-down
                let mt_v2 = AM_MEDIA_TYPE {
                    majortype: MEDIATYPE_VIDEO,
                    subtype: MEDIASUBTYPE_RGB32,
                    bFixedSizeSamples: TRUE,
                    bTemporalCompression: FALSE,
                    lSampleSize: 1280 * 720 * 4,
                    formattype: FORMAT_VIDEOINFO2,
                    pUnk: std::ptr::null_mut(),
                    cbFormat: std::mem::size_of::<VIDEOINFOHEADER2>() as ULONG,
                    pbFormat: &mut vih2 as *mut VIDEOINFOHEADER2 as *mut u8,
                };
                let parsed = parse_video_media_type(&mt_v2).expect("parse VIDEOINFOHEADER2");
                assert_eq!(parsed.fmt, NegotiatedPixFmt::Rgb32);
                assert_eq!((parsed.width, parsed.height, parsed.fps), (1280, 720, 30));
                assert!(parsed.top_down);

                // 3) Partial AM_MEDIA_TYPE & explicit unsupported subtype rejection
                let partial_i420 = AM_MEDIA_TYPE {
                    majortype: MEDIATYPE_VIDEO,
                    subtype: MEDIASUBTYPE_I420,
                    bFixedSizeSamples: TRUE,
                    bTemporalCompression: FALSE,
                    lSampleSize: 0,
                    formattype: GUID_NULL,
                    pUnk: std::ptr::null_mut(),
                    cbFormat: 0,
                    pbFormat: std::ptr::null_mut(),
                };
                let cands = resolve_connect_candidates(&partial_i420, DEFAULT_FORMAT_PRESET).unwrap();
                assert!(!cands.is_empty() && cands.iter().all(|c| c.fmt == NegotiatedPixFmt::I420));

                let unsupported_mjpg = AM_MEDIA_TYPE {
                    majortype: MEDIATYPE_VIDEO,
                    subtype: GUID::from_values(0x4750_4A4D, 0, 0x0010, [0x80, 0, 0, 0xAA, 0, 0x38, 0x9B, 0x71]),
                    bFixedSizeSamples: FALSE,
                    bTemporalCompression: TRUE,
                    lSampleSize: 0,
                    formattype: GUID_NULL,
                    pUnk: std::ptr::null_mut(),
                    cbFormat: 0,
                    pbFormat: std::ptr::null_mut(),
                };
                assert_eq!(
                    resolve_connect_candidates(&unsupported_mjpg, DEFAULT_FORMAT_PRESET),
                    Err(VFW_E_TYPE_NOT_ACCEPTED)
                );

                // 4) IAMStreamConfig::SetFormat puts chosen format FIRST in EnumMediaTypes; SetFormat(NULL) resets
                let flt = VCamFilterCom::create() as *mut c_void;
                let flt_vtbl = *(flt as *const *const IBaseFilterVtbl);
                let mut pin: *mut c_void = std::ptr::null_mut();
                assert_eq!(((*flt_vtbl).FindPin)(flt, to_wide("Capture").as_ptr(), &mut pin), S_OK);
                let pin_vtbl = *(pin as *const *const IPinVtbl);
                let mut sc: *mut c_void = std::ptr::null_mut();
                assert_eq!(((*pin_vtbl).base.QueryInterface)(pin, &IID_IAMSTREAMCONFIG, &mut sc), S_OK);
                let sc_vtbl = *(sc as *const *const IAMStreamConfigVtbl);

                let mt_i420 = alloc_am_media_type(MEDIASUBTYPE_I420, 1280, 720, 30);
                assert_eq!(((*sc_vtbl).SetFormat)(sc, mt_i420), S_OK);
                free_am_media_type(mt_i420);

                let mut emt: *mut c_void = std::ptr::null_mut();
                assert_eq!(((*pin_vtbl).EnumMediaTypes)(pin, &mut emt), S_OK);
                let emt_vtbl = *(emt as *const *const IEnumMediaTypesVtbl);
                let mut first_mt: *mut AM_MEDIA_TYPE = std::ptr::null_mut();
                let mut fetched = 0u32;
                assert_eq!(((*emt_vtbl).Next)(emt, 1, &mut first_mt, &mut fetched), S_OK);
                assert_eq!(fetched, 1);
                let first_parsed = parse_video_media_type(first_mt).unwrap();
                assert_eq!(first_parsed.fmt, NegotiatedPixFmt::I420);
                assert_eq!((first_parsed.width, first_parsed.height, first_parsed.fps), (1280, 720, 30));
                free_am_media_type(first_mt);
                com_release(emt);

                // SetFormat(NULL) resets to default
                assert_eq!(((*sc_vtbl).SetFormat)(sc, std::ptr::null()), S_OK);
                let mut def_mt: *mut AM_MEDIA_TYPE = std::ptr::null_mut();
                assert_eq!(((*sc_vtbl).GetFormat)(sc, &mut def_mt), S_OK);
                assert_eq!(parse_video_media_type(def_mt).unwrap(), DEFAULT_FORMAT_PRESET);
                free_am_media_type(def_mt);

                com_release(sc);
                com_release(pin);
                com_release(flt);
            }
        }

        // -------------------------------------------------------------------
        // Gate C1 Test 4: IReferenceClock Monotonic Timestamps & Unchanged Keepalive
        // -------------------------------------------------------------------
        #[repr(C)]
        struct MockClockCom {
            vtbl: *const IReferenceClockVtbl,
            ref_count: AtomicU32,
            start: Instant,
            base_100ns: REFERENCE_TIME,
        }

        impl MockClockCom {
            fn create(base_100ns: REFERENCE_TIME) -> *mut Self {
                Box::into_raw(Box::new(Self {
                    vtbl: &MOCK_CLK_VTBL,
                    ref_count: AtomicU32::new(1),
                    start: Instant::now(),
                    base_100ns,
                }))
            }
        }
        unsafe extern "system" fn clk_qi(t: *mut c_void, _r: *const GUID, p: *mut *mut c_void) -> HRESULT {
            clk_add(t);
            *p = t;
            S_OK
        }
        unsafe extern "system" fn clk_add(t: *mut c_void) -> ULONG {
            (*(t as *mut MockClockCom)).ref_count.fetch_add(1, Ordering::Relaxed) + 1
        }
        unsafe extern "system" fn clk_rel(t: *mut c_void) -> ULONG {
            let c = t as *mut MockClockCom;
            let prev = (*c).ref_count.fetch_sub(1, Ordering::AcqRel);
            if prev == 1 {
                drop(Box::from_raw(c));
                0
            } else {
                prev - 1
            }
        }
        unsafe extern "system" fn clk_get_time(t: *mut c_void, p_time: *mut REFERENCE_TIME) -> HRESULT {
            let c = &*(t as *mut MockClockCom);
            *p_time = c.base_100ns + (c.start.elapsed().as_nanos() / 100) as REFERENCE_TIME;
            S_OK
        }
        unsafe extern "system" fn clk_notimpl_4(
            _t: *mut c_void,
            _a: REFERENCE_TIME,
            _b: REFERENCE_TIME,
            _c: usize,
            _d: *mut usize,
        ) -> HRESULT {
            E_NOTIMPL
        }
        unsafe extern "system" fn clk_notimpl_1(_t: *mut c_void, _a: usize) -> HRESULT {
            E_NOTIMPL
        }

        static MOCK_CLK_VTBL: IReferenceClockVtbl = IReferenceClockVtbl {
            base: IUnknownVtbl { QueryInterface: clk_qi, AddRef: clk_add, Release: clk_rel },
            GetTime: clk_get_time,
            AdviseTime: clk_notimpl_4,
            AdvisePeriodic: clk_notimpl_4,
            Unadvise: clk_notimpl_1,
        };

        #[test]
        fn dshow_monotonic_clock_timestamps_and_unchanged_keepalive() {
            let _guard = test_shm_guard();
            let ch_name = format!("VCamDShowClock_{}", std::process::id());
            let mut writer = ShmVideoWriter::create_or_open(&ch_name).expect("create shm writer");
            let ch_c = CString::new(ch_name).unwrap();

            struct TsLog {
                ts_and_y: Mutex<Vec<(i64, u8)>>,
            }
            let log = Arc::new(TsLog {
                ts_and_y: Mutex::new(Vec::new()),
            });
            unsafe extern "C" fn on_sample(ptr: *const u8, len: u32, ts: i64, ctx: *mut c_void) {
                let l = &*(ctx as *const TsLog);
                if len > 0 {
                    l.ts_and_y.lock().unwrap().push((ts, *ptr));
                }
            }

            // Write ONE single frame, then go quiet (Unchanged) to prove keepalive keeps delivering
            let y_len = 640 * 480;
            let mut nv12 = vec![128u8; y_len * 3 / 2];
            nv12[..y_len].fill(188);
            writer
                .write_frame(&nv12, 640, 480, 30, 1, ShmPixelFormat::Nv12, 0, false, 1_000_000)
                .expect("write 1 static frame");

            unsafe {
                vcam_dshow_set_shm_channel(ch_c.as_ptr());
                let flt = VCamFilterCom::create() as *mut c_void;
                let flt_vtbl = *(flt as *const *const IBaseFilterVtbl);
                let base_clock = 50_000_000i64; // 5.0 seconds offset
                let clk = MockClockCom::create(base_clock);
                assert_eq!(((*flt_vtbl).SetSyncSource)(flt, clk as *mut c_void), S_OK);

                let mut out_pin: *mut c_void = std::ptr::null_mut();
                assert_eq!(((*flt_vtbl).FindPin)(flt, to_wide("Capture").as_ptr(), &mut out_pin), S_OK);
                let pin_vtbl = *(out_pin as *const *const IPinVtbl);
                let sink_state = Arc::new(InprocSinkState {
                    received_count: AtomicU32::new(0),
                    on_sample: Some(on_sample),
                    user_ctx: Arc::as_ptr(&log) as usize,
                });
                let sink = InprocSinkPinCom::create(Arc::clone(&sink_state));
                let mt = alloc_am_media_type(MEDIASUBTYPE_NV12, 640, 480, 30);
                assert_eq!(((*pin_vtbl).Connect)(out_pin, sink as *mut c_void, mt), S_OK);
                free_am_media_type(mt);

                assert_eq!(((*flt_vtbl).Run)(flt, base_clock), S_OK);
                let deadline = Instant::now() + Duration::from_millis(2000);
                while Instant::now() < deadline {
                    if log.ts_and_y.lock().unwrap().len() >= 4 {
                        break;
                    }
                    thread::sleep(Duration::from_millis(10));
                }
                assert_eq!(((*flt_vtbl).Stop)(flt), S_OK);
                assert_eq!(((*pin_vtbl).Disconnect)(out_pin), S_OK);

                com_release(sink as *mut c_void);
                com_release(out_pin);
                com_release(clk as *mut c_void);
                com_release(flt);
                vcam_dshow_set_shm_channel(std::ptr::null());
            }

            let records = log.ts_and_y.lock().unwrap();
            assert!(
                records.len() >= 4,
                "expected >=4 keepalive frames from single static SHM frame, got {}",
                records.len()
            );
            assert!(records.iter().all(|&(_, y)| y == 188), "keepalive should preserve last active frame");
            for pair in records.windows(2) {
                assert!(
                    pair[1].0 > pair[0].0,
                    "DirectShow timestamps must be strictly monotonic: {:?}",
                    &*records
                );
            }
        }

        #[test]
        #[ignore = "stress test; run locally with `cargo test -p vcam-vcam-dshow -- --ignored`"]
        fn dshow_concurrent_clock_lifecycle_and_pin_resurrection_storm() {
            let _guard = test_shm_guard();
            let ch_name = format!("VCamDShowStorm_{}", std::process::id());
            let mut writer = ShmVideoWriter::create_or_open(&ch_name).expect("create shm writer");
            let ch_c = CString::new(ch_name).unwrap();
            let y_len = 640 * 480;
            let nv12 = vec![160u8; y_len * 3 / 2];
            writer
                .write_frame(&nv12, 640, 480, 60, 1, ShmPixelFormat::Nv12, 0, false, 1_000_000)
                .expect("write prime frame");

            unsafe {
                vcam_dshow_set_shm_channel(ch_c.as_ptr());

                // Part 1: Rapid Connect -> Run -> Pause -> Run -> Stop -> Disconnect with concurrent SetSyncSource/GetSyncSource/QueryPinInfo
                let flt = VCamFilterCom::create() as *mut c_void;
                let flt_vtbl = *(flt as *const *const IBaseFilterVtbl);
                let mut out_pin: *mut c_void = std::ptr::null_mut();
                assert_eq!(((*flt_vtbl).FindPin)(flt, to_wide("Capture").as_ptr(), &mut out_pin), S_OK);
                let pin_vtbl = *(out_pin as *const *const IPinVtbl);

                let stop_clock_storm = Arc::new(AtomicBool::new(false));
                let stop_c = Arc::clone(&stop_clock_storm);
                let flt_addr = flt as usize;
                let pin_addr = out_pin as usize;
                // Hold extra COM references for the concurrent storm thread
                com_add_ref(flt);
                com_add_ref(out_pin);
                let storm_thread = thread::spawn(move || {
                    let f = flt_addr as *mut c_void;
                    let p = pin_addr as *mut c_void;
                    let fv = *(f as *const *const IBaseFilterVtbl);
                    let pv = *(p as *const *const IPinVtbl);
                    let mut iter = 0i64;
                    while !stop_c.load(Ordering::Acquire) {
                        let clk = MockClockCom::create(10_000_000 + iter * 1000);
                        ((*fv).SetSyncSource)(f, clk as *mut c_void);
                        let mut got_clk: *mut c_void = std::ptr::null_mut();
                        if ((*fv).GetSyncSource)(f, &mut got_clk) == S_OK && !got_clk.is_null() {
                            com_release(got_clk);
                        }
                        let mut pinfo: PIN_INFO = std::mem::zeroed();
                        if ((*pv).QueryPinInfo)(p, &mut pinfo) == S_OK && !pinfo.pFilter.is_null() {
                            com_release(pinfo.pFilter);
                        }
                        let mut finfo: FILTER_INFO = std::mem::zeroed();
                        if ((*fv).QueryFilterInfo)(f, &mut finfo) == S_OK && !finfo.pGraph.is_null() {
                            com_release(finfo.pGraph);
                        }
                        ((*fv).SetSyncSource)(f, std::ptr::null_mut());
                        com_release(clk as *mut c_void);
                        iter += 1;
                    }
                    com_release(p);
                    com_release(f);
                });

                let sink_state = Arc::new(InprocSinkState {
                    received_count: AtomicU32::new(0),
                    on_sample: None,
                    user_ctx: 0,
                });
                let sink = InprocSinkPinCom::create(Arc::clone(&sink_state));
                let mt = alloc_am_media_type(MEDIASUBTYPE_NV12, 640, 480, 60);

                for i in 0..40 {
                    assert_eq!(((*pin_vtbl).Connect)(out_pin, sink as *mut c_void, mt), S_OK);
                    assert_eq!(((*flt_vtbl).Run)(flt, 10_000_000), S_OK);
                    if i % 3 == 0 {
                        assert_eq!(((*flt_vtbl).Pause)(flt), S_OK);
                        assert_eq!(((*flt_vtbl).Run)(flt, 10_000_000), S_OK);
                    }
                    thread::sleep(Duration::from_millis(8));
                    assert_eq!(((*flt_vtbl).Stop)(flt), S_OK);
                    assert_eq!(((*pin_vtbl).Disconnect)(out_pin), S_OK);
                }
                free_am_media_type(mt);

                stop_clock_storm.store(true, Ordering::Release);
                storm_thread.join().expect("clock storm thread panicked");

                com_release(sink as *mut c_void);
                com_release(out_pin);
                com_release(flt);

                // Part 2: Concurrent QueryPinInfo vs Filter final Release (S2 resurrection immunity)
                for _ in 0..80 {
                    let f = VCamFilterCom::create() as *mut c_void;
                    let fv = *(f as *const *const IBaseFilterVtbl);
                    let mut p: *mut c_void = std::ptr::null_mut();
                    assert_eq!(((*fv).FindPin)(f, to_wide("Capture").as_ptr(), &mut p), S_OK);
                    let p_addr = p as usize;
                    let t = thread::spawn(move || {
                        let pin_ptr = p_addr as *mut c_void;
                        let pv = *(pin_ptr as *const *const IPinVtbl);
                        for _ in 0..32 {
                            let mut info: PIN_INFO = std::mem::zeroed();
                            if ((*pv).QueryPinInfo)(pin_ptr, &mut info) == S_OK && !info.pFilter.is_null() {
                                com_release(info.pFilter);
                            }
                        }
                        com_release(pin_ptr);
                    });
                    // Release filter concurrently with QueryPinInfo hammer
                    com_release(f);
                    t.join().expect("pin resurrection thread panicked");
                }

                vcam_dshow_set_shm_channel(std::ptr::null());
                assert_eq!(DllCanUnloadNow(), S_OK, "DirectShow COM refcount leak after storm");
            }
        }
    }
}
