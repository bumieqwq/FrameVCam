//! Windows Standalone DirectShow Virtual Camera (`vcam_virtualcam64.dll` — "VCam Virtual Camera").
//!
//! Architecture modeled on OBS Studio's standalone `win-dshow/virtualcam-module` (GPL-2.0+ -> GPL-3.0),
//! implemented in pure Rust with zero `strmbase` bloat and zero conflict with `OBS Virtual Camera`.
//! Reads native NV12 frames directly from `vcam-proto::shm::VcamShmVideoQueue`.

#[cfg(windows)]
pub mod com_defs;

#[cfg(not(windows))]
pub fn non_windows_stub() -> bool {
    true
}

#[cfg(windows)]
mod win_impl {
    use super::com_defs::*;
    use std::ffi::{c_char, c_void, CStr};
    use std::sync::atomic::{AtomicBool, AtomicI32, AtomicPtr, AtomicU32, Ordering};
    use std::sync::{Arc, Mutex, OnceLock};
    use std::thread::{self, JoinHandle};
    use std::time::{Duration, Instant};

    use vcam_proto::pixel::{
        nv12_to_rgb24_simd, transform_nv12_simd, CropSpec, OutputPixelFormat,
    };
    use vcam_proto::shm::{ShmPixelFormat, ShmReadOutcome, ShmVideoReader, DEFAULT_SHM_NAME};

    static DLL_INSTANCE: AtomicPtr<c_void> = AtomicPtr::new(std::ptr::null_mut());
    static ACTIVE_OBJECTS: AtomicU32 = AtomicU32::new(0);
    static SERVER_LOCKS: AtomicU32 = AtomicU32::new(0);
    static SHM_CHANNEL_OVERRIDE: OnceLock<Mutex<String>> = OnceLock::new();

    fn current_shm_channel() -> String {
        if let Some(m) = SHM_CHANNEL_OVERRIDE.get() {
            let s = m.lock().unwrap();
            if !s.is_empty() {
                return s.clone();
            }
        }
        DEFAULT_SHM_NAME.to_string()
    }

    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    pub enum NegotiatedPixFmt {
        Nv12,
        Yuy2,
        Rgb24,
    }

    impl NegotiatedPixFmt {
        fn subtype(self) -> GUID {
            match self {
                Self::Nv12 => MEDIASUBTYPE_NV12,
                Self::Yuy2 => MEDIASUBTYPE_YUY2,
                Self::Rgb24 => MEDIASUBTYPE_RGB24,
            }
        }

        fn from_subtype(g: &GUID) -> Option<Self> {
            if *g == MEDIASUBTYPE_NV12 {
                Some(Self::Nv12)
            } else if *g == MEDIASUBTYPE_YUY2 {
                Some(Self::Yuy2)
            } else if *g == MEDIASUBTYPE_RGB24 {
                Some(Self::Rgb24)
            } else {
                None
            }
        }

        fn sample_size(self, w: u32, h: u32) -> usize {
            let wu = w as usize;
            let hu = h as usize;
            match self {
                Self::Nv12 => wu * hu * 3 / 2,
                Self::Yuy2 => wu * hu * 2,
                Self::Rgb24 => wu * hu * 3,
            }
        }
    }

    #[derive(Debug, Clone, Copy)]
    struct FormatPreset {
        width: u32,
        height: u32,
        fps: u32,
        fmt: NegotiatedPixFmt,
    }

    const STANDARD_RESOLUTIONS: &[(u32, u32, u32)] = &[
        (1920, 1080, 60),
        (1280, 720, 60),
        (2560, 1440, 60),
        (3840, 2160, 60),
        (1080, 1920, 60),
        (720, 1280, 60),
        (848, 480, 60),
        (640, 480, 60),
    ];

    fn build_format_presets() -> Vec<FormatPreset> {
        let mut out = Vec::with_capacity(STANDARD_RESOLUTIONS.len() * 3);
        for &fmt in &[
            NegotiatedPixFmt::Nv12,
            NegotiatedPixFmt::Yuy2,
            NegotiatedPixFmt::Rgb24,
        ] {
            for &(w, h, fps) in STANDARD_RESOLUTIONS {
                out.push(FormatPreset {
                    width: w,
                    height: h,
                    fps,
                    fmt,
                });
            }
        }
        out
    }

