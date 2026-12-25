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
    build_manual_install_guide,
    detect_obs_installations,
    find_built_obs_plugin_binary,
    infer_obs_root,
    install_obs_plugin,
    is_obs_portable_dir,
    normalize_obs_plugin_target,
    obs_plugin_install_target,
    uninstall_obs_plugin,
)
from vcam_desktop.rust_bridge import get_rust_core, rust_enabled
from vcam_desktop.ui.obs_plugin_dialog import ObsPluginDialog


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

    status, meta, out = reader.wait_next_frame(0, 1000)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert status == "frame" and meta is not None and out is not None
    assert meta["seq"] == seq
    assert (meta["width"], meta["height"]) == (w, h)
    assert meta["format"] == "nv12"
    assert meta["timestamp_ns"] == 987654321
    assert out.size == nv12.size
    assert int(out[0]) == 0x5A and int(out[w * h]) == 0xA5
    assert dt_ms < 2000.0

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
    assert b"FrameVCam" in name_fn()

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
    fake_target = tmp_path / "obs-plugins" / "vcam_obs" / "bin" / "64bit" / "vcam_obs.dll"
    legacy_dir = tmp_path / "obs-plugins" / "vcam-obs"
    (legacy_dir / "bin" / "64bit").mkdir(parents=True, exist_ok=True)
    (legacy_dir / "bin" / "64bit" / "vcam_obs.dll").write_bytes(b"STALE")

    monkeypatch.setattr(
        "vcam_desktop.net.obs_plugin_installer.obs_plugin_install_target",
        lambda: fake_target,
    )
    monkeypatch.setattr(
        "vcam_desktop.net.obs_plugin_installer.legacy_misnamed_plugin_root",
        lambda: legacy_dir,
    )
    monkeypatch.setattr(
        "vcam_desktop.net.obs_plugin_installer.list_installed_obs_plugins",
        lambda: [fake_target] if fake_target.is_file() else [],
    )
    ok, msg = install_obs_plugin(source_binary=fake_src, elevated=False)
    assert ok is True and fake_target.is_file()
    assert "FrameVCam Direct" in msg
    assert fake_target.read_bytes() == b"MZ_FAKE_OBS_PLUGIN"
    assert not legacy_dir.exists(), "Legacy misnamed vcam-obs folder must be auto-cleaned"

    ok2, msg2 = uninstall_obs_plugin(elevated=False)
    assert ok2 is True and not fake_target.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows OBS plugin %module% & path normalization test")
def test_gate_b1_windows_obs_module_name_path_normalization_and_dialog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    monkeypatch.setattr(
        "vcam_desktop.net.obs_plugin_installer.legacy_misnamed_plugin_root",
        lambda: tmp_path / "no_legacy_vcam_obs",
    )

    # 1. Windows ProgramData target MUST match OBS %module% convention (folder == dll stem == vcam_obs)
    target = obs_plugin_install_target()
    assert target.name == "vcam_obs.dll"
    assert target.parents[2].name == "vcam_obs"
    assert target.parents[1].name == "bin"
    assert target.parent.name == "64bit"

    # 2. Normalizer handles root, bin/64bit, obs-plugins/64bit, and ProgramData/obs-studio/plugins
    obs_root = tmp_path / "OBS-Portable"
    (obs_root / "bin" / "64bit").mkdir(parents=True)
    (obs_root / "bin" / "64bit" / "obs64.exe").write_bytes(b"MZ")
    (obs_root / "portable_mode.txt").write_text("", encoding="utf-8")
    assert is_obs_portable_dir(obs_root) is True
    assert infer_obs_root(obs_root / "bin" / "64bit") == obs_root

    expected = obs_root / "obs-plugins" / "64bit" / "vcam_obs.dll"
    assert normalize_obs_plugin_target(obs_root) == expected
    assert normalize_obs_plugin_target(obs_root / "bin" / "64bit") == expected
    assert normalize_obs_plugin_target(obs_root / "bin") == expected
    assert normalize_obs_plugin_target(obs_root / "obs-plugins") == expected
    assert normalize_obs_plugin_target(obs_root / "obs-plugins" / "64bit") == expected

    pd_plugins = tmp_path / "ProgramData" / "obs-studio" / "plugins"
    assert normalize_obs_plugin_target(pd_plugins) == pd_plugins / "vcam_obs" / "bin" / "64bit" / "vcam_obs.dll"

    # 3. Installing & uninstalling into obs-plugins/64bit must NEVER delete OBS's own obs-plugins/64bit folder
    fake_src = tmp_path / "src_vcam_obs.dll"
    fake_src.write_bytes(b"MZ_TEST_OBS_DLL")
    sibling = expected.parent / "win-dshow.dll"
    sibling.parent.mkdir(parents=True, exist_ok=True)
    sibling.write_bytes(b"OBS_CORE")

    ok, _ = install_obs_plugin(source_binary=fake_src, target_path=obs_root / "bin" / "64bit", elevated=False)
    assert ok and expected.is_file() and expected.read_bytes() == b"MZ_TEST_OBS_DLL"
    ok_u, _ = uninstall_obs_plugin(target_path=expected, elevated=False)
    assert ok_u and not expected.exists() and sibling.is_file()

    # 4. Detection & ObsPluginDialog smoke check
    cands = detect_obs_installations()
    assert len(cands) >= 1
    assert "vcam_obs" in build_manual_install_guide(fake_src)

    app = QApplication.instance() or QApplication([])
    dlg = ObsPluginDialog()
    try:
        assert "FrameVCam" in dlg.windowTitle()
        assert dlg.selected_candidate() is not None
        assert "vcam_obs.dll" in dlg._target_preview_lbl.text()
    finally:
        dlg.close()
        app.processEvents()
