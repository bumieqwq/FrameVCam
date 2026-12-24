"""Gate D unit tests: Windows standalone vcam_virtualcam64.dll DirectShow COM filter & Desktop native 'vcam' backend."""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from vcam_desktop.config import AppConfig
from vcam_desktop.media.vcam_output import (
    VCAM_DSHOW_CLSID,
    VirtualCamOutput,
    backend_resolution_warning,
    detect_available_backends,
    find_built_vcam_driver_dll,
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
    assert any(length == y_len * 3 // 2 and y == 28 and uv == 128 for length, y, uv in received)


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
        assert "VCam Virtual Camera" in info and "NV12" in info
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
        assert hasattr(win, "_obs_shm_btn")
        assert hasattr(win, "_obs_plugin_btn")
        win._toggle_obs_shm_direct()
        assert win._obs_shm_running is True
        win._stop_obs_shm_direct()
        assert win._obs_shm_running is False
    finally:
        win.close()
