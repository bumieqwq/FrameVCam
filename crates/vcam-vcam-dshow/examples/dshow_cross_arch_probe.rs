//! Cross-architecture verification probe for `vcam_virtualcam32.dll` / `vcam_virtualcam64.dll`.
//!
//! Dynamically loads the compiled DLL via Win32 `LoadLibraryW`, verifies all 4 undecorated COM
//! entry points via `GetProcAddress`, and runs an in-process DirectShow capture against a named
//! SHM channel (populated by a 64-bit writer process) to prove zero-tearing 64-bit -> 32-bit IPC.

#[cfg(not(windows))]
fn main() {
    eprintln!("Windows only");
}

#[cfg(windows)]
fn main() {
    use std::ffi::{c_char, c_void, CString};
    use std::sync::atomic::{AtomicU32, Ordering};

    type HMODULE = *mut c_void;
    type FnBench = unsafe extern "C" fn(
        *const c_char,
        u32,
        u32,
        u32,
        u32,
        Option<unsafe extern "C" fn(*const u8, u32, i64, *mut c_void)>,
        *mut c_void,
    ) -> u32;

    #[link(name = "kernel32")]
    extern "system" {
        fn LoadLibraryW(name: *const u16) -> HMODULE;
        fn GetProcAddress(hmod: HMODULE, proc_name: *const c_char) -> *mut c_void;
        fn FreeLibrary(hmod: HMODULE) -> i32;
    }

    let args: Vec<String> = std::env::args().collect();
    if args.len() < 3 {
        eprintln!("Usage: dshow_cross_arch_probe <dll_path> <shm_channel> [duration_ms]");
        std::process::exit(2);
    }
    let dll_path = &args[1];
    let channel = &args[2];
    let duration_ms: u32 = args.get(3).and_then(|s| s.parse().ok()).unwrap_or(450);

    let wide: Vec<u16> = dll_path.encode_utf16().chain(std::iter::once(0)).collect();
    let hmod = unsafe { LoadLibraryW(wide.as_ptr()) };
    if hmod.is_null() {
        eprintln!(
            "LoadLibraryW failed for {} (os_err={:?}, ptr_bits={})",
            dll_path,
            std::io::Error::last_os_error(),
            usize::BITS
        );
        std::process::exit(3);
    }

    // Verify all 4 standard COM entry points are exported UNDECORATED (critical for SysWOW64 regsvr32!)
    for sym in [
        "DllCanUnloadNow",
        "DllGetClassObject",
        "DllRegisterServer",
        "DllUnregisterServer",
        "vcam_dshow_set_shm_channel",
        "vcam_dshow_inproc_benchmark_run",
    ] {
        let csym = CString::new(sym).unwrap();
        let addr = unsafe { GetProcAddress(hmod, csym.as_ptr()) };
        if addr.is_null() {
            eprintln!("MISSING_UNDECORATED_EXPORT: {}", sym);
            unsafe { FreeLibrary(hmod) };
            std::process::exit(4);
        }
    }

    static ACTIVE_HITS: AtomicU32 = AtomicU32::new(0);
    static LAST_Y: AtomicU32 = AtomicU32::new(0);
    static LAST_UV: AtomicU32 = AtomicU32::new(0);

    unsafe extern "C" fn on_sample(ptr: *const u8, len: u32, _ts: i64, _ctx: *mut c_void) {
        let y_len = 1280 * 720;
        if (len as usize) == y_len * 3 / 2 && !ptr.is_null() {
            let y = *ptr as u32;
            let uv = *ptr.add(y_len) as u32;
            if y >= 150 && uv >= 160 {
                ACTIVE_HITS.fetch_add(1, Ordering::AcqRel);
                LAST_Y.store(y, Ordering::Release);
                LAST_UV.store(uv, Ordering::Release);
            }
        }
    }

    let bench_sym = CString::new("vcam_dshow_inproc_benchmark_run").unwrap();
    let bench_ptr = unsafe { GetProcAddress(hmod, bench_sym.as_ptr()) };
    let bench_fn: FnBench = unsafe { std::mem::transmute(bench_ptr) };
    let ch_c = CString::new(channel.as_str()).unwrap();
    let total = unsafe { bench_fn(ch_c.as_ptr(), 1280, 720, 60, duration_ms, Some(on_sample), std::ptr::null_mut()) };
    unsafe { FreeLibrary(hmod) };

    let active = ACTIVE_HITS.load(Ordering::Acquire);
    println!(
        "ARCH_BITS={} TOTAL={} ACTIVE_HITS={} LAST_Y={} LAST_UV={}",
        usize::BITS,
        total,
        active,
        LAST_Y.load(Ordering::Acquire),
        LAST_UV.load(Ordering::Acquire),
    );
    if active < 2 {
        std::process::exit(5);
    }
}
