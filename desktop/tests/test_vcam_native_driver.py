"""Gate D unit tests: Windows standalone vcam_virtualcam64.dll DirectShow COM filter & Desktop native 'vcam' backend."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from vcam_desktop.config import AppConfig
from vcam_desktop.media.vcam_output import (
    VCAM_DEFAULT_SHM_CHANNEL,
    VCAM_DEVICE_DISPLAY_NAME,
    VCAM_DSHOW_CLSID,
    VCAM_VIRTUALCAM_SHM_CHANNEL,
    VirtualCamOutput,
    backend_resolution_warning,
    detect_available_backends,
    find_built_vcam_driver_dll,
    find_built_vcam_driver_dll_32,
    is_vcam_native_driver_32_registered,
    is_vcam_native_driver_registered,
    preferred_native_format_for_backend,
)
from vcam_desktop.rust_bridge import get_rust_core, rust_enabled
from vcam_desktop.ui.main_window import MainWindow

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _app() -> QApplication:
    inst = QApplication.instance()
    return inst if isinstance(inst, QApplication) else QApplication([])


@pytest.mark.skipif(sys.platform != "win32", reason="Windows standalone DirectShow DLL test")
def test_gate_d_compiled_vcam_virtualcam64_dll_exports_and_inproc_4k_capture() -> None:
    dll_path = find_built_vcam_driver_dll()
    if dll_path is None:
        pytest.skip("vcam_virtualcam64.dll not built yet")
    if not rust_enabled():
        pytest.skip("Rust vcam_core SHM writer required")

    dll = ctypes.WinDLL(str(dll_path))
    for sym in (
        "DllGetClassObject",
        "DllCanUnloadNow",
        "DllRegisterServer",
        "DllUnregisterServer",
        "vcam_dshow_set_shm_channel",
        "vcam_dshow_inproc_benchmark_run",
    ):
        assert hasattr(dll, sym), f"Missing COM/DirectShow export: {sym}"

    # Real in-process DirectShow COM FilterGraph (IPin -> IMemInputPin) loopback at 1920x1080@60 NV12 (no UAC needed!)
    ch = f"VCamPyDShowLoop_{os.getpid()}"
    rc = get_rust_core()
    assert rc is not None
    writer = rc.RustShmVideoWriter(ch)

    received: list[tuple[int, int, int]] = []
    CB_TYPE = ctypes.CFUNCTYPE(None, ctypes.POINTER(ctypes.c_uint8), ctypes.c_uint32, ctypes.c_int64, ctypes.c_void_p)

    @CB_TYPE
    def _on_sample(ptr, length, _ts, _ctx):
        if length >= 1920 * 1080 + 1:
            received.append((int(length), int(ptr[0]), int(ptr[1920 * 1080])))

    run_fn = dll.vcam_dshow_inproc_benchmark_run
    run_fn.argtypes = [
        ctypes.c_char_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        CB_TYPE,
        ctypes.c_void_p,
    ]
    run_fn.restype = ctypes.c_uint32

    total_box = [0]

    def _dshow_runner() -> None:
        total_box[0] = int(run_fn(ch.encode("utf-8"), 1920, 1080, 60, 260, _on_sample, None))

    th = threading.Thread(target=_dshow_runner, daemon=True)
    th.start()

    y_len = 1920 * 1080
    nv12 = np.empty(y_len * 3 // 2, dtype=np.uint8)
    for i in range(6):
        nv12[:y_len] = 110 + i * 15
        nv12[y_len:] = 150 + i * 3
        writer.write_frame(nv12, 1920, 1080, 60, 1, "nv12", 0, False, time.monotonic_ns())
        time.sleep(0.02)
    writer.set_inactive()
    th.join(timeout=3.0)

    assert total_box[0] >= 4
    assert any(length == y_len * 3 // 2 and y >= 110 and uv >= 150 for length, y, uv in received)
    # SMPTE TV No-Signal standby card: bar 0 (75% Silver-White) at (0,0) has Y=180, U=128
    assert any(length == y_len * 3 // 2 and y == 180 and uv == 128 for length, y, uv in received)


@pytest.mark.skipif(not rust_enabled(), reason="Rust vcam_core SHM writer required")
def test_gate_d_virtual_cam_output_native_vcam_backend_and_mainwindow_controls() -> None:
    assert VCAM_DSHOW_CLSID.startswith("{") and VCAM_DSHOW_CLSID.endswith("}")
    assert preferred_native_format_for_backend("vcam") == ["nv12"]
    assert backend_resolution_warning("vcam", 3840, 2160) is None
    if sys.platform == "win32":
        assert "vcam" in detect_available_backends()

    ch = f"VCamOutTest_{os.getpid()}"
    vcam = VirtualCamOutput(shm_channel=ch)
    info = vcam.open(width=1280, height=720, fps=60, preferred_backend="vcam")
    try:
        assert VCAM_DEVICE_DISPLAY_NAME in info and "NV12" in info
        assert vcam.is_open is True
        assert vcam.pixel_format == "nv12"

        rc = get_rust_core()
        assert rc is not None
        reader = rc.RustShmVideoReader(ch)

        # Send RGB24 -> automatically converted to NV12 and pushed to SHM
        rgb = np.full((720, 1280, 3), 180, dtype=np.uint8)
        vcam.send(rgb)
        status, meta, out = reader.wait_next_frame(0, 100)
        assert status == "frame" and meta is not None and out is not None
        assert (meta["width"], meta["height"]) == (1280, 720)
        assert meta["format"] == "nv12"

        # set_inactive() immediately clears SHM state
        vcam.set_inactive()
        status2, _, _ = reader.wait_next_frame(meta["seq"], 50)
        assert status2 == "inactive"
    finally:
        vcam.close()
    assert vcam.is_open is False

    # Verify MainWindow wires OBS SHM direct button cleanly (and zero-emoji compliance)
    _app()
    win = MainWindow(config=AppConfig(port=0))
    try:
        assert "FrameVCam" in win.windowTitle()
        assert hasattr(win, "_obs_shm_btn")
        assert hasattr(win, "_obs_plugin_btn")
        win._toggle_obs_shm_direct()
        assert win._obs_shm_running is True
        win._stop_obs_shm_direct()
        assert win._obs_shm_running is False
    finally:
        win.close()


@pytest.mark.skipif(not rust_enabled(), reason="Rust vcam_core SHM writer required")
def test_gate_c1_dual_channel_isolation_and_stale_driver_detection(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert VCAM_VIRTUALCAM_SHM_CHANNEL != VCAM_DEFAULT_SHM_CHANNEL

    # Verify stale InprocServer32 path (e.g. deleted portable directory) is reported as NOT registered
    missing_dll = tmp_path / "deleted_portable" / "vcam_virtualcam64.dll"
    monkeypatch.setattr(
        "vcam_desktop.media.vcam_output.get_registered_vcam_driver_path",
        lambda: missing_dll,
    )
    assert is_vcam_native_driver_registered() is False

    existing_dll = tmp_path / "vcam_virtualcam64.dll"
    existing_dll.write_bytes(b"MZ")
    monkeypatch.setattr(
        "vcam_desktop.media.vcam_output.get_registered_vcam_driver_path",
        lambda: existing_dll,
    )
    if sys.platform == "win32":
        assert is_vcam_native_driver_registered() is True

    # Verify VirtualCamOutput and OBS SHM direct writer operate on isolated channels without interference
    ch_obs = f"VCamDualObs_{os.getpid()}"
    ch_vcam = f"VCamDualCam_{os.getpid()}"
    rc = get_rust_core()
    assert rc is not None
    obs_writer = rc.RustShmVideoWriter(ch_obs)
    obs_reader = rc.RustShmVideoReader(ch_obs)
    vcam = VirtualCamOutput(shm_channel=ch_vcam)
    vcam.open(width=640, height=480, fps=30, preferred_backend="vcam")
    vcam_reader = rc.RustShmVideoReader(ch_vcam)
    try:
        nv12_obs = np.full(640 * 480 * 3 // 2, 0x33, dtype=np.uint8)
        obs_writer.write_frame(nv12_obs, 640, 480, 30, 1, "nv12", 0, False, time.monotonic_ns())
        vcam.send(np.full((480, 640, 3), 200, dtype=np.uint8))

        # Stopping OBS channel must NOT deactivate VirtualCamOutput channel
        obs_writer.set_inactive()
        st_obs, _, _ = obs_reader.wait_next_frame(0, 30)
        st_cam, meta_cam, _ = vcam_reader.wait_next_frame(0, 100)
        assert st_obs == "inactive"
        assert st_cam == "frame" and meta_cam is not None
    finally:
        vcam.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DirectShow COM FilterGraph integration test")
def test_gate_c1_compiled_dll_chromium_sink_no_allocator_and_five_formats_sample_grabber() -> None:
    """Zero-UAC real COM test against freshly compiled vcam_virtualcam64.dll:
    1) Chromium SinkInputPin returning VFW_E_NO_ALLOCATOR connects via CLSID_MemoryAllocator and streams frames.
    2) Real Windows IGraphBuilder + ICaptureGraphBuilder2 + SampleGrabber renders NV12, YUY2, I420, RGB24, RGB32.
    """
    import ctypes.wintypes as wt

    dll_path = find_built_vcam_driver_dll()
    if dll_path is None:
        pytest.skip("vcam_virtualcam64.dll not built yet")

    ole32 = ctypes.windll.ole32
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wt.DWORD]
    ole32.CoInitializeEx(None, 0)
    ole32.CLSIDFromString.argtypes = [wt.LPCWSTR, ctypes.c_void_p]
    ole32.CoCreateInstance.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wt.DWORD),
            ("Data2", wt.WORD),
            ("Data3", wt.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

        @classmethod
        def from_str(cls, s: str) -> "GUID":
            g = cls()
            ole32.CLSIDFromString(s, ctypes.byref(g))
            return g

        def __eq__(self, other: object) -> bool:
            return isinstance(other, GUID) and bytes(self) == bytes(other)

    class AM_MEDIA_TYPE(ctypes.Structure):
        _fields_ = [
            ("majortype", GUID),
            ("subtype", GUID),
            ("bFixedSizeSamples", wt.BOOL),
            ("bTemporalCompression", wt.BOOL),
            ("lSampleSize", wt.ULONG),
            ("formattype", GUID),
            ("pUnk", ctypes.c_void_p),
            ("cbFormat", wt.ULONG),
            ("pbFormat", ctypes.c_void_p),
        ]

    def _release(ptr: int | None) -> None:
        if not ptr:
            return
        vtbl = ctypes.cast(ctypes.c_void_p.from_address(ptr).value, ctypes.POINTER(ctypes.c_void_p))
        ctypes.WINFUNCTYPE(wt.ULONG, ctypes.c_void_p)(vtbl[2])(ptr)

    def _qi(ptr: int, iid_str: str) -> tuple[int, int]:
        vtbl = ctypes.cast(ctypes.c_void_p.from_address(ptr).value, ctypes.POINTER(ctypes.c_void_p))
        out = ctypes.c_void_p()
        hr = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
        )(vtbl[0])(ptr, ctypes.byref(GUID.from_str(iid_str)), ctypes.byref(out))
        return hr, int(out.value or 0)

    def _co_create(clsid_str: str, iid_str: str) -> int:
        out = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(
            ctypes.byref(GUID.from_str(clsid_str)),
            None,
            1,
            ctypes.byref(GUID.from_str(iid_str)),
            ctypes.byref(out),
        )
        assert hr == 0 and out.value
        return int(out.value)

    dll = ctypes.WinDLL(str(dll_path))
    dll.DllGetClassObject.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    dll.DllGetClassObject.restype = ctypes.c_long

    IID_IClassFactory = "{00000001-0000-0000-C000-000000000046}"
    IID_IBaseFilter = "{56a86895-0ad4-11ce-b03a-0020af0ba770}"
    IID_IGraphBuilder = "{56a868a9-0ad4-11ce-b03a-0020af0ba770}"
    IID_IMediaControl = "{56a868b1-0ad4-11ce-b03a-0020af0ba770}"
    IID_ICaptureGraphBuilder2 = "{93E5A4E0-2D50-11d2-ABFA-00A0C9C6E38D}"
    IID_ISampleGrabber = "{6B652FFF-11FE-4fce-92AD-0266B5D7C78F}"
    CLSID_FilterGraph = "{e436ebb3-524f-11ce-9f53-0020af0ba770}"
    CLSID_CaptureGraphBuilder2 = "{BF87B6E1-8C27-11d0-B3F0-00AA003761C5}"
    CLSID_NullRenderer = "{C1F400A4-3F08-11d3-9F0B-006008039E37}"
    CLSID_SampleGrabber = "{C1F400A0-3F08-11d3-9F0B-006008039E37}"

    def _create_vcam_filter() -> int:
        cf = ctypes.c_void_p()
        hr = dll.DllGetClassObject(
            ctypes.byref(GUID.from_str(VCAM_DSHOW_CLSID)),
            ctypes.byref(GUID.from_str(IID_IClassFactory)),
            ctypes.byref(cf),
        )
        assert hr == 0 and cf.value
        cf_vtbl = ctypes.cast(ctypes.c_void_p.from_address(cf.value).value, ctypes.POINTER(ctypes.c_void_p))
        flt = ctypes.c_void_p()
        hr2 = ctypes.WINFUNCTYPE(
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )(cf_vtbl[3])(cf.value, None, ctypes.byref(GUID.from_str(IID_IBaseFilter)), ctypes.byref(flt))
        _release(cf.value)
        assert hr2 == 0 and flt.value
        return int(flt.value)

    # Part A: Chromium SinkInputPin (GetAllocator -> VFW_E_NO_ALLOCATOR) directly against compiled DLL
    IID_IUnknown_g = GUID.from_str("{00000000-0000-0000-C000-000000000046}")
    IID_IPin_g = GUID.from_str("{56a86891-0ad4-11ce-b03a-0020af0ba770}")
    IID_IMemInputPin_g = GUID.from_str("{56a8689d-0ad4-11ce-b03a-0020af0ba770}")
    VFW_E_NO_ALLOCATOR = -2147220982

    class _ChromeSinkPin(ctypes.Structure):
        _fields_ = [("pin_vtbl", ctypes.c_void_p), ("mi_vtbl", ctypes.c_void_p)]

    sink = _ChromeSinkPin()
    sink_pin_addr = ctypes.addressof(sink)
    sink_mi_addr = sink_pin_addr + ctypes.sizeof(ctypes.c_void_p)
    trace: list[str] = []
    recv_samples = [0]

    QI_T = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
    ADD_T = ctypes.WINFUNCTYPE(wt.ULONG, ctypes.c_void_p)
    CONN_T = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
    NOARG_T = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)
    PTR_T = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)
    NOTIFY_T = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, wt.BOOL)
    SEG_T = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_int64, ctypes.c_int64, ctypes.c_double)
    RECVM_T = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, wt.LONG, ctypes.c_void_p)

    def _c_qi(_t, riid, ppv):
        g = riid.contents
        if g == IID_IUnknown_g or g == IID_IPin_g:
            ppv[0] = sink_pin_addr
            return 0
        if g == IID_IMemInputPin_g:
            ppv[0] = sink_mi_addr
            return 0
        ppv[0] = 0
        return -2147467262

    def _c_get_alloc(_t, pp):
        trace.append("GetAllocator->VFW_E_NO_ALLOCATOR")
        ctypes.cast(pp, ctypes.POINTER(ctypes.c_void_p))[0] = 0
        return VFW_E_NO_ALLOCATOR

    def _c_notify(_t, alloc, _ro):
        assert alloc
        trace.append("NotifyAllocator->S_OK")
        return 0

    def _c_recv(_t, _sample):
        recv_samples[0] += 1
        return 0

    pin_fns = [
        QI_T(_c_qi), ADD_T(lambda _: 2), ADD_T(lambda _: 1),
        CONN_T(lambda *_: -2147467263), CONN_T(lambda *_: 0), NOARG_T(lambda _: 0),
        PTR_T(lambda *_: -2147467263), PTR_T(lambda *_: -2147467263), PTR_T(lambda *_: -2147467263),
        PTR_T(lambda _, p: (ctypes.cast(p, ctypes.POINTER(ctypes.c_int)).__setitem__(0, 0) or 0)),
        PTR_T(lambda *_: -2147467263), PTR_T(lambda *_: 0), PTR_T(lambda *_: -2147467263),
        CONN_T(lambda *_: -2147467263), NOARG_T(lambda _: 0), NOARG_T(lambda _: 0),
        NOARG_T(lambda _: 0), SEG_T(lambda *_: 0),
    ]
    mi_fns = [
        QI_T(_c_qi), ADD_T(lambda _: 2), ADD_T(lambda _: 1),
        PTR_T(_c_get_alloc), NOTIFY_T(_c_notify), PTR_T(lambda *_: -2147467263),
        PTR_T(_c_recv), RECVM_T(lambda *_: 0), NOARG_T(lambda _: 1),
    ]
    pin_vtbl_arr = (ctypes.c_void_p * len(pin_fns))(*[ctypes.cast(f, ctypes.c_void_p).value for f in pin_fns])
    mi_vtbl_arr = (ctypes.c_void_p * len(mi_fns))(*[ctypes.cast(f, ctypes.c_void_p).value for f in mi_fns])
    sink.pin_vtbl = ctypes.addressof(pin_vtbl_arr)
    sink.mi_vtbl = ctypes.addressof(mi_vtbl_arr)

    flt = _create_vcam_filter()
    fvtbl = ctypes.cast(ctypes.c_void_p.from_address(flt).value, ctypes.POINTER(ctypes.c_void_p))
    out_pin = ctypes.c_void_p()
    assert ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wt.LPCWSTR, ctypes.POINTER(ctypes.c_void_p))(fvtbl[11])(
        flt, "Capture", ctypes.byref(out_pin)
    ) == 0
    pvtbl = ctypes.cast(ctypes.c_void_p.from_address(out_pin.value).value, ctypes.POINTER(ctypes.c_void_p))
    conn_hr = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(pvtbl[3])(
        out_pin.value, sink_pin_addr, None
    )
    assert conn_hr == 0, f"Chromium SinkPin connect failed: hr=0x{conn_hr & 0xffffffff:08x}, trace={trace}"
    assert trace == ["GetAllocator->VFW_E_NO_ALLOCATOR", "NotifyAllocator->S_OK"]
    assert ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_int64)(fvtbl[6])(flt, 0) == 0
    time.sleep(0.22)
    assert ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(fvtbl[4])(flt) == 0
    assert ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(pvtbl[5])(out_pin.value) == 0
    assert recv_samples[0] >= 2
    _release(out_pin.value)
    _release(flt)

    # Part B: Real Windows ICaptureGraphBuilder2 + SampleGrabber across ALL FIVE pixel formats!
    PIN_CATEGORY_CAPTURE = GUID.from_str("{fb6c4281-0353-11d1-905f-0000c0cc16ba}")
    MEDIATYPE_Video = GUID.from_str("{73646976-0000-0010-8000-00AA00389B71}")
    subtypes = [
        ("NV12", "{3231564e-0000-0010-8000-00AA00389B71}"),
        ("YUY2", "{32595559-0000-0010-8000-00AA00389B71}"),
        ("I420", "{30323449-0000-0010-8000-00AA00389B71}"),
        ("RGB24", "{e436eb7d-524f-11ce-9f53-0020af0ba770}"),
        ("RGB32", "{e436eb7e-524f-11ce-9f53-0020af0ba770}"),
    ]
    for fmt_name, sub_guid in subtypes:
        graph = _co_create(CLSID_FilterGraph, IID_IGraphBuilder)
        cap = _co_create(CLSID_CaptureGraphBuilder2, IID_ICaptureGraphBuilder2)
        cvtbl = ctypes.cast(ctypes.c_void_p.from_address(cap).value, ctypes.POINTER(ctypes.c_void_p))
        ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(cvtbl[3])(cap, graph)
        gvtbl = ctypes.cast(ctypes.c_void_p.from_address(graph).value, ctypes.POINTER(ctypes.c_void_p))
        add_filter = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, wt.LPCWSTR)(gvtbl[3])

        src = _create_vcam_filter()
        sg = _co_create(CLSID_SampleGrabber, IID_IBaseFilter)
        nr = _co_create(CLSID_NullRenderer, IID_IBaseFilter)
        assert add_filter(graph, src, "FrameVCam") == 0
        assert add_filter(graph, sg, "SG") == 0
        assert add_filter(graph, nr, "NR") == 0

        _, isg = _qi(sg, IID_ISampleGrabber)
        isgvtbl = ctypes.cast(ctypes.c_void_p.from_address(isg).value, ctypes.POINTER(ctypes.c_void_p))
        mt = AM_MEDIA_TYPE()
        mt.majortype = MEDIATYPE_Video
        mt.subtype = GUID.from_str(sub_guid)
        assert ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(AM_MEDIA_TYPE))(isgvtbl[4])(
            isg, ctypes.byref(mt)
        ) == 0
        assert ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wt.BOOL)(isgvtbl[6])(isg, 1) == 0

        rhr = ctypes.WINFUNCTYPE(
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.POINTER(GUID),
            ctypes.POINTER(GUID),
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        )(cvtbl[7])(cap, ctypes.byref(PIN_CATEGORY_CAPTURE), ctypes.byref(MEDIATYPE_Video), src, sg, nr)
        assert rhr >= 0, f"RenderStream failed for {fmt_name}: hr=0x{rhr & 0xffffffff:08x}"

        _, mc = _qi(graph, IID_IMediaControl)
        mcvtbl = ctypes.cast(ctypes.c_void_p.from_address(mc).value, ctypes.POINTER(ctypes.c_void_p))
        assert ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(mcvtbl[7])(mc) >= 0
        time.sleep(0.20)
        buf_sz = ctypes.c_long(0)
        ghr = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_long), ctypes.c_void_p)(
            isgvtbl[7]
        )(isg, ctypes.byref(buf_sz), None)
        ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(mcvtbl[9])(mc)
        assert ghr == 0 and buf_sz.value > 0, f"SampleGrabber got no frame for {fmt_name}: hr=0x{ghr & 0xffffffff:08x}"
        for ptr in (mc, isg, nr, sg, src, cap, graph):
            _release(ptr)


def _parse_pe_machine_and_exports(dll_path: Path) -> tuple[int, int, list[str]]:
    """Minimal zero-dependency PE32/PE32+ header & export-name parser."""
    data = dll_path.read_bytes()
    assert data[:2] == b"MZ", f"Invalid DOS header in {dll_path}"
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    assert data[pe_off : pe_off + 4] == b"PE\x00\x00", f"Invalid PE signature in {dll_path}"

    machine, num_sections, _, _, _, opt_size, _ = struct.unpack_from("<HHIIIHH", data, pe_off + 4)
    opt_off = pe_off + 24
    opt_magic = struct.unpack_from("<H", data, opt_off)[0]
    # Export DataDirectory entry 0 is at opt_off + 96 (PE32) or opt_off + 112 (PE32+)
    dd_off = opt_off + (96 if opt_magic == 0x10B else 112)
    export_rva, export_size = struct.unpack_from("<II", data, dd_off)
    if export_rva == 0 or export_size == 0:
        return machine, opt_magic, []

    sec_off = opt_off + opt_size
    sections: list[tuple[int, int, int]] = []
    for i in range(num_sections):
        off = sec_off + i * 40
        vsize, vaddr, rsize, rptr = struct.unpack_from("<IIII", data, off + 8)
        sections.append((vaddr, max(vsize, rsize), rptr))

    def _rva_to_off(rva: int) -> int:
        for vaddr, span, rptr in sections:
            if vaddr <= rva < vaddr + span:
                return rptr + (rva - vaddr)
        raise AssertionError(f"RVA 0x{rva:x} not mapped in any section")

    exp_off = _rva_to_off(export_rva)
    num_names = struct.unpack_from("<I", data, exp_off + 24)[0]
    names_rva = struct.unpack_from("<I", data, exp_off + 32)[0]
    names_off = _rva_to_off(names_rva)
    exports: list[str] = []
    for i in range(num_names):
        name_rva = struct.unpack_from("<I", data, names_off + i * 4)[0]
        str_off = _rva_to_off(name_rva)
        end = data.index(b"\x00", str_off)
        exports.append(data[str_off:end].decode("ascii"))
    return machine, opt_magic, exports


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 32-bit WOW64 DirectShow driver test")
def test_gate_c2_compiled_32bit_dll_pe_exports_and_cross_arch_64_to_32_shm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate C2: verify 32-bit WOW64 stale-path detection, PE32 undecorated COM exports,
    and real 64-bit Python -> 32-bit x86 DLL shared-memory DirectShow capture."""
    # 1) Stale WOW64 InprocServer32 path check
    missing_32 = tmp_path / "deleted_portable" / "vcam_virtualcam32.dll"
    monkeypatch.setattr(
        "vcam_desktop.media.vcam_output.get_registered_vcam_driver_path_32",
        lambda: missing_32,
    )
    assert is_vcam_native_driver_32_registered() is False

    existing_32 = tmp_path / "vcam_virtualcam32.dll"
    existing_32.write_bytes(b"MZ")
    monkeypatch.setattr(
        "vcam_desktop.media.vcam_output.get_registered_vcam_driver_path_32",
        lambda: existing_32,
    )
    assert is_vcam_native_driver_32_registered() is True

    # 2) PE32 machine type (0x014C x86) + unique undecorated COM export table
    dll32 = find_built_vcam_driver_dll_32()
    if dll32 is None:
        pytest.skip("vcam_virtualcam32.dll not built yet")

    machine, opt_magic, exports = _parse_pe_machine_and_exports(dll32)
    assert machine == 0x014C, f"Expected x86 PE32 machine 0x014C, got 0x{machine:04x}"
    assert opt_magic == 0x010B, f"Expected PE32 optional header 0x010B, got 0x{opt_magic:04x}"
    assert len(exports) == len(set(exports)), f"Duplicate exports detected in {dll32}: {exports}"
    for req in (
        "DllCanUnloadNow",
        "DllGetClassObject",
        "DllRegisterServer",
        "DllUnregisterServer",
        "vcam_dshow_set_shm_channel",
        "vcam_dshow_inproc_benchmark_run",
    ):
        assert req in exports, f"Missing undecorated COM export {req!r} in {exports}"
    assert not any("@" in sym for sym in exports), f"Unexpected stdcall-decorated exports: {exports}"

    # 3) Real 64-bit RustShmVideoWriter -> 32-bit x86 probe loading vcam_virtualcam32.dll
    repo_root = Path(__file__).resolve().parents[2]
    probe32 = repo_root / "target" / "i686-pc-windows-msvc" / "release" / "examples" / "dshow_cross_arch_probe.exe"
    if not probe32.is_file() or not rust_enabled():
        return

    rc = get_rust_core()
    assert rc is not None
    ch = f"VCamPyX86Cross_{os.getpid()}"
    writer = rc.RustShmVideoWriter(ch)
    y_len = 1280 * 720
    nv12 = np.empty(y_len * 3 // 2, dtype=np.uint8)
    nv12[:y_len] = 195
    nv12[y_len:] = 176
    writer.write_frame(nv12, 1280, 720, 60, 1, "nv12", 0, False, time.monotonic_ns())

    proc = subprocess.Popen(
        [str(probe32), str(dll32), ch, "450"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for i in range(10):
            nv12[:y_len] = 195 + (i % 10)
            nv12[y_len:] = 176 + (i % 8)
            writer.write_frame(nv12, 1280, 720, 60, 1, "nv12", 0, False, time.monotonic_ns())
            time.sleep(0.03)
        writer.set_inactive()
        out, err = proc.communicate(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    assert proc.returncode == 0, f"32-bit cross-arch probe failed ({proc.returncode}): stdout={out!r} stderr={err!r}"
    assert "ARCH_BITS=32" in out, f"Expected 32-bit probe output, got: {out!r}"
    assert "LAST_Y=20" in out or "LAST_Y=19" in out, f"Unexpected Y pixel from 64->32 SHM: {out!r}"


def test_stage_dll_file_handles_locked_target_via_rename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify DLL upgrade succeeds even when an active app (QQ/Chrome/OBS) locks the destination file."""
    import shutil
    from vcam_desktop.media.vcam_output import _stage_dll_file

    src = tmp_path / "src.dll"
    dst = tmp_path / "drivers" / "vcam_virtualcam64.dll"
    src.write_bytes(b"NEW_DLL_V2")
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(b"OLD_DLL_V1")

    real_copy2 = shutil.copy2
    calls = {"n": 0}

    def _flaky_copy2(s, d, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError("simulated in-use DLL lock by QQ/Chrome")
        return real_copy2(s, d, *args, **kwargs)

    monkeypatch.setattr(shutil, "copy2", _flaky_copy2)
    _stage_dll_file(src, dst)
    assert dst.read_bytes() == b"NEW_DLL_V2"
    backups = list(dst.parent.glob("vcam_virtualcam64.dll.old.*"))
    assert len(backups) == 1 and backups[0].read_bytes() == b"OLD_DLL_V1"

    # Identical SHA256 skips copying completely
    calls["n"] = 0
    _stage_dll_file(src, dst)
    assert calls["n"] == 0
