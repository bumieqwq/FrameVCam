"""Gate C unit tests: Rust SHM video queue PyO3 roundtrip, compiled vcam_obs.dll exports, and live OBS 32 ABI verification."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import sys
import threading
import time

import numpy as np
import pytest

from vcam_desktop.net.obs_plugin_installer import (
    find_built_obs_plugin_binary,
    install_obs_plugin,
    obs_plugin_install_target,
    uninstall_obs_plugin,
)
from vcam_desktop.rust_bridge import get_rust_core, rust_enabled


@pytest.mark.skipif(not rust_enabled(), reason="Rust vcam_core extension disabled or unavailable")
def test_gate_c_rust_shm_writer_and_reader_4k_roundtrip_and_disconnect() -> None:
    rc = get_rust_core()
    assert rc is not None
    info = rc.rust_core_info()
    assert info.get("shm_video_queue") is True

    ch = f"VCamPyTestShm_{os.getpid()}"
    writer = rc.RustShmVideoWriter(ch)
    reader = rc.RustShmVideoReader(ch)

    assert writer.is_active is False
    status, meta, arr = reader.wait_next_frame(0, 10)
    assert status == "inactive" and meta is None and arr is None

    # Write 4K NV12 frame (12,441,600 bytes)
    w, h = 3840, 2160
    nv12 = np.empty(w * h * 3 // 2, dtype=np.uint8)
    nv12[: w * h] = 0x5A
    nv12[w * h :] = 0xA5
    t0 = time.perf_counter()
    seq = writer.write_frame(nv12, w, h, 60, 1, "nv12", 0, False, 987654321)
    assert seq >= 1
    assert writer.is_active is True

    status, meta, out = reader.wait_next_frame(0, 100)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert status == "frame" and meta is not None and out is not None
    assert meta["seq"] == seq
    assert (meta["width"], meta["height"]) == (w, h)
    assert meta["format"] == "nv12"
    assert meta["timestamp_ns"] == 987654321
    assert out.size == nv12.size
    assert int(out[0]) == 0x5A and int(out[w * h]) == 0xA5
    assert dt_ms < 50.0

    # Disconnect signals inactive immediately
    writer.set_inactive()
    status2, _, _ = reader.wait_next_frame(seq, 20)
    assert status2 == "inactive"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows vcam_obs.dll export verification")
def test_gate_c_compiled_vcam_obs_dll_exports_and_live_obs_abi_compatibility() -> None:
    dll_path = find_built_obs_plugin_binary()
    if dll_path is None:
        pytest.skip("vcam_obs.dll not built yet")

    dll = ctypes.WinDLL(str(dll_path))
    for sym in (
        "obs_module_set_pointer",
        "obs_module_pointer",
        "obs_module_ver",
        "obs_module_name",
        "obs_module_description",
        "obs_module_load",
        "obs_module_unload",
        "vcam_obs_install_test_callbacks",
    ):
        assert hasattr(dll, sym), f"Missing required OBS export: {sym}"

    ver_fn = dll.obs_module_ver
    ver_fn.restype = ctypes.c_uint32
    mod_ver = ver_fn()
    major = (mod_ver >> 24) & 0xFF
    assert 28 <= major <= 32, f"Unexpected OBS module API major version: {major}"

    name_fn = dll.obs_module_name
    name_fn.restype = ctypes.c_char_p
    assert b"VCam" in name_fn()

    # Cross-check against real installed OBS Studio obs.dll if present on host
    obs_bin = Path(r"C:\Program Files\obs-studio\bin\64bit\obs.dll")
    if obs_bin.is_file():
        os.add_dll_directory(str(obs_bin.parent))
        obs_dll = ctypes.WinDLL(str(obs_bin))
        for needed in (
            "obs_register_source_s",
            "obs_source_output_video",
            "obs_properties_create",
            "obs_properties_add_text",
            "obs_data_get_string",
            "obs_data_set_default_string",
            "video_format_get_parameters_for_format",
        ):
            assert hasattr(obs_dll, needed), f"Host obs.dll missing symbol {needed}"
        obs_ver_fn = obs_dll.obs_get_version
        obs_ver_fn.restype = ctypes.c_uint32
        host_major = (obs_ver_fn() >> 24) & 0xFF
        assert host_major >= major, f"Host OBS {host_major} older than plugin target {major}"


def test_gate_c_obs_plugin_installer_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_src = tmp_path / "vcam_obs.dll"
    fake_src.write_bytes(b"MZ_FAKE_OBS_PLUGIN")
    fake_target = tmp_path / "obs-plugins" / "vcam-obs" / "bin" / "64bit" / "vcam_obs.dll"
    monkeypatch.setattr(
        "vcam_desktop.net.obs_plugin_installer.obs_plugin_install_target",
        lambda: fake_target,
    )
    ok, msg = install_obs_plugin(source_binary=fake_src)
    assert ok is True and fake_target.is_file()
    assert fake_target.read_bytes() == b"MZ_FAKE_OBS_PLUGIN"

    ok2, msg2 = uninstall_obs_plugin()
    assert ok2 is True and not fake_target.exists()
