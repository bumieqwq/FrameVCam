"""Gate C3/C3.1 unit tests: Windows 11 pure-RAM Global\\ MF virtual camera (0 SSD writes),
R1+R2 fallback, and broadcast SMPTE multi-color TV standby test card."""

from __future__ import annotations

import os
from pathlib import Path
import struct
import subprocess
import sys
import time

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from vcam_desktop.config import AppConfig
from vcam_desktop.media.vcam_output import (
    VCAM_DEVICE_DISPLAY_NAME,
    VCAM_DSHOW_CLSID,
    VCAM_MF_DEVICE_DISPLAY_NAME,
    VCAM_MF_GLOBAL_SHM_CHANNEL,
    VCAM_MF_SOURCE_CLSID,
    VirtualCamOutput,
    backend_resolution_warning,
    detect_available_backends,
    find_built_vcam_mf_ctl_exe,
    find_built_vcam_mf_driver_dll,
    format_mf_register_error,
    is_vcam_mf_driver_registered,
    preferred_native_format_for_backend,
)
from vcam_desktop.rust_bridge import get_rust_core, rust_enabled
from vcam_desktop.ui.main_window import MainWindow

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _app() -> QApplication:
    inst = QApplication.instance()
    return inst if isinstance(inst, QApplication) else QApplication([])


