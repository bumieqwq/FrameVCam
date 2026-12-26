"""Gate L2 unit tests: Linux platform readiness, XDG paths, OBS plugin discovery, NIC parsing,
v4l2loopback diagnostics, ADB fetcher Linux spec, and compiled libvcam_obs.so ABI exports."""

from __future__ import annotations

import ctypes
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import sys
import zipfile

import pytest

from vcam_desktop.debug_telemetry import default_log_dir
from vcam_desktop.media.vcam_output import (
    VirtualCamOutput,
    build_missing_driver_help,
    detect_available_backends,
    diagnose_linux_v4l2loopback,
    is_linux_pipewire_vcam_supported,
    preferred_native_format_for_backend,
)
from vcam_desktop.ui.i18n import backend_label
from vcam_desktop.net.discovery import (
    _iface_sort_key,
    parse_linux_ip_addr,
    parse_linux_ip_route_default_ifaces,
)
from vcam_desktop.net.obs_plugin_installer import (
    _detect_linux_obs_installations,
    build_manual_install_guide,
    find_built_obs_plugin_binary,
    install_obs_plugin,
    normalize_obs_plugin_target,
    obs_plugin_install_target,
    plugin_binary_filename,
    uninstall_obs_plugin,
)
from vcam_desktop.net.usb_adb import AdbDevice, format_no_device_diagnostic

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_fetch_adb_module():
    mod_path = REPO_ROOT / "scripts" / "fetch_adb.py"
    spec = importlib.util.spec_from_file_location("fetch_adb_linux_test", mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_gate_l2_requirements_linux_excludes_opencv() -> None:
    req = REPO_ROOT / "desktop" / "requirements-linux.txt"
    assert req.is_file(), "desktop/requirements-linux.txt must exist"
    pkg_lines = [
        ln.strip().lower()
        for ln in req.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    joined = "\n".join(pkg_lines)
    assert "opencv" not in joined
    assert "pyside6" in joined
    assert "pyvirtualcam" in joined


def test_gate_l2_linux_default_log_dir_uses_xdg_even_when_frozen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xdg_state = tmp_path / "xdg_state"
    monkeypatch.delenv("VCAM_LOG_DIR", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg_state))
    monkeypatch.setattr("vcam_desktop.debug_telemetry.sys.platform", "linux")
    monkeypatch.setattr("vcam_desktop.debug_telemetry.sys.frozen", True, raising=False)
    monkeypatch.setattr("vcam_desktop.debug_telemetry.sys.executable", "/opt/framevcam/VCamDesktop")

    log_dir = default_log_dir()
    assert log_dir == xdg_state / "FrameVCam" / "logs"
    assert not str(log_dir).startswith("/opt/")


def test_gate_l2_linux_obs_install_detection_native_flatpak_snap_and_normalize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    xdg_cfg = tmp_path / "xdg_cfg"
    proc_root = tmp_path / "proc"
    (home / ".var" / "app" / "com.obsproject.Studio" / "config").mkdir(parents=True)
    (home / "snap" / "obs-studio" / "current" / ".config").mkdir(parents=True)
    (proc_root / "4242").mkdir(parents=True)
    (proc_root / "4242" / "comm").write_text("obs\n", encoding="utf-8")

    cands = _detect_linux_obs_installations(
        home=home,
        xdg_config_home=xdg_cfg,
        proc_root=proc_root,
    )
    assert len(cands) == 3
    assert all(c.is_running for c in cands)
    assert cands[0].plugin_target == xdg_cfg / "obs-studio" / "plugins" / "vcam_obs" / "bin" / "64bit" / "vcam_obs.so"
    assert "com.obsproject.Studio" in str(cands[1].plugin_target)
    assert "snap" in str(cands[2].plugin_target)

    monkeypatch.setattr("vcam_desktop.net.obs_plugin_installer.sys.platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    assert plugin_binary_filename() == "libvcam_obs.so"
    assert obs_plugin_install_target() == cands[0].plugin_target
    assert normalize_obs_plugin_target(tmp_path / "obs-studio") == (
        tmp_path / "obs-studio" / "plugins" / "vcam_obs" / "bin" / "64bit" / "vcam_obs.so"
    )
    assert normalize_obs_plugin_target(tmp_path / "plugins") == (
        tmp_path / "plugins" / "vcam_obs" / "bin" / "64bit" / "vcam_obs.so"
    )
    assert normalize_obs_plugin_target(tmp_path / "custom" / "vcam_obs.so") == (
        tmp_path / "custom" / "vcam_obs.so"
    )

    # Roundtrip install -> legacy libvcam_obs.so cleanup -> uninstall
    src_so = tmp_path / "libvcam_obs.so"
    src_so.write_bytes(b"\x7fELF_FAKE_OBS_SO")
    legacy_so = cands[0].plugin_target.parent / "libvcam_obs.so"
    legacy_so.parent.mkdir(parents=True, exist_ok=True)
    legacy_so.write_bytes(b"OLD_LIB_PREFIXED")

    ok, msg = install_obs_plugin(source_binary=src_so, target_path=cands[0].plugin_target, elevated=False)
    assert ok is True
    assert "vcam_obs.so" in msg
    assert cands[0].plugin_target.is_file()
    assert not legacy_so.exists(), "Legacy libvcam_obs.so duplicate must be cleaned up"

    ok_u, _ = uninstall_obs_plugin(target_path=cands[0].plugin_target, elevated=False)
    assert ok_u is True
    assert not cands[0].plugin_target.exists()

    guide_zh = build_manual_install_guide(src_so, lang="zh")
    guide_en = build_manual_install_guide(src_so, lang="en")
    assert "vcam_obs.so" in guide_zh and "com.obsproject.Studio" in guide_zh
    assert "vcam_obs.so" in guide_en and "com.obsproject.Studio" in guide_en


def test_gate_l2_linux_discovery_parse_ip_addr_route_and_classification() -> None:
    ip_route = """\
default via 192.168.10.1 dev wlp3s0 proto dhcp src 192.168.10.42 metric 600
"""
    ip_addr = """\
1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever preferred_lft forever
2: enp4s0    inet 10.20.0.15/24 brd 10.20.0.255 scope global enp4s0\\       valid_lft forever preferred_lft forever
3: wlp3s0    inet 192.168.10.42/24 brd 192.168.10.255 scope global dynamic wlp3s0\\       valid_lft 86000sec preferred_lft 86000sec
4: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0\\       valid_lft forever preferred_lft forever
5: br-9a8b7c6d    inet 172.20.0.1/16 brd 172.20.255.255 scope global br-9a8b7c6d\\       valid_lft forever preferred_lft forever
6: virbr0    inet 192.168.122.1/24 brd 192.168.122.255 scope global virbr0\\       valid_lft forever preferred_lft forever
7: tailscale0    inet 100.64.0.10/32 scope global tailscale0\\       valid_lft forever preferred_lft forever
8: veth1234abc@if2    inet 169.254.12.34/16 scope link veth1234abc\\       valid_lft forever preferred_lft forever
"""
    gw_devs = parse_linux_ip_route_default_ifaces(ip_route)
    assert gw_devs == {"wlp3s0"}

    ifaces = sorted(
        parse_linux_ip_addr(ip_addr, route_output=ip_route, include_link_local=True),
        key=_iface_sort_key,
    )
    by_name = {i.name: i for i in ifaces}
    assert "lo" not in by_name
    assert ifaces[0].name == "wlp3s0"
    assert ifaces[0].has_gateway is True
    assert ifaces[0].category == "physical"
    assert by_name["enp4s0"].category == "physical"
    assert by_name["docker0"].category == "virtual"
    assert by_name["br-9a8b7c6d"].category == "virtual"
    assert by_name["virbr0"].category == "virtual"
    assert by_name["tailscale0"].category == "virtual"
    assert by_name["veth1234abc"].category == "link_local"


def test_gate_l2_linux_vcam_diagnostics_missing_module_perm_and_exclusive_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys_mod = tmp_path / "sys_module_v4l2loopback"
    dev_dir = tmp_path / "dev"
    dev_dir.mkdir()

    # 1) Module missing
    code, hint = diagnose_linux_v4l2loopback(sys_module_dir=sys_mod, dev_dir=dev_dir)
    assert code == "module_missing"
    assert "v4l2loopback" in hint and "Secure Boot" in hint

    # 2) Module loaded but no /dev/video* node
    sys_mod.mkdir()
    code, _ = diagnose_linux_v4l2loopback(sys_module_dir=sys_mod, dev_dir=dev_dir)
    assert code == "no_video_device"

    # 3) Node exists, permission denied
    (dev_dir / "video10").write_bytes(b"")
    code, hint = diagnose_linux_v4l2loopback(
        sys_module_dir=sys_mod,
        dev_dir=dev_dir,
        can_write=lambda _p: False,
    )
    assert code == "permission_denied"
    assert "video" in hint

    # 4) Node writable, exclusive_caps=0 warning
    params = sys_mod / "parameters"
    params.mkdir()
    (params / "exclusive_caps").write_text("0,0,0\n", encoding="utf-8")
    code, hint = diagnose_linux_v4l2loopback(
        sys_module_dir=sys_mod,
        dev_dir=dev_dir,
        can_write=lambda _p: True,
    )
    assert code == "exclusive_caps_off"
    assert "exclusive_caps=1" in hint

    # 5) Ready state (exclusive_caps=1)
    (params / "exclusive_caps").write_text("1,0\n", encoding="utf-8")
    code, _ = diagnose_linux_v4l2loopback(
        sys_module_dir=sys_mod,
        dev_dir=dev_dir,
        can_write=lambda _p: True,
    )
    assert code == "ready"

    # Verify Linux backend list (PipeWire priority + v4l2loopback fallback) and ADB udev diagnostics
    monkeypatch.setattr("vcam_desktop.media.vcam_output.sys.platform", "linux")
    monkeypatch.setattr("vcam_desktop.media.vcam_output.is_linux_pipewire_vcam_supported", lambda: True)
    assert detect_available_backends() == ["pipewire", "v4l2loopback"]
    monkeypatch.setattr("vcam_desktop.media.vcam_output.is_linux_pipewire_vcam_supported", lambda: False)
    assert detect_available_backends() == ["v4l2loopback", "pipewire"]
    assert preferred_native_format_for_backend("pipewire") == ["nv12"]
    assert backend_label("pipewire", "zh") == "PipeWire 原生"
    assert backend_label("pipewire", "en") == "PipeWire Native"
    assert isinstance(build_missing_driver_help(), str)

    monkeypatch.setattr("vcam_desktop.net.usb_adb.sys.platform", "linux")
    diag = format_no_device_diagnostic([AdbDevice(serial="DEV1", state="no permissions")])
    assert "udev" in diag.lower() and "udevadm" in diag


def test_gate_l2_fetch_adb_linux_spec_extract_and_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_fetch_adb_module()
    assert "linux" in mod.SPECS
    spec = mod.SPECS["linux"]
    assert spec.url.endswith("-linux.zip")
    assert len(spec.sha256) == 64
    assert spec.executable == "adb"

    monkeypatch.setattr(mod.sys, "platform", "linux")
    assert mod.detect_target_platform() == "linux"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("platform-tools/adb", b"\x7fELF_FAKE_ADB")
        zf.writestr("platform-tools/NOTICE.txt", b"Apache-2.0 NOTICE")
    zbytes = buf.getvalue()
    mod.verify_sha256(zbytes, hashlib.sha256(zbytes).hexdigest())

    written = mod.extract_minimal_adb(zbytes, spec, tmp_path / "adb_out")
    names = {p.name for p in written}
    assert names == {"adb", "NOTICE.txt"}
    adb_path = tmp_path / "adb_out" / "adb"
    assert adb_path.read_bytes() == b"\x7fELF_FAKE_ADB"
    if os.name != "nt":
        assert bool(adb_path.stat().st_mode & 0o111), "Extracted Linux adb must be executable"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux libvcam_obs.so ELF export check")
def test_gate_l2_compiled_vcam_obs_so_exports_and_abi() -> None:
    so_path = find_built_obs_plugin_binary()
    if so_path is None:
        pytest.skip("libvcam_obs.so not built yet")

    lib = ctypes.CDLL(str(so_path))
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
        assert hasattr(lib, sym), f"Missing required OBS symbol in {so_path}: {sym}"

    ver_fn = lib.obs_module_ver
    ver_fn.restype = ctypes.c_uint32
    mod_ver = ver_fn()
    major = (mod_ver >> 24) & 0xFF
    assert 28 <= major <= 32, f"Unexpected OBS module API major version: {major}"

    name_fn = lib.obs_module_name
    name_fn.restype = ctypes.c_char_p
    assert b"FrameVCam" in name_fn()


def test_gate_l4_pipewire_virtual_cam_mock_lifecycle_and_live_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate L4: Verify VirtualCamOutput PipeWire NV12 direct path, clean close, and live Linux daemon node."""
    import numpy as np

    sent_sizes: list[int] = []
    closed_flag = [False]
    inactive_flag = [False]

    class _FakePwCam:
        def __init__(self, w: int, h: int, fps: int, fmt: str, name: str) -> None:
            self.pixel_format = fmt
            self.width, self.height, self.fps, self.name = w, h, fps, name

        def send_frame(self, flat) -> None:
            sent_sizes.append(int(flat.size))

        def set_inactive(self) -> None:
            inactive_flag[0] = True

        def close(self) -> None:
            closed_flag[0] = True

    class _FakeRc:
        RustPipeWireVirtualCam = _FakePwCam

        @staticmethod
        def pipewire_vcam_supported() -> bool:
            return True

    monkeypatch.setattr("vcam_desktop.media.vcam_output.sys.platform", "linux")
    monkeypatch.setattr("vcam_desktop.media.vcam_output.get_rust_core", lambda: _FakeRc)

    out = VirtualCamOutput()
    info = out.open(640, 480, 30, preferred_backend="auto", prefer_native_format=True)
    assert out.is_open is True
    assert "pipewire" in info.lower()
    assert out.pixel_format == "nv12"
    rgb = np.zeros((480, 640, 3), dtype=np.uint8)
    out.send(rgb)
    assert sent_sizes == [640 * 480 * 3 // 2]
    out.set_inactive()
    out.close()
    assert inactive_flag[0] is True
    assert closed_flag[0] is True
    assert out.is_open is False


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux live PipeWire daemon node test")
def test_gate_l4_live_pipewire_video_source_node_registration() -> None:
    import time
    import numpy as np
    from vcam_desktop.rust_bridge import get_rust_core

    rc = get_rust_core()
    if rc is None or not hasattr(rc, "pipewire_vcam_supported"):
        pytest.skip("Rust vcam_core without PipeWire support")
    if not rc.pipewire_vcam_supported():
        pytest.skip("No active PipeWire daemon socket in this Linux environment")

    pw = rc.RustPipeWireVirtualCam(640, 480, 30, "nv12", "FrameVCam-PyTest")
    try:
        deadline = time.monotonic() + 2.0
        nid = None
        while time.monotonic() < deadline:
            nid = pw.node_id
            if nid is not None:
                break
            time.sleep(0.02)
        assert nid is not None, "Live PipeWire daemon must assign a node_id to FrameVCam Video/Source"
        nv12 = np.full(640 * 480 * 3 // 2, 128, dtype=np.uint8)
        pw.send_frame(nv12)
        pw.set_inactive()
    finally:
        pw.close()


def test_gate_l4_linux_v4l2_alias_normalizes_to_v4l2loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression L-S5: preferred_backend='v4l2' must normalize to pyvirtualcam's 'v4l2loopback' key."""
    import types

    seen_backends: list[str | None] = []

    class _FakePixelFormat:
        RGB = "rgb"
        NV12 = "nv12"
        UYVY = "uyvy"
        I420 = "i420"

    class _FakeCamera:
        def __init__(self, **kwargs) -> None:
            seen_backends.append(kwargs.get("backend"))
            self.backend = kwargs.get("backend") or "v4l2loopback"
            self.device = "/dev/video10"

        def close(self) -> None:
            pass

    fake_pv = types.SimpleNamespace(PixelFormat=_FakePixelFormat, Camera=_FakeCamera)
    monkeypatch.setattr("vcam_desktop.media.vcam_output.sys.platform", "linux")
    monkeypatch.setitem(sys.modules, "pyvirtualcam", fake_pv)

    out = VirtualCamOutput()
    info = out.open(640, 480, 30, preferred_backend="v4l2", prefer_native_format=False)
    assert "v4l2loopback" in info.lower()
    assert seen_backends == ["v4l2loopback"]
    out.close()