    fn parse_video_media_type(pmt: *const AM_MEDIA_TYPE) -> Option<FormatPreset> {
        if pmt.is_null() {
            return None;
        }
        let mt = unsafe { &*pmt };
        if mt.majortype != MEDIATYPE_VIDEO || mt.formattype != FORMAT_VIDEOINFO {
            return None;
        }
        let fmt = NegotiatedPixFmt::from_subtype(&mt.subtype)?;
        if mt.pbFormat.is_null()
            || (mt.cbFormat as usize) < std::mem::size_of::<VIDEOINFOHEADER>()
        {
            return None;
        }
        let vih = unsafe { &*(mt.pbFormat as *const VIDEOINFOHEADER) };
        let w = vih.bmiHeader.biWidth;
        let h = vih.bmiHeader.biHeight.abs();
        if w < 16 || h < 16 || w > 3840 || h > 3840 || (w % 2 != 0) || (h % 2 != 0) {
            return None;
        }
        let fps = if vih.AvgTimePerFrame > 0 {
            ((10_000_000i64 / vih.AvgTimePerFrame).clamp(5, 120)) as u32
        } else {
            60
        };
        Some(FormatPreset {
            width: w as u32,
            height: h as u32,
            fps,
            fmt,
        })
    }

    // -----------------------------------------------------------------------
    // Pixel Conversion Helpers (NV12 -> NV12 / YUY2 / Bottom-Up BGR24 + Standby)
    // -----------------------------------------------------------------------
    fn fill_standby_frame(dst: &mut [u8], w: usize, h: usize, fmt: NegotiatedPixFmt) {
        match fmt {
            NegotiatedPixFmt::Nv12 => {
                let y_len = w * h;
                if dst.len() >= y_len + y_len / 2 {
                    dst[..y_len].fill(28);
                    dst[y_len..y_len + y_len / 2].fill(128);
                }
            }
            NegotiatedPixFmt::Yuy2 => {
                let need = w * h * 2;
                if dst.len() >= need {
                    for chunk in dst[..need].chunks_exact_mut(4) {
                        chunk[0] = 28;
                        chunk[1] = 128;
                        chunk[2] = 28;
                        chunk[3] = 128;
                    }
                }
            }
            NegotiatedPixFmt::Rgb24 => {
                let need = w * h * 3;
                if dst.len() >= need {
                    dst[..need].fill(24);
                }
            }
        }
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

    fn write_nv12_to_sample(
        src_nv12: &[u8],
        src_w: usize,
        src_h: usize,
        dst: &mut [u8],
        dst_w: usize,
        dst_h: usize,
        dst_fmt: NegotiatedPixFmt,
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
            NegotiatedPixFmt::Rgb24 => {
                let y = &fitted[..dst_w * dst_h];
                let uv = &fitted[dst_w * dst_h..dst_w * dst_h * 3 / 2];
                let Ok(rgb) = nv12_to_rgb24_simd(y, uv, dst_w, dst_w, dst_w, dst_h) else {
                    return false;
                };
                // DirectShow RGB24 with positive biHeight is bottom-up BGR24
                let row_bytes = dst_w * 3;
                for row in 0..dst_h {
                    let src_row = &rgb[(dst_h - 1 - row) * row_bytes..(dst_h - row) * row_bytes];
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
        filter_state: AtomicI32,
        graph_ptr: AtomicPtr<c_void>,
        sync_clock_ptr: AtomicPtr<c_void>,
        filter_name: Mutex<String>,
        active_format: Mutex<FormatPreset>,
        connection: Mutex<Option<PinConnection>>,
        worker_stop: Arc<AtomicBool>,
        worker_handle: Mutex<Option<JoinHandle<()>>>,
        parent_filter_com: AtomicPtr<c_void>,
    }

    impl VCamSharedState {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                filter_state: AtomicI32::new(STATE_STOPPED),
                graph_ptr: AtomicPtr::new(std::ptr::null_mut()),
                sync_clock_ptr: AtomicPtr::new(std::ptr::null_mut()),
                filter_name: Mutex::new(VCAM_FRIENDLY_NAME.to_string()),
                active_format: Mutex::new(FormatPreset {
                    width: 1920,
                    height: 1080,
                    fps: 60,
                    fmt: NegotiatedPixFmt::Nv12,
                }),
                connection: Mutex::new(None),
                worker_stop: Arc::new(AtomicBool::new(false)),
                worker_handle: Mutex::new(None),
                parent_filter_com: AtomicPtr::new(std::ptr::null_mut()),
            })
        }

        fn stop_streaming(&self) {
            self.worker_stop.store(true, Ordering::Release);
            if let Some(h) = self.worker_handle.lock().unwrap().take() {
                let _ = h.join();
            }
            if let Some(conn) = self.connection.lock().unwrap().as_ref() {
                if conn.allocator != 0 {
                    unsafe {
                        let alloc = conn.allocator as *mut c_void;
                        let vtbl = *(alloc as *const *const IMemAllocatorVtbl);
                        ((*vtbl).Decommit)(alloc);
                    }
                }
            }
            self.filter_state.store(STATE_STOPPED, Ordering::Release);
        }

        fn start_streaming(self: &Arc<Self>) -> HRESULT {
            if self.filter_state.load(Ordering::Acquire) == STATE_RUNNING {
                return S_OK;
            }
            let (mem_in, alloc, fmt) = {
                let conn_guard = self.connection.lock().unwrap();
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
                (conn.mem_input_pin, conn.allocator, *self.active_format.lock().unwrap())
            };

            unsafe {
                let alloc_ptr = alloc as *mut c_void;
                let vtbl = *(alloc_ptr as *const *const IMemAllocatorVtbl);
                let hr = ((*vtbl).Commit)(alloc_ptr);
                if hr < 0 {
                    com_release(mem_in as *mut c_void);
                    com_release(alloc_ptr);
                    return hr;
                }
            }

            self.worker_stop.store(false, Ordering::Release);
            let stop = Arc::clone(&self.worker_stop);
            let handle = thread::Builder::new()
                .name("vcam-dshow-push".to_string())
                .spawn(move || {
                    let mem_in_ptr = mem_in as *mut c_void;
                    let alloc_ptr = alloc as *mut c_void;
                    let alloc_vtbl = unsafe { *(alloc_ptr as *const *const IMemAllocatorVtbl) };
                    let in_vtbl = unsafe { *(mem_in_ptr as *const *const IMemInputPinVtbl) };

                    let mut reader: Option<ShmVideoReader> = None;
                    let mut last_seq = 0u64;
                    let mut shm_buf: Vec<u8> = Vec::new();
                    let mut last_standby_ts = Instant::now() - Duration::from_secs(1);
                    let frame_dur_100ns = (10_000_000i64 / (fmt.fps.max(1) as i64)).max(83_333);
                    let mut sample_idx = 0i64;
                    let w = fmt.width as usize;
                    let h = fmt.height as usize;
                    let sample_bytes = fmt.fmt.sample_size(fmt.width, fmt.height);

                    while !stop.load(Ordering::Acquire) {
                        if reader.is_none() {
                            let ch = current_shm_channel();
                            reader = ShmVideoReader::open(&ch).ok();
                        }

                        let outcome = if let Some(ref r) = reader {
                            r.wait_next_frame(last_seq, Duration::from_millis(30), &mut shm_buf)
                        } else {
                            thread::sleep(Duration::from_millis(30));
                            ShmReadOutcome::Inactive
                        };

                        if stop.load(Ordering::Acquire) {
                            break;
                        }

                        let mut active_meta = None;
                        match outcome {
                            ShmReadOutcome::Frame(meta) => {
                                last_seq = meta.seq;
                                active_meta = Some(meta);
                            }
                            ShmReadOutcome::Inactive => {
                                last_seq = 0;
                                if last_standby_ts.elapsed() < Duration::from_millis(66) {
                                    continue;
                                }
                                last_standby_ts = Instant::now();
                            }
                            ShmReadOutcome::Unchanged => {
                                continue;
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
                            thread::sleep(Duration::from_millis(5));
                            continue;
                        }

                        unsafe {
                            let s_vtbl = *(sample_ptr as *const *const IMediaSampleVtbl);
                            let mut dst_ptr: *mut u8 = std::ptr::null_mut();
                            let cap = ((*s_vtbl).GetSize)(sample_ptr) as usize;
                            if ((*s_vtbl).GetPointer)(sample_ptr, &mut dst_ptr) == S_OK
                                && !dst_ptr.is_null()
                                && cap >= sample_bytes
                            {
                                let dst_slice = std::slice::from_raw_parts_mut(dst_ptr, cap);
                                let wrote = if let Some(meta) = active_meta {
                                    if meta.format == ShmPixelFormat::Nv12 {
                                        write_nv12_to_sample(
                                            &shm_buf,
                                            meta.width as usize,
                                            meta.height as usize,
                                            dst_slice,
                                            w,
                                            h,
                                            fmt.fmt,
                                        )
                                    } else {
                                        fill_standby_frame(dst_slice, w, h, fmt.fmt);
                                        true
                                    }
                                } else {
                                    fill_standby_frame(dst_slice, w, h, fmt.fmt);
                                    true
                                };

                                if wrote {
                                    let t_start = sample_idx * frame_dur_100ns;
                                    let t_end = t_start + frame_dur_100ns;
                                    sample_idx += 1;
                                    ((*s_vtbl).SetActualDataLength)(sample_ptr, sample_bytes as LONG);
                                    ((*s_vtbl).SetSyncPoint)(sample_ptr, TRUE);
                                    ((*s_vtbl).SetTime)(sample_ptr, &t_start, &t_end);
                                    let recv_hr = ((*in_vtbl).Receive)(mem_in_ptr, sample_ptr);
                                    if recv_hr != S_OK {
                                        com_release(sample_ptr);
                                        break;
                                    }
                                }
                            }
                            com_release(sample_ptr);
                        }
                    }

                    unsafe {
                        com_release(mem_in_ptr);
                        com_release(alloc_ptr);
                    }
                })
                .expect("spawn vcam-dshow push thread");

            *self.worker_handle.lock().unwrap() = Some(handle);
            self.filter_state.store(STATE_RUNNING, Ordering::Release);
            S_OK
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
        if pin.shared.connection.lock().unwrap().is_some() {
            return VFW_E_ALREADY_CONNECTED;
        }

        let candidates: Vec<FormatPreset> = if let Some(req) = parse_video_media_type(pmt) {
            vec![req]
        } else {
            let mut v = vec![*pin.shared.active_format.lock().unwrap()];
            v.extend(build_format_presets());
            v
        };

        let recv_vtbl = *(receive_pin as *const *const IPinVtbl);
        for cand in candidates {
            let mt = alloc_am_media_type(
                cand.fmt.subtype(),
                cand.width as i32,
                cand.height as i32,
                cand.fps,
            );
            if mt.is_null() {
                return E_OUTOFMEMORY;
            }
            let hr = ((*recv_vtbl).ReceiveConnection)(receive_pin, this, mt);
            free_am_media_type(mt);
            if hr == S_OK {
                // Negotiate IMemInputPin & IMemAllocator
                let mut mem_in: *mut c_void = std::ptr::null_mut();
                let qi_hr = ((*recv_vtbl).base.QueryInterface)(receive_pin, &IID_IMEMINPUTPIN, &mut mem_in);
                if qi_hr != S_OK || mem_in.is_null() {
                    ((*recv_vtbl).Disconnect)(receive_pin);
                    return VFW_E_NO_ACCEPTABLE_TYPES;
                }
                let in_vtbl = *(mem_in as *const *const IMemInputPinVtbl);
                let mut alloc: *mut c_void = std::ptr::null_mut();
                let ga_hr = ((*in_vtbl).GetAllocator)(mem_in, &mut alloc);
                if ga_hr != S_OK || alloc.is_null() {
                    com_release(mem_in);
                    ((*recv_vtbl).Disconnect)(receive_pin);
                    return VFW_E_NO_ACCEPTABLE_TYPES;
                }
                let alloc_vtbl = *(alloc as *const *const IMemAllocatorVtbl);
                let req_props = ALLOCATOR_PROPERTIES {
                    cBuffers: 3,
                    cbBuffer: cand.fmt.sample_size(cand.width, cand.height) as LONG,
                    cbAlign: 16,
                    cbPrefix: 0,
                };
                let mut actual_props = ALLOCATOR_PROPERTIES::default();
                let sp_hr = ((*alloc_vtbl).SetProperties)(alloc, &req_props, &mut actual_props);
                if sp_hr < 0 {
                    com_release(alloc);
                    com_release(mem_in);
                    ((*recv_vtbl).Disconnect)(receive_pin);
                    return sp_hr;
                }
                let na_hr = ((*in_vtbl).NotifyAllocator)(mem_in, alloc, FALSE);
                if na_hr < 0 {
                    com_release(alloc);
                    com_release(mem_in);
                    ((*recv_vtbl).Disconnect)(receive_pin);
                    return na_hr;
                }

                com_add_ref(receive_pin);
                *pin.shared.active_format.lock().unwrap() = cand;
                *pin.shared.connection.lock().unwrap() = Some(PinConnection {
                    peer_pin: receive_pin as usize,
                    mem_input_pin: mem_in as usize,
                    allocator: alloc as usize,
                });
                return S_OK;
            }
        }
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
        let conn = pin.shared.connection.lock().unwrap().take();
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
        if let Some(c) = pin.shared.connection.lock().unwrap().as_ref() {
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
        if pin.shared.connection.lock().unwrap().is_none() {
            return VFW_E_NOT_CONNECTED;
        }
        let fmt = *pin.shared.active_format.lock().unwrap();
        let vih = CoTaskMemAlloc(std::mem::size_of::<VIDEOINFOHEADER>()) as *mut VIDEOINFOHEADER;
        if vih.is_null() {
            return E_OUTOFMEMORY;
        }
        fill_media_type(pmt, vih, fmt.fmt.subtype(), fmt.width as i32, fmt.height as i32, fmt.fps);
        S_OK
    }

    unsafe extern "system" fn pin_query_pin_info(this: *mut c_void, p_info: *mut PIN_INFO) -> HRESULT {
        if p_info.is_null() {
            return E_POINTER;
        }
        let pin = &*(this as *mut VCamPinCom);
        let filter_ptr = pin.shared.parent_filter_com.load(Ordering::Acquire);
        if !filter_ptr.is_null() {
            com_add_ref(filter_ptr);
        }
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
        _this: *mut c_void,
        pp_enum: *mut *mut c_void,
    ) -> HRESULT {
        if pp_enum.is_null() {
            return E_POINTER;
        }
        *pp_enum = EnumMediaTypesCom::create(build_format_presets(), 0) as *mut c_void;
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
        let Some(parsed) = parse_video_media_type(pmt) else {
            return VFW_E_TYPE_NOT_ACCEPTED;
        };
        *pin.shared.active_format.lock().unwrap() = parsed;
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
        let fmt = *pin.shared.active_format.lock().unwrap();
        let mt = alloc_am_media_type(fmt.fmt.subtype(), fmt.width as i32, fmt.height as i32, fmt.fps);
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
        *pi_count = (STANDARD_RESOLUTIONS.len() * 3) as i32;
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
        let mt = alloc_am_media_type(p.fmt.subtype(), p.width as i32, p.height as i32, p.fps);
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
            MaxOutputSize: SIZE { cx: 3840, cy: 2160 },
            OutputGranularityX: 2,
            OutputGranularityY: 2,
            StretchTapsX: 0,
            StretchTapsY: 0,
            ShrinkTapsX: 0,
            ShrinkTapsY: 0,
            MinFrameInterval: 83_333,    // 120 FPS
            MaxFrameInterval: 666_666,   // 15 FPS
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
            let mt = alloc_am_media_type(p.fmt.subtype(), p.width as i32, p.height as i32, p.fps);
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
            shared.parent_filter_com.store(raw as *mut c_void, Ordering::Release);
            raw
        }

        unsafe fn from_misc(this: *mut c_void) -> *mut Self {
            (this as *mut u8).sub(std::mem::offset_of!(Self, misc_vtbl)) as *mut Self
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
                boxed.shared.stop_streaming();
                boxed
                    .shared
                    .parent_filter_com
                    .store(std::ptr::null_mut(), Ordering::Release);
                let _ = pin_disconnect(boxed.pin as *mut c_void);
                VCamPinCom::release_impl(boxed.pin);
                let clk = boxed
                    .shared
                    .sync_clock_ptr
                    .swap(std::ptr::null_mut(), Ordering::AcqRel);
                if !clk.is_null() {
                    com_release(clk);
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
        f.shared.filter_state.store(STATE_PAUSED, Ordering::Release);
        S_OK
    }
    unsafe extern "system" fn flt_run(this: *mut c_void, _t_start: REFERENCE_TIME) -> HRESULT {
        let f = &*(this as *mut VCamFilterCom);
        f.shared.start_streaming()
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
        *p_state = f.shared.filter_state.load(Ordering::Acquire);
        S_OK
    }
    unsafe extern "system" fn flt_set_sync_source(this: *mut c_void, p_clock: *mut c_void) -> HRESULT {
        let f = &*(this as *mut VCamFilterCom);
        if !p_clock.is_null() {
            com_add_ref(p_clock);
        }
        let old = f.shared.sync_clock_ptr.swap(p_clock, Ordering::AcqRel);
        if !old.is_null() {
            com_release(old);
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
        let clk = f.shared.sync_clock_ptr.load(Ordering::Acquire);
        if !clk.is_null() {
            com_add_ref(clk);
        }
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
        let name = f.shared.filter_name.lock().unwrap().clone();
        let wide = to_wide(&name);
        let mut buf = [0u16; 128];
        let n = wide.len().min(128);
        buf[..n].copy_from_slice(&wide[..n]);
        let g = f.shared.graph_ptr.load(Ordering::Acquire);
        if !g.is_null() {
            com_add_ref(g);
        }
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
        f.shared.graph_ptr.store(p_graph, Ordering::Release);
        if !p_name.is_null() {
            let mut len = 0usize;
            while *p_name.add(len) != 0 && len < 127 {
                len += 1;
            }
            let s = String::from_utf16_lossy(std::slice::from_raw_parts(p_name, len));
            *f.shared.filter_name.lock().unwrap() = s;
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
        *pp_vendor = alloc_co_wide_str("VCam Project");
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
                    clsMinorType: &MEDIASUBTYPE_RGB24,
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
    #[no_mangle]
    pub unsafe extern "C" fn vcam_dshow_set_shm_channel(name: *const c_char) {
        let s = if name.is_null() {
            DEFAULT_SHM_NAME.to_string()
        } else {
            CStr::from_ptr(name)
                .to_str()
                .unwrap_or(DEFAULT_SHM_NAME)
                .to_string()
        };
        let m = SHM_CHANNEL_OVERRIDE.get_or_init(|| Mutex::new(DEFAULT_SHM_NAME.to_string()));
        *m.lock().unwrap() = s;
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
            *ps = *s.t_start.lock().unwrap();
        }
        if !pe.is_null() {
            *pe = *s.t_end.lock().unwrap();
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
            *s.t_start.lock().unwrap() = *ps;
        }
        if !pe.is_null() {
            *s.t_end.lock().unwrap() = *pe;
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

                // Verify IAMStreamConfig supports 4K, 2K, 1080p, 720p, and Portrait 1080x1920 in NV12/YUY2/RGB24
                let mut sc: *mut c_void = std::ptr::null_mut();
                assert_eq!(
                    ((*pin_vtbl).base.QueryInterface)(pin, &IID_IAMSTREAMCONFIG, &mut sc),
                    S_OK
                );
                let sc_vtbl = *(sc as *const *const IAMStreamConfigVtbl);
                let mut count = 0i32;
                let mut sz = 0i32;
                assert_eq!(((*sc_vtbl).GetNumberOfCapabilities)(sc, &mut count, &mut sz), S_OK);
                assert_eq!(count, (STANDARD_RESOLUTIONS.len() * 3) as i32);
                assert_eq!(sz as usize, std::mem::size_of::<VIDEO_STREAM_CONFIG_CAPS>());

                let mut seen_4k_nv12 = false;
                let mut seen_portrait_nv12 = false;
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
                    free_am_media_type(pmt);
                }
                assert!(seen_4k_nv12 && seen_portrait_nv12);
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

        #[test]
        fn gate_d_directshow_inproc_pin_receive_4k_nv12_and_disconnect() {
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
                    320,
                    Some(on_sample),
                    log_ptr as *mut c_void,
                )
            });

            // Push 5 distinct 4K NV12 frames then disconnect -> verify active frame + charcoal standby
            let y_len = 3840 * 2160;
            let mut nv12 = vec![0u8; y_len + y_len / 2];
            for i in 0u8..5 {
                nv12[..y_len].fill(100 + i * 20);
                nv12[y_len..].fill(140 + i * 5);
                writer
                    .write_frame(&nv12, 3840, 2160, 60, 1, ShmPixelFormat::Nv12, 0, false, (i as u64 + 1) * 16_666_666)
                    .expect("write 4k");
                thread::sleep(Duration::from_millis(22));
            }
            writer.set_inactive();
            let total_received = runner.join().expect("runner thread");
            assert!(total_received >= 4, "expected >=4 DirectShow samples, got {}", total_received);

            let samples = log.samples.lock().unwrap();
            let got_active = samples.iter().any(|&(len, y, uv)| len as usize == y_len * 3 / 2 && y >= 100 && uv >= 140);
            let got_standby = samples.iter().any(|&(len, y, uv)| len as usize == y_len * 3 / 2 && y == 28 && uv == 128);
            assert!(got_active, "DirectShow sink never received active 4K NV12 frame: {:?}", &*samples);
            assert!(got_standby, "DirectShow sink did not switch to standby after disconnect: {:?}", &*samples);
        }
    }
}