def _parse_pe64_exports(dll_path: Path) -> tuple[int, int, list[str]]:
    data = dll_path.read_bytes()
    assert data[:2] == b"MZ"
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    assert data[pe_off : pe_off + 4] == b"PE\x00\x00"
    machine, num_sections, _, _, _, opt_size, _ = struct.unpack_from("<HHIIIHH", data, pe_off + 4)
    opt_off = pe_off + 24
    opt_magic = struct.unpack_from("<H", data, opt_off)[0]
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
        raise AssertionError(f"Unmapped RVA 0x{rva:x}")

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


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 11 Media Foundation DLL test")
def test_gate_c3_mf_dll_pe64_exports_and_python_to_cpp_pure_ram_probe() -> None:
    """Verify compiled vcam_mf_source64.dll PE64 exports, 0-disk-I/O pure-RAM SHM,
    real Python/Rust -> C++ MF capture, and SMPTE multi-color TV standby test card."""
    dll = find_built_vcam_mf_driver_dll()
    if dll is None:
        pytest.skip("vcam_mf_source64.dll not built yet")

    machine, opt_magic, exports = _parse_pe64_exports(dll)
    assert machine == 0x8664, f"Expected x64 PE32+ machine 0x8664, got 0x{machine:04x}"
    assert opt_magic == 0x020B, f"Expected PE32+ optional magic 0x020B, got 0x{opt_magic:04x}"
    assert len(exports) == len(set(exports)), f"Duplicate exports in {dll}: {exports}"
    for req in (
        "DllCanUnloadNow",
        "DllGetClassObject",
        "DllRegisterServer",
        "DllUnregisterServer",
        "vcam_mf_set_shm_name_for_test",
    ):
        assert req in exports, f"Missing export {req!r} in {exports}"

    ctl = find_built_vcam_mf_ctl_exe()
    assert ctl is not None and ctl.is_file()

    repo_root = Path(__file__).resolve().parents[2]
    probe = repo_root / "target" / "mf-build" / "Release" / "vcam_mf_inproc_probe.exe"
    if not probe.is_file() or not rust_enabled():
        return

    # 1) Self-contained SMPTE standby + active RAM probe (zero disk files!)
    res_self = subprocess.run([str(probe), str(dll)], capture_output=True, text=True, timeout=15, check=False)
    assert res_self.returncode == 0, f"Self probe failed: out={res_self.stdout!r} err={res_self.stderr!r}"
    assert "SMPTE_OK=1" in res_self.stdout
    assert "BAR0_Y=180 BAR1_U=44 BAR5_V=212 BAR6_U=212" in res_self.stdout

    # 2) Real Python/Rust pure-RAM SHM -> C++ MF MediaSource cross-process probe
    rc = get_rust_core()
    assert rc is not None
    ch = f"Local\\VCamMfPyRam_{os.getpid()}"
    writer = rc.RustShmVideoWriter(ch, None, True)
    assert writer.is_attached is True
    try:
        y_len = 1280 * 720
        nv12 = np.empty(y_len * 3 // 2, dtype=np.uint8)
        nv12[:y_len] = 205
        nv12[y_len:] = 172
        writer.write_frame(nv12, 1280, 720, 60, 1, "nv12", 0, False, time.monotonic_ns())

        res = subprocess.run(
            [str(probe), str(dll), ch],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert res.returncode == 0, f"MF pure-RAM probe failed ({res.returncode}): out={res.stdout!r} err={res.stderr!r}"
        assert "MF_INPROC_PROBE_PASS" in res.stdout
        assert "ACTIVE_Y=205" in res.stdout and "ACTIVE_UV=172" in res.stdout
        assert "HAS4K=1" in res.stdout and "PORTRAIT=1" in res.stdout and "RGB32=1" in res.stdout
    finally:
        writer.set_inactive()


@pytest.mark.skipif(not rust_enabled(), reason="Rust vcam_core SHM writer required")
def test_gate_c3_virtual_cam_output_pure_ram_vcam_mf_and_auto_dual_feed_coexistence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify distinct MF identity, pure-RAM global_lazy vcam_mf output (0 SSD files), and auto dual-feed."""
    assert VCAM_MF_SOURCE_CLSID != VCAM_DSHOW_CLSID
    assert VCAM_MF_DEVICE_DISPLAY_NAME != VCAM_DEVICE_DISPLAY_NAME
    assert VCAM_MF_GLOBAL_SHM_CHANNEL.startswith("Global\\")
    assert "MF" in VCAM_MF_DEVICE_DISPLAY_NAME
    assert preferred_native_format_for_backend("vcam_mf") == ["nv12"]
    assert backend_resolution_warning("vcam_mf", 3840, 2160) is None

    rc = get_rust_core()
    assert rc is not None

    # 1) Standalone pure-RAM vcam_mf backend (uses Local\ channel for zero-UAC test)
    mf_ch = f"Local\\VCamMfOnlyRam_{os.getpid()}"
    vcam = VirtualCamOutput(shm_channel=f"VCamDsUnused_{os.getpid()}", mf_shm_channel=mf_ch)
    info = vcam.open(width=1280, height=720, fps=60, preferred_backend="vcam_mf")
    try:
        assert VCAM_MF_DEVICE_DISPLAY_NAME in info and "vcam_mf" in info
        assert vcam.is_open and vcam.uses_mf_channel and vcam.is_mf_attached and vcam.pixel_format == "nv12"
        reader = rc.RustShmVideoReader(mf_ch)
        vcam.send(np.full((720, 1280, 3), 160, dtype=np.uint8))
        st, meta, out = reader.wait_next_frame(0, 100)
        assert st == "frame" and meta is not None and out is not None
        assert (meta["width"], meta["height"]) == (1280, 720) and meta["format"] == "nv12"
        vcam.set_inactive()
        st2, _, _ = reader.wait_next_frame(meta["seq"], 50)
        assert st2 == "inactive"
    finally:
        vcam.close()

    # 2) Auto dual-feed coexistence when BOTH DirectShow and Win11 MF are registered (pure RAM)
    if sys.platform == "win32":
        monkeypatch.setattr("vcam_desktop.media.vcam_output.is_vcam_native_driver_registered", lambda: True)
        monkeypatch.setattr("vcam_desktop.media.vcam_output.is_vcam_mf_driver_registered", lambda: True)
        ds_ch = f"VCamDualAutoDs_{os.getpid()}"
        mf_ch2 = f"Local\\VCamDualAutoMf_{os.getpid()}"
        dual = VirtualCamOutput(shm_channel=ds_ch, mf_shm_channel=mf_ch2)
        dual_info = dual.open(width=640, height=480, fps=30, preferred_backend="auto")
        try:
            assert "vcam+mf" in dual_info
            assert VCAM_DEVICE_DISPLAY_NAME in dual_info and VCAM_MF_DEVICE_DISPLAY_NAME in dual_info
            r_ds = rc.RustShmVideoReader(ds_ch)
            r_mf = rc.RustShmVideoReader(mf_ch2)
            dual.send(np.full((480, 640, 3), 190, dtype=np.uint8))
            st_ds, meta_ds, _ = r_ds.wait_next_frame(0, 100)
            st_mf, meta_mf, _ = r_mf.wait_next_frame(0, 100)
            assert st_ds == "frame" and meta_ds is not None
            assert st_mf == "frame" and meta_mf is not None
        finally:
            dual.close()
        assert r_ds.wait_next_frame(meta_ds["seq"], 50)[0] == "inactive"
        assert r_mf.wait_next_frame(meta_mf["seq"], 50)[0] == "inactive"


def test_gate_c3_win10_safe_fallback_sac_diagnostics_and_ui_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Win10 safely hides MF, SAC 0x80070005 returns clear guidance, and R2 UAC button stays hidden by default."""
    sac_msg = format_mf_register_error(-2147024891)  # 0x80070005 E_ACCESSDENIED
    assert "0x80070005" in sac_msg and "Smart App Control" in sac_msg and "DirectShow" in sac_msg
    assert "取消" in format_mf_register_error(1223)

    missing_dll = tmp_path / "missing_mf.dll"
    monkeypatch.setattr("vcam_desktop.media.vcam_output.get_registered_vcam_mf_driver_path", lambda: missing_dll)
    monkeypatch.setattr("vcam_desktop.media.vcam_output._is_vcam_mf_system_marker_set", lambda: True)
    assert is_vcam_mf_driver_registered() is False

    existing_dll = tmp_path / "vcam_mf_source64.dll"
    existing_dll.write_bytes(b"MZ")
    monkeypatch.setattr("vcam_desktop.media.vcam_output.get_registered_vcam_mf_driver_path", lambda: existing_dll)
    monkeypatch.setattr("vcam_desktop.media.vcam_output._is_vcam_mf_system_marker_set", lambda: False)
    assert is_vcam_mf_driver_registered() is False

    if sys.platform == "win32":
        monkeypatch.setattr("vcam_desktop.media.vcam_output.is_win11_mf_vcam_supported", lambda: False)
        monkeypatch.setattr("vcam_desktop.media.vcam_output.is_vcam_mf_driver_registered", lambda: False)
        monkeypatch.setattr("vcam_desktop.ui.main_window.is_win11_mf_vcam_supported", lambda: False)
        assert "vcam_mf" not in detect_available_backends()

        _app()
        win10 = MainWindow(config=AppConfig(port=0))
        try:
            assert win10._vcam_mf_reg_btn is None
            assert win10._vcam_mf_uac_btn is not None and not win10._vcam_mf_uac_btn.isVisible()
        finally:
            win10.close()

        monkeypatch.setattr("vcam_desktop.media.vcam_output.is_win11_mf_vcam_supported", lambda: True)
        monkeypatch.setattr("vcam_desktop.ui.main_window.is_win11_mf_vcam_supported", lambda: True)
        assert "vcam_mf" in detect_available_backends()
        win11 = MainWindow(config=AppConfig(port=0))
        try:
            assert win11._vcam_mf_reg_btn is not None
            assert win11._vcam_mf_uac_btn is not None and not win11._vcam_mf_uac_btn.isVisible()
        finally:
            win11.close()
