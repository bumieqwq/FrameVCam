"""Cross-platform virtual camera output wrapper with native FrameVCam DirectShow SHM & NV12/UYVY support."""

from __future__ import annotations

import ctypes
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable

if sys.platform == "win32":
    from ctypes import wintypes
else:  # pragma: no cover - Windows-only types
    wintypes = None  # type: ignore[assignment]

import numpy as np

from vcam_desktop.media.pipeline import convert_rgb_to_vcam_format
from vcam_desktop.net.obs_plugin_installer import _ps_quote, _run_elevated_powershell
from vcam_desktop.rust_bridge import get_rust_core

MACOS_DAL_PLUGIN_PATH = Path("/Library/CoreMediaIO/Plug-Ins/DAL/obs-mac-virtualcam.plugin")
VCAM_DSHOW_CLSID = "{7C4E9B21-6F3A-4D88-B9E2-5A1D3F8E4C01}"
VCAM_MF_SOURCE_CLSID = "{8D5FA032-7A4B-4E99-CAF3-6B2E409F5D02}"
VCAM_DEFAULT_SHM_CHANNEL = "VCamVideoShmV1"
VCAM_VIRTUALCAM_SHM_CHANNEL = "VCamVirtualCamShmV1"
VCAM_MF_GLOBAL_SHM_CHANNEL = r"Global\VCamMfShmV1"
VCAM_DEVICE_DISPLAY_NAME = "FrameVCam"
VCAM_MF_DEVICE_DISPLAY_NAME = "FrameVCam (MF)"
_VCAM_MF_REG_KEY = r"SOFTWARE\FrameVCam\MfVirtualCamera"


def _repo_root_candidates() -> list[Path]:
    cands: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            cands.append(Path(meipass))
        cands.append(Path(sys.executable).resolve().parent)
    here = Path(__file__).resolve()
    for p in (here.parents[4], here.parents[3], here.parents[2]):
        if p not in cands:
            cands.append(p)
    return cands


def find_built_vcam_driver_dll() -> Path | None:
    """Locate compiled Windows `vcam_virtualcam64.dll` in bundled or Cargo build directories."""
    if sys.platform != "win32":
        return None
    rel_paths = [
        Path("vcam_desktop") / "vendor" / "vcam_driver" / "vcam_virtualcam64.dll",
        Path("vendor") / "vcam_driver" / "vcam_virtualcam64.dll",
        Path("drivers") / "vcam_virtualcam64.dll",
        Path("target") / "release" / "vcam_virtualcam64.dll",
        Path("target") / "debug" / "vcam_virtualcam64.dll",
    ]
    for root in _repo_root_candidates():
        for rel in rel_paths:
            cand = root / rel
            if cand.is_file():
                return cand
    return None


def find_built_vcam_driver_dll_32() -> Path | None:
    """Locate compiled 32-bit WOW64 `vcam_virtualcam32.dll` in bundled or Cargo build directories."""
    if sys.platform != "win32":
        return None
    rel_paths = [
        Path("vcam_desktop") / "vendor" / "vcam_driver" / "vcam_virtualcam32.dll",
        Path("vendor") / "vcam_driver" / "vcam_virtualcam32.dll",
        Path("drivers") / "vcam_virtualcam32.dll",
        Path("target") / "release" / "vcam_virtualcam32.dll",
        Path("target") / "i686-pc-windows-msvc" / "release" / "vcam_virtualcam64.dll",
        Path("target") / "debug" / "vcam_virtualcam32.dll",
        Path("target") / "i686-pc-windows-msvc" / "debug" / "vcam_virtualcam64.dll",
    ]
    for root in _repo_root_candidates():
        for rel in rel_paths:
            cand = root / rel
            if cand.is_file():
                return cand
    return None


def installed_vcam_driver_dir() -> Path:
    """Return persistent system-readable driver directory (`%ProgramData%\\FrameVCam\\drivers`)."""
    prog_data = Path(os.environ.get("ProgramData", r"C:\ProgramData"))
    return prog_data / "FrameVCam" / "drivers"


def installed_vcam_shm_dir() -> Path:
    """Return persistent cross-session file-backed SHM directory (`%ProgramData%\\FrameVCam\\shm`)."""
    prog_data = Path(os.environ.get("ProgramData", r"C:\ProgramData"))
    return prog_data / "FrameVCam" / "shm"


def mf_vcam_shm_file_path() -> Path:
    """Return the file-backed SHM ring path shared between non-admin Desktop and Session-0 FrameServer."""
    return installed_vcam_shm_dir() / "vcam_mf.shm"


def is_win11_mf_vcam_supported() -> bool:
    """Return True only on Windows 11 (22000+) where `mfsensorgroup.dll!MFCreateVirtualCamera` exists."""
    if sys.platform != "win32":
        return False
    rc = get_rust_core()
    if rc is not None and hasattr(rc, "win11_mf_vcam_supported"):
        try:
            return bool(rc.win11_mf_vcam_supported())
        except Exception:
            pass
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        k32.LoadLibraryW.argtypes = [ctypes.c_wchar_p]
        k32.LoadLibraryW.restype = ctypes.c_void_p
        k32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        k32.GetProcAddress.restype = ctypes.c_void_p
        k32.FreeLibrary.argtypes = [ctypes.c_void_p]
        hmod = k32.LoadLibraryW("mfsensorgroup.dll")
        if not hmod:
            return False
        try:
            return bool(k32.GetProcAddress(hmod, b"MFCreateVirtualCamera"))
        finally:
            k32.FreeLibrary(hmod)
    except Exception:
        return False


def find_built_vcam_mf_driver_dll() -> Path | None:
    """Locate compiled Windows 11 Media Foundation `vcam_mf_source64.dll`."""
    if sys.platform != "win32":
        return None
    rel_paths = [
        Path("vcam_desktop") / "vendor" / "vcam_driver" / "vcam_mf_source64.dll",
        Path("vendor") / "vcam_driver" / "vcam_mf_source64.dll",
        Path("drivers") / "vcam_mf_source64.dll",
        Path("target") / "release" / "vcam_mf_source64.dll",
        Path("target") / "mf-build" / "Release" / "vcam_mf_source64.dll",
        Path("target") / "mf-build" / "Debug" / "vcam_mf_source64.dll",
    ]
    for root in _repo_root_candidates():
        for rel in rel_paths:
            cand = root / rel
            if cand.is_file():
                return cand
    return None


def find_built_vcam_mf_ctl_exe() -> Path | None:
    """Locate compiled `vcam_mf_ctl.exe` L2 System-lifetime lifecycle CLI helper."""
    if sys.platform != "win32":
        return None
    rel_paths = [
        Path("vcam_desktop") / "vendor" / "vcam_driver" / "vcam_mf_ctl.exe",
        Path("vendor") / "vcam_driver" / "vcam_mf_ctl.exe",
        Path("drivers") / "vcam_mf_ctl.exe",
        Path("target") / "release" / "vcam_mf_ctl.exe",
        Path("target") / "mf-build" / "Release" / "vcam_mf_ctl.exe",
        Path("target") / "mf-build" / "Debug" / "vcam_mf_ctl.exe",
    ]
    for root in _repo_root_candidates():
        for rel in rel_paths:
            cand = root / rel
            if cand.is_file():
                return cand
    return None


def get_registered_vcam_mf_driver_path() -> Path | None:
    """Return registered `InprocServer32` DLL path for FrameVCam Win11 MF media source, or None."""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            rf"SOFTWARE\Classes\CLSID\{VCAM_MF_SOURCE_CLSID}\InprocServer32",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "")
            if isinstance(val, str) and val.strip():
                return Path(val.strip().strip('"'))
    except OSError:
        return None
    return None


def _is_vcam_mf_system_marker_set() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _VCAM_MF_REG_KEY) as key:
            val, _ = winreg.QueryValueEx(key, "Registered")
            return int(val) == 1
    except OSError:
        return False


def is_vcam_mf_driver_registered() -> bool:
    """Return True if FrameVCam Win11 MF COM DLL is registered on disk AND L2 System camera is registered."""
    if sys.platform != "win32":
        return False
    reg_path = get_registered_vcam_mf_driver_path()
    return reg_path is not None and reg_path.is_file() and _is_vcam_mf_system_marker_set()


def get_registered_vcam_driver_path() -> Path | None:
    """Return the registered 64-bit `InprocServer32` DLL path for FrameVCam DirectShow driver, or None."""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            rf"SOFTWARE\Classes\CLSID\{VCAM_DSHOW_CLSID}\InprocServer32",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "")
            if isinstance(val, str) and val.strip():
                return Path(val.strip().strip('"'))
    except OSError:
        return None
    return None


def get_registered_vcam_driver_path_32() -> Path | None:
    """Return the registered 32-bit WOW64 `InprocServer32` DLL path for FrameVCam DirectShow driver, or None."""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            rf"SOFTWARE\Classes\WOW6432Node\CLSID\{VCAM_DSHOW_CLSID}\InprocServer32",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "")
            if isinstance(val, str) and val.strip():
                return Path(val.strip().strip('"'))
    except OSError:
        return None
    return None


def is_vcam_native_driver_registered() -> bool:
    """Return True if FrameVCam 64-bit DirectShow CLSID is registered AND its backing DLL exists on disk."""
    if sys.platform != "win32":
        return False
    reg_path = get_registered_vcam_driver_path()
    return reg_path is not None and reg_path.is_file()


def is_vcam_native_driver_32_registered() -> bool:
    """Return True if FrameVCam 32-bit WOW64 DirectShow CLSID is registered AND its backing DLL exists."""
    if sys.platform != "win32":
        return False
    reg_path = get_registered_vcam_driver_path_32()
    return reg_path is not None and reg_path.is_file()


def _system_regsvr32(arch: str) -> str:
    windir = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    if arch == "32":
        cand = windir / "SysWOW64" / "regsvr32.exe"
        if cand.is_file():
            return str(cand)
    cand64 = windir / "System32" / "regsvr32.exe"
    return str(cand64) if cand64.is_file() else "regsvr32.exe"


def _file_sha256_bytes(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(262144):
            h.update(chunk)
    return h.hexdigest()


def _stage_dll_file(src: Path, dst: Path) -> None:
    """Copy a driver DLL into place, tolerating in-use Windows DLL locks via in-place rename."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    for old in dst.parent.glob(f"{dst.name}.old.*"):
        try:
            old.unlink()
        except OSError:
            pass
    if dst.is_file():
        if _file_sha256_bytes(src) == _file_sha256_bytes(dst):
            return
        try:
            shutil.copy2(src, dst)
            return
        except OSError:
            backup = dst.with_name(f"{dst.name}.old.{time.time_ns()}")
            dst.rename(backup)
    shutil.copy2(src, dst)


_PS_STAGE_DLL_HELPER = """\
function Stage-Dll([string]$src, [string]$dst) {
    $dir = Split-Path -Parent $dst
    $leaf = Split-Path -Leaf $dst
    Get-ChildItem -LiteralPath $dir -Filter ($leaf + '.old.*') -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $dst) {
        $hSrc = (Get-FileHash -LiteralPath $src -Algorithm SHA256).Hash
        $hDst = (Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash
        if ($hSrc -eq $hDst) { return }
        try {
            Copy-Item -LiteralPath $src -Destination $dst -Force -ErrorAction Stop
            Unblock-File -LiteralPath $dst -ErrorAction SilentlyContinue
            return
        } catch {
            $bak = "$dst.old.$([DateTime]::UtcNow.Ticks)"
            Move-Item -LiteralPath $dst -Destination $bak -Force -ErrorAction Stop
        }
    }
    Copy-Item -LiteralPath $src -Destination $dst -Force -ErrorAction Stop
    Unblock-File -LiteralPath $dst -ErrorAction SilentlyContinue
}"""


def register_vcam_native_driver(
    dll_path: Path | None = None,
    *,
    dll_path_32: Path | None = None,
    elevated: bool = True,
    persist_to_programdata: bool = True,
) -> tuple[bool, str]:
    """Deploy `vcam_virtualcam64.dll` (and 32-bit WOW64 `vcam_virtualcam32.dll` if present)
    to `%ProgramData%\\FrameVCam\\drivers` and register both via `regsvr32` in a single UAC prompt."""
    if sys.platform != "win32":
        return False, "独立 DirectShow 虚拟摄像头驱动仅支持 Windows 平台。"
    dll64 = dll_path or find_built_vcam_driver_dll()
    if dll64 is None or not dll64.is_file():
        return False, "未找到 vcam_virtualcam64.dll，请先构建 crates/vcam-vcam-dshow。"
    dll32 = dll_path_32 if dll_path_32 is not None else find_built_vcam_driver_dll_32()
    if dll32 is not None and not dll32.is_file():
        dll32 = None

    drv_dir = installed_vcam_driver_dir()
    target64 = (drv_dir / "vcam_virtualcam64.dll") if persist_to_programdata else dll64
    target32 = ((drv_dir / "vcam_virtualcam32.dll") if persist_to_programdata else dll32) if dll32 else None
    reg64 = _system_regsvr32("64")
    reg32 = _system_regsvr32("32")

    if elevated:
        steps = ["$ErrorActionPreference = 'Stop'", _PS_STAGE_DLL_HELPER]
        if persist_to_programdata:
            steps.append(f"New-Item -ItemType Directory -Force -Path {_ps_quote(str(drv_dir))} | Out-Null")
        if target64.resolve() != dll64.resolve():
            steps.append(f"Stage-Dll {_ps_quote(str(dll64))} {_ps_quote(str(target64))}")
        if dll32 is not None and target32 is not None and target32.resolve() != dll32.resolve():
            steps.append(f"Stage-Dll {_ps_quote(str(dll32))} {_ps_quote(str(target32))}")
        if persist_to_programdata:
            steps.append(
                f"icacls {_ps_quote(str(drv_dir))} /grant '*S-1-5-19:(OI)(CI)RX' '*S-1-5-32-545:(OI)(CI)RX' '*S-1-15-2-1:(OI)(CI)RX' /Q | Out-Null"
            )
        steps.append(
            f"$p64 = Start-Process -FilePath {_ps_quote(reg64)} -ArgumentList @('/s', {_ps_quote(str(target64))}) -Wait -PassThru"
        )
        steps.append("if ($p64.ExitCode -ne 0) { exit $p64.ExitCode }")
        if target32 is not None:
            steps.append(
                f"$p32 = Start-Process -FilePath {_ps_quote(reg32)} -ArgumentList @('/s', {_ps_quote(str(target32))}) -Wait -PassThru"
            )
            steps.append("if ($p32.ExitCode -ne 0) { exit $p32.ExitCode }")
        steps.append("exit 0")

        ok, code = _run_elevated_powershell("\n".join(steps))
        if ok and is_vcam_native_driver_registered():
            arch_note = "64 位 + 32 位双架构" if (target32 is not None and is_vcam_native_driver_32_registered()) else "64 位"
            return (
                True,
                f"已成功注册 FrameVCam 独立虚拟摄像头驱动（{arch_note}，位于 {target64.parent}）。\n"
                "现在可在浏览器（Chrome/Edge）、微信、QQ、会议软件与 OBS 中选择「FrameVCam」。",
            )
        return (
            False,
            f"管理员注册未完成（退出码 {code}，可能取消了 UAC 或系统策略拦截）。\n"
            f"请重试或以管理员身份运行 regsvr32 \"{dll64}\"。",
        )

    if target64.resolve() != dll64.resolve():
        try:
            _stage_dll_file(dll64, target64)
            if dll32 is not None and target32 is not None:
                _stage_dll_file(dll32, target32)
        except OSError as exc:
            return False, f"复制驱动到 {target64.parent} 失败：{exc}"
    proc64 = subprocess.run([reg64, "/s", str(target64)], check=False)
    if proc64.returncode != 0:
        return False, f"64 位 regsvr32 注册失败 (exit={proc64.returncode})，需要管理员权限。"
    if target32 is not None:
        proc32 = subprocess.run([reg32, "/s", str(target32)], check=False)
        if proc32.returncode != 0:
            return False, f"32 位 WOW64 regsvr32 注册失败 (exit={proc32.returncode})。"
    return True, f"已注册 {VCAM_DEVICE_DISPLAY_NAME} 虚拟摄像头驱动 ({target64})。"


def unregister_vcam_native_driver(
    dll_path: Path | None = None,
    *,
    elevated: bool = True,
) -> tuple[bool, str]:
    """Unregister both 64-bit and 32-bit WOW64 `FrameVCam` drivers and clean up `%ProgramData%\\FrameVCam\\drivers`."""
    if sys.platform != "win32":
        return False, "独立 DirectShow 虚拟摄像头驱动仅支持 Windows 平台。"
    reg64_path = get_registered_vcam_driver_path()
    reg32_path = get_registered_vcam_driver_path_32()
    dll64 = dll_path or (reg64_path if reg64_path is not None and reg64_path.is_file() else None) or find_built_vcam_driver_dll()
    dll32 = (reg32_path if reg32_path is not None and reg32_path.is_file() else None) or find_built_vcam_driver_dll_32()
    if (dll64 is None or not dll64.is_file()) and (dll32 is None or not dll32.is_file()):
        return False, "未找到已注册的 vcam_virtualcam64.dll / vcam_virtualcam32.dll。"

    persisted_dir = installed_vcam_driver_dir()
    persisted64 = persisted_dir / "vcam_virtualcam64.dll"
    persisted32 = persisted_dir / "vcam_virtualcam32.dll"
    reg64 = _system_regsvr32("64")
    reg32 = _system_regsvr32("32")

    if elevated:
        steps = ["$ErrorActionPreference = 'Continue'", "$rc = 0"]
        if dll64 is not None and dll64.is_file():
            steps.append(
                f"$p64 = Start-Process -FilePath {_ps_quote(reg64)} -ArgumentList @('/u', '/s', {_ps_quote(str(dll64))}) -Wait -PassThru; if ($p64.ExitCode -ne 0) {{ $rc = $p64.ExitCode }}"
            )
        if dll32 is not None and dll32.is_file():
            steps.append(
                f"$p32 = Start-Process -FilePath {_ps_quote(reg32)} -ArgumentList @('/u', '/s', {_ps_quote(str(dll32))}) -Wait -PassThru; if ($p32.ExitCode -ne 0 -and $rc -eq 0) {{ $rc = $p32.ExitCode }}"
            )
        for p in (persisted64, persisted32):
            steps.append(
                f"if (Test-Path -LiteralPath {_ps_quote(str(p))}) {{ Remove-Item -LiteralPath {_ps_quote(str(p))} -Force -ErrorAction SilentlyContinue }}"
            )
            steps.append(
                f"Get-ChildItem -LiteralPath {_ps_quote(str(persisted_dir))} -Filter {_ps_quote(p.name + '.old.*')} -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue"
            )
        steps.append(
            f"if ((Test-Path -LiteralPath {_ps_quote(str(persisted_dir))}) -and @(Get-ChildItem -LiteralPath {_ps_quote(str(persisted_dir))} -ErrorAction SilentlyContinue).Count -eq 0) {{ Remove-Item -LiteralPath {_ps_quote(str(persisted_dir))} -Force -ErrorAction SilentlyContinue }}"
        )
        steps.append("exit $rc")
        ok, code = _run_elevated_powershell("; ".join(steps))
        if ok and not is_vcam_native_driver_registered() and not is_vcam_native_driver_32_registered():
            return True, "已卸载 FrameVCam 独立虚拟摄像头驱动（64/32 位）并清理持久化文件。"
        return False, f"卸载未完成（退出码 {code}，请先关闭占用虚拟摄像头的软件后重试）。"

    rc = 0
    if dll64 is not None and dll64.is_file():
        rc = subprocess.run([reg64, "/u", "/s", str(dll64)], check=False).returncode
    if dll32 is not None and dll32.is_file():
        rc32 = subprocess.run([reg32, "/u", "/s", str(dll32)], check=False).returncode
        if rc == 0:
            rc = rc32
    if rc == 0:
        for p in (persisted64, persisted32):
            try:
                if p.is_file():
                    p.unlink()
            except OSError:
                pass
        return True, f"已卸载 {VCAM_DEVICE_DISPLAY_NAME} 虚拟摄像头驱动。"
    return False, f"regsvr32 卸载失败 (exit={rc})。"


def format_mf_register_error(exit_code: int) -> str:
    """Translate Windows MF virtual camera registration exit codes into actionable user diagnostics."""
    u32 = exit_code & 0xFFFFFFFF
    if u32 == 0x80070005:
        return (
            "Windows 11 原生驱动 (MF) 注册被系统访问控制拦截（E_ACCESSDENIED / 0x80070005）。\n"
            "常见原因：系统启用了「智能应用控制 (Smart App Control)」或企业 WDAC 策略，阻止系统 FrameServer 加载未签名开源 DLL。\n"
            "建议继续使用兼容全部浏览器、OBS、微信/QQ 与 32 位软件的经典 DirectShow「FrameVCam」独立驱动。"
        )
    if exit_code == 1223:
        return "已取消管理员 UAC 授权，未修改 Windows 11 原生驱动状态。"
    return (
        f"Windows 11 原生驱动 (MF) 注册未完成（退出码 {exit_code} / 0x{u32:08X}）。\n"
        "请确认当前系统为 Windows 11 (22000+) 并允许管理员权限，或改用经典 DirectShow「FrameVCam」驱动。"
    )


def register_vcam_mf_driver(
    dll_path: Path | None = None,
    *,
    ctl_path: Path | None = None,
    elevated: bool = True,
) -> tuple[bool, str]:
    """Deploy `vcam_mf_source64.dll` + `vcam_mf_ctl.exe` to `%ProgramData%\\FrameVCam\\drivers`,
    clean up any legacy disk-backed `shm` folder, register COM CLSID, and persist the L2
    System-lifetime `FrameVCam (MF)` Windows 11 virtual camera in a single UAC prompt."""
    if sys.platform != "win32":
        return False, "Windows 11 原生 Media Foundation 驱动仅支持 Windows 11 平台。"
    if not is_win11_mf_vcam_supported():
        return False, "当前系统不支持 MFCreateVirtualCamera（需要 Windows 11 22000+），请使用经典 DirectShow 独立驱动。"

    src_dll = dll_path or find_built_vcam_mf_driver_dll()
    if src_dll is None or not src_dll.is_file():
        return False, "未找到 vcam_mf_source64.dll，请先构建 native/vcam-mf-source。"
    src_ctl = ctl_path or find_built_vcam_mf_ctl_exe()
    if src_ctl is None or not src_ctl.is_file():
        return False, "未找到 vcam_mf_ctl.exe，请先构建 native/vcam-mf-source。"

    drv_dir = installed_vcam_driver_dir()
    legacy_shm_dir = installed_vcam_shm_dir()
    dst_dll = drv_dir / "vcam_mf_source64.dll"
    dst_ctl = drv_dir / "vcam_mf_ctl.exe"
    reg64 = _system_regsvr32("64")

    if elevated:
        steps = [
            "$ErrorActionPreference = 'Stop'",
            _PS_STAGE_DLL_HELPER,
            f"New-Item -ItemType Directory -Force -Path {_ps_quote(str(drv_dir))} | Out-Null",
            # Clean up legacy v0.11.0 file-backed SHM folder so zero disk writes or stale files remain
            f"if (Test-Path -LiteralPath {_ps_quote(str(legacy_shm_dir))}) {{ Remove-Item -LiteralPath {_ps_quote(str(legacy_shm_dir))} -Recurse -Force -ErrorAction SilentlyContinue }}",
        ]
        if dst_dll.resolve() != src_dll.resolve():
            steps.append(f"Stage-Dll {_ps_quote(str(src_dll))} {_ps_quote(str(dst_dll))}")
        if dst_ctl.resolve() != src_ctl.resolve():
            steps.append(f"Stage-Dll {_ps_quote(str(src_ctl))} {_ps_quote(str(dst_ctl))}")
        steps.extend([
            f"icacls {_ps_quote(str(drv_dir))} /grant '*S-1-5-19:(OI)(CI)RX' '*S-1-5-32-545:(OI)(CI)RX' '*S-1-15-2-1:(OI)(CI)RX' /Q | Out-Null",
            f"$pReg = Start-Process -FilePath {_ps_quote(reg64)} -ArgumentList @('/s', {_ps_quote(str(dst_dll))}) -Wait -PassThru",
            "if ($pReg.ExitCode -ne 0) { exit $pReg.ExitCode }",
            f"$pCtl = Start-Process -FilePath {_ps_quote(str(dst_ctl))} -ArgumentList @('register') -Wait -PassThru -WindowStyle Hidden",
            "if ($pCtl.ExitCode -ne 0) { exit $pCtl.ExitCode }",
            "New-Item -Path 'HKLM:\\SOFTWARE\\FrameVCam\\MfVirtualCamera' -Force | Out-Null",
            "Set-ItemProperty -Path 'HKLM:\\SOFTWARE\\FrameVCam\\MfVirtualCamera' -Name 'Registered' -Value 1 -Type DWord",
            "exit 0",
        ])
        ok, code = _run_elevated_powershell("\n".join(steps))
        if ok and is_vcam_mf_driver_registered():
            return (
                True,
                f"已成功注册 Windows 11 原生虚拟摄像头驱动（纯内存零硬盘写入 · 常驻系统设备，位于 {drv_dir}）。\n"
                "系统相机、新版 Teams 及浏览器中将显示为「FrameVCam (MF) (Windows 虚拟摄像头)」，"
                "与经典 DirectShow「FrameVCam」清晰区分且可安全共存。",
            )
        return False, format_mf_register_error(code)

    try:
        if dst_dll.resolve() != src_dll.resolve():
            _stage_dll_file(src_dll, dst_dll)
        if dst_ctl.resolve() != src_ctl.resolve():
            _stage_dll_file(src_ctl, dst_ctl)
    except OSError as exc:
        return False, f"部署 Win11 MF 驱动文件失败：{exc}"

    p_reg = subprocess.run([reg64, "/s", str(dst_dll)], check=False)
    if p_reg.returncode != 0:
        return False, format_mf_register_error(p_reg.returncode)
    p_ctl = subprocess.run([str(dst_ctl), "register"], check=False)
    if p_ctl.returncode != 0:
        return False, format_mf_register_error(p_ctl.returncode)
    return True, f"已注册 Windows 11 原生虚拟摄像头驱动（{VCAM_MF_DEVICE_DISPLAY_NAME}）。"


def ensure_mf_global_shm_via_uac(
    on_ready: Callable[[], bool] | None = None,
    *,
    ctl_path: Path | None = None,
    timeout_ms: int = 8000,
) -> tuple[bool, str]:
    """R2 UAC fallback: launch short-lived elevated `vcam_mf_ctl.exe create_global_shm` to create
    pure-RAM `Global\\VCamMfShmV1` (0 SSD writes), hand off to non-admin Desktop via `on_ready()`,
    then immediately exit the elevated helper."""
    if sys.platform != "win32" or wintypes is None or not hasattr(ctypes, "windll"):
        return False, "仅 Windows 11 支持 Global 纯内存通道。"
    persisted_ctl = installed_vcam_driver_dir() / "vcam_mf_ctl.exe"
    ctl = ctl_path or (persisted_ctl if persisted_ctl.is_file() else None) or find_built_vcam_mf_ctl_exe()
    if ctl is None or not ctl.is_file():
        return False, "未找到 vcam_mf_ctl.exe，请先注册 Windows 11 原生驱动 (MF)。"

    k32 = ctypes.windll.kernel32
    shell32 = ctypes.windll.shell32
    k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateEventW.restype = wintypes.HANDLE
    k32.SetEvent.argtypes = [wintypes.HANDLE]
    k32.SetEvent.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.WaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL, wintypes.DWORD]
    k32.WaitForMultipleObjects.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    SW_HIDE = 0
    WAIT_OBJECT_0 = 0x00000000

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", wintypes.ULONG),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIconOrMonitor", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL

    tag = f"{os.getpid()}_{time.time_ns()}"
    ready_name = f"Local\\VCamMfReady_{tag}"
    ack_name = f"Local\\VCamMfAck_{tag}"

    h_ready = k32.CreateEventW(None, True, False, ready_name)
    h_ack = k32.CreateEventW(None, True, False, ack_name)
    if not h_ready or not h_ack:
        if h_ready:
            k32.CloseHandle(h_ready)
        if h_ack:
            k32.CloseHandle(h_ack)
        return False, "无法创建本地同步事件对象。"

    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = str(ctl)
    sei.lpParameters = f'create_global_shm "{ready_name}" "{ack_name}" {int(timeout_ms)}'
    sei.nShow = SW_HIDE

    try:
        if not shell32.ShellExecuteExW(ctypes.byref(sei)):
            err = int(ctypes.GetLastError())
            return False, format_mf_register_error(err)

        handles = (wintypes.HANDLE * 2)(h_ready, sei.hProcess)
        wait_res = k32.WaitForMultipleObjects(2, handles, False, int(timeout_ms))
        if wait_res != WAIT_OBJECT_0:
            return False, "UAC 预建纯内存通道超时或提权助手异常退出。"

        attached = True if on_ready is None else bool(on_ready())
        k32.SetEvent(h_ack)
        if sei.hProcess:
            k32.WaitForSingleObject(sei.hProcess, 3000)
        if attached:
            return True, "已通过 UAC 兜底预建纯内存 Global\\VCamMfShmV1 通道并成功接管（0 硬盘写入，提权助手已退出）。"
        return False, "纯内存通道已创建，但当前非管理员进程挂载失败。"
    finally:
        if sei.hProcess:
            k32.CloseHandle(sei.hProcess)
        k32.CloseHandle(h_ready)
        k32.CloseHandle(h_ack)


def unregister_vcam_mf_driver(
    dll_path: Path | None = None,
    *,
    ctl_path: Path | None = None,
    elevated: bool = True,
) -> tuple[bool, str]:
    """Remove the persistent L2 System-lifetime `FrameVCam (MF)` camera, unregister COM DLL, and clean up files."""
    if sys.platform != "win32":
        return False, "Windows 11 原生 Media Foundation 驱动仅支持 Windows 11 平台。"
    drv_dir = installed_vcam_driver_dir()
    shm_file = mf_vcam_shm_file_path()
    persisted_dll = drv_dir / "vcam_mf_source64.dll"
    persisted_ctl = drv_dir / "vcam_mf_ctl.exe"

    reg_dll = get_registered_vcam_mf_driver_path()
    dll_to_unreg = (
        dll_path
        or (reg_dll if reg_dll is not None and reg_dll.is_file() else None)
        or (persisted_dll if persisted_dll.is_file() else None)
        or find_built_vcam_mf_driver_dll()
    )
    ctl_to_use = (
        ctl_path
        or (persisted_ctl if persisted_ctl.is_file() else None)
        or find_built_vcam_mf_ctl_exe()
    )
    reg64 = _system_regsvr32("64")

    if elevated:
        steps = ["$ErrorActionPreference = 'Continue'", "$rc = 0"]
        if ctl_to_use is not None and ctl_to_use.is_file():
            steps.append(
                f"$pCtl = Start-Process -FilePath {_ps_quote(str(ctl_to_use))} -ArgumentList @('unregister') -Wait -PassThru -WindowStyle Hidden"
            )
        if dll_to_unreg is not None and dll_to_unreg.is_file():
            steps.append(
                f"$pReg = Start-Process -FilePath {_ps_quote(reg64)} -ArgumentList @('/u', '/s', {_ps_quote(str(dll_to_unreg))}) -Wait -PassThru; if ($pReg.ExitCode -ne 0) {{ $rc = $pReg.ExitCode }}"
            )
        steps.append(
            "Remove-ItemProperty -Path 'HKLM:\\SOFTWARE\\FrameVCam\\MfVirtualCamera' -Name 'Registered' -ErrorAction SilentlyContinue"
        )
        for p in (persisted_dll, persisted_ctl, shm_file):
            steps.append(
                f"if (Test-Path -LiteralPath {_ps_quote(str(p))}) {{ Remove-Item -LiteralPath {_ps_quote(str(p))} -Force -ErrorAction SilentlyContinue }}"
            )
        legacy_shm_dir = installed_vcam_shm_dir()
        steps.append(
            f"if (Test-Path -LiteralPath {_ps_quote(str(legacy_shm_dir))}) {{ Remove-Item -LiteralPath {_ps_quote(str(legacy_shm_dir))} -Recurse -Force -ErrorAction SilentlyContinue }}"
        )
        for p in (persisted_dll, persisted_ctl):
            steps.append(
                f"Get-ChildItem -LiteralPath {_ps_quote(str(drv_dir))} -Filter {_ps_quote(p.name + '.old.*')} -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue"
            )
        steps.append("exit $rc")
        ok, code = _run_elevated_powershell("\n".join(steps))
        if ok and not is_vcam_mf_driver_registered():
            return True, "已卸载 Windows 11 原生驱动 (FrameVCam MF) 并清理系统虚拟摄像头节点（不影响经典 DirectShow 驱动）。"
        return False, f"卸载 Windows 11 原生驱动未完成（退出码 {code}，请关闭占用相机的软件后重试）。"

    if ctl_to_use is not None and ctl_to_use.is_file():
        subprocess.run([str(ctl_to_use), "unregister"], check=False)
    rc = 0
    if dll_to_unreg is not None and dll_to_unreg.is_file():
        rc = subprocess.run([reg64, "/u", "/s", str(dll_to_unreg)], check=False).returncode
    return (rc == 0), ("已卸载 Win11 原生驱动。" if rc == 0 else f"regsvr32 卸载失败 (exit={rc})。")


def is_linux_pipewire_vcam_supported() -> bool:
    """Return True on Linux when PipeWire daemon socket and `libpipewire-0.3` are active."""
    if not sys.platform.startswith("linux"):
        return False
    rc = get_rust_core()
    if rc is not None and hasattr(rc, "pipewire_vcam_supported"):
        try:
            return bool(rc.pipewire_vcam_supported())
        except Exception:
            return False
    return False


def detect_available_backends() -> list[str]:
    if sys.platform == "win32":
        backends: list[str] = []
        has_ds = is_vcam_native_driver_registered()
        has_mf = is_vcam_mf_driver_registered()
        if has_ds:
            backends.append("vcam")
        if has_mf:
            backends.append("vcam_mf")
        backends.extend(["obs", "unitycapture"])
        if not has_ds:
            backends.append("vcam")
        if not has_mf and is_win11_mf_vcam_supported():
            backends.append("vcam_mf")
        return backends
    if sys.platform == "darwin":
        return ["obs"]
    if is_linux_pipewire_vcam_supported():
        return ["pipewire", "v4l2loopback"]
    return ["v4l2loopback", "pipewire"]


def preferred_native_format_for_backend(backend: str | None) -> list[str]:
    """Return ordered pixel format candidates avoiding redundant CPU RGB<->YUV conversion."""
    b = (backend or "").lower()
    if b in ("vcam", "vcam_mf", "vcam+mf", "pipewire"):
        return ["nv12"]
    if sys.platform == "win32" and b in ("obs", ""):
        return ["nv12", "rgb"]
    if sys.platform == "darwin" and b in ("obs", ""):
        return ["uyvy", "rgb"]
    return ["rgb"]


def backend_resolution_warning(backend: str | None, width: int, height: int) -> str | None:
    """Warn when a virtual camera driver silently clips or blacks out unsupported dimensions."""
    b = (backend or "").strip().lower()
    if b == "unitycapture" and (int(width) > 1920 or int(height) > 1080):
        return (
            f"UnityCapture 驱动通常限制最大 1920x1080，当前 {int(width)}x{int(height)} "
            "可能黑屏或裁切；2K/4K/竖屏输出请改选 vcam 或 obs 虚拟摄像头驱动。"
        )
    return None


def diagnose_linux_v4l2loopback(
    *,
    sys_module_dir: Path = Path("/sys/module/v4l2loopback"),
    dev_dir: Path = Path("/dev"),
    can_write: Callable[[Path], bool] | None = None,
) -> tuple[str, str]:
    """Inspect Linux v4l2loopback kernel module & `/dev/video*` readiness without spawning root commands.

    Returns `(code, human_hint)` where `code` is one of:
      - `"ready"`
      - `"module_missing"`
      - `"no_video_device"`
      - `"permission_denied"`
      - `"exclusive_caps_off"`
    """
    if not sys_module_dir.is_dir():
        return (
            "module_missing",
            "未检测到已加载的 v4l2loopback 内核模块。\n"
            "请先安装并加载（若开启了 UEFI Secure Boot，外部内核模块需签名注册 MOK）：\n"
            "  Ubuntu/Debian: sudo apt install v4l2loopback-dkms v4l-utils\n"
            "  Fedora (RPM Fusion): sudo dnf install v4l2loopback\n"
            "  Arch Linux: sudo pacman -S v4l2loopback-dkms linux-headers\n"
            '  加载命令: sudo modprobe v4l2loopback devices=1 exclusive_caps=1 card_label="FrameVCam"',
        )

    video_nodes = sorted(
        p for p in dev_dir.glob("video*") if p.name[5:].isdigit()
    ) if dev_dir.is_dir() else []
    if not video_nodes:
        return (
            "no_video_device",
            "v4l2loopback 模块已加载，但未发现 /dev/video* 设备节点。\n"
            '请重新加载模块：sudo modprobe -r v4l2loopback && sudo modprobe v4l2loopback devices=1 exclusive_caps=1 card_label="FrameVCam"',
        )

    write_check = can_write or (lambda p: os.access(p, os.R_OK | os.W_OK))
    if not any(write_check(node) for node in video_nodes):
        return (
            "permission_denied",
            "检测到 /dev/video* 设备，但当前用户缺少读写权限。\n"
            "请将当前用户加入 video 组后重新登录：sudo usermod -aG video $USER",
        )

    excl_param = sys_module_dir / "parameters" / "exclusive_caps"
    if excl_param.is_file():
        try:
            raw = excl_param.read_text(encoding="utf-8", errors="ignore").strip()
            tokens = [t.strip().upper() for t in raw.split(",") if t.strip()]
            if tokens and all(t in ("0", "N", "FALSE") for t in tokens):
                return (
                    "exclusive_caps_off",
                    "v4l2loopback 已加载，但未启用 exclusive_caps=1（Chrome / Firefox / Zoom 可能无法识别虚拟摄像头）。\n"
                    '建议重载：sudo modprobe -r v4l2loopback && sudo modprobe v4l2loopback devices=1 exclusive_caps=1 card_label="FrameVCam"',
                )
        except OSError:
            pass

    return ("ready", "v4l2loopback 虚拟摄像头设备已就绪。")


def build_missing_driver_help() -> str:
    if sys.platform == "darwin":
        dal_exists = MACOS_DAL_PLUGIN_PATH.exists()
        if not dal_exists:
            return (
                "未检测到 macOS 12 OBS 虚拟摄像头 DAL 插件 "
                "(/Library/CoreMediaIO/Plug-Ins/DAL/obs-mac-virtualcam.plugin)。\n"
                "请安装 Intel 版 OBS Studio (29.x/30.x)，打开 OBS 后点击一次“启动虚拟摄像机”再停止并退出 OBS。"
            )
        return (
            "OBS 虚拟摄像头打开失败。请确认已使用兼容 macOS 12 的 pyvirtualcam 版本，"
            "并在“系统偏好设置 -> 安全性与隐私 -> 相机”中允许当前应用访问。"
        )
    if sys.platform == "win32":
        return (
            "未检测到可用的 Windows 虚拟摄像头驱动。\n"
            "可点击「注册 FrameVCam 独立驱动」安装自带的 FrameVCam 虚拟摄像头（推荐，免装 OBS 且零冲突），"
            "或安装 OBS Studio / UnityCapture 驱动后重试。"
        )
    code, hint = diagnose_linux_v4l2loopback()
    if code == "ready":
        return (
            "Linux v4l2loopback 设备已加载但打开失败（可能正被其他应用占用或当前分辨率不受支持）。\n"
            '可尝试关闭占用程序，或重新加载：sudo modprobe -r v4l2loopback && sudo modprobe v4l2loopback devices=1 exclusive_caps=1 card_label="FrameVCam"'
        )
    return hint


class VirtualCamOutput:
    """Thin lifecycle manager supporting FrameVCam DirectShow (`vcam`), pure-RAM Windows 11 MF (`vcam_mf`),
    auto dual-feed coexistence, and `pyvirtualcam` backends (0 bytes SSD writes)."""

    def __init__(
        self,
        shm_channel: str = VCAM_VIRTUALCAM_SHM_CHANNEL,
        mf_shm_channel: str = VCAM_MF_GLOBAL_SHM_CHANNEL,
    ) -> None:
        self._lock = threading.RLock()
        self._cam = None
        self._shm_writer = None
        self._mf_shm_writer = None
        self._pw_cam = None
        self._shm_channel = shm_channel
        self._mf_shm_channel = mf_shm_channel
        self._next_pace_ts = 0.0
        self._width = 1280
        self._height = 720
        self._fps = 30
        self._backend_name = ""
        self._device_name = ""
        self._pixel_format = "rgb"

    @property
    def is_open(self) -> bool:
        with self._lock:
            return (
                self._cam is not None
                or self._shm_writer is not None
                or self._mf_shm_writer is not None
                or self._pw_cam is not None
            )

    @property
    def uses_mf_channel(self) -> bool:
        with self._lock:
            return self._mf_shm_writer is not None

    @property
    def is_mf_attached(self) -> bool:
        with self._lock:
            if self._mf_shm_writer is None:
                return False
            return bool(getattr(self._mf_shm_writer, "is_attached", True))

    def attach_mf_now(self) -> bool:
        """Immediately attempt to attach pure-RAM Global\\VCamMfShmV1 (used by R2 UAC fallback)."""
        with self._lock:
            if self._mf_shm_writer is None:
                return False
            if hasattr(self._mf_shm_writer, "try_attach"):
                return bool(self._mf_shm_writer.try_attach())
            return bool(getattr(self._mf_shm_writer, "is_attached", True))

    @property
    def pixel_format(self) -> str:
        """Active negotiated pixel format: 'nv12' | 'uyvy' | 'i420' | 'rgb'."""
        with self._lock:
            return self._pixel_format

    @property
    def device_info(self) -> str:
        with self._lock:
            if not self.is_open:
                return ""
            return f"{self._device_name} ({self._backend_name}, {self._pixel_format.upper()})"

    def _open_native_vcam(
        self,
        width: int,
        height: int,
        fps: int,
        *,
        use_dshow: bool = True,
        use_mf: bool = False,
    ) -> str:
        rc = get_rust_core()
        if rc is None or not hasattr(rc, "RustShmVideoWriter"):
            raise RuntimeError("Rust 共享内存内核 (vcam_core.RustShmVideoWriter) 不可用。")

        ds_writer = rc.RustShmVideoWriter(self._shm_channel) if use_dshow else None
        mf_writer = None
        if use_mf:
            # 100% pure-RAM Global\VCamMfShmV1 lazy attachment (R1 zero-UAC, 0 bytes SSD write; R2 UAC fallback supported)
            mf_writer = rc.RustShmVideoWriter(self._mf_shm_channel, None, True)

        self._shm_writer = ds_writer
        self._mf_shm_writer = mf_writer
        self._width = int(width)
        self._height = int(height)
        self._fps = max(1, int(fps))
        if ds_writer is not None and mf_writer is not None:
            self._backend_name = "vcam+mf"
            self._device_name = f"{VCAM_DEVICE_DISPLAY_NAME} + {VCAM_MF_DEVICE_DISPLAY_NAME}"
        elif mf_writer is not None:
            self._backend_name = "vcam_mf"
            self._device_name = VCAM_MF_DEVICE_DISPLAY_NAME
        else:
            self._backend_name = "vcam"
            self._device_name = VCAM_DEVICE_DISPLAY_NAME
        self._pixel_format = "nv12"
        self._next_pace_ts = time.perf_counter()
        return self.device_info

    def _open_pipewire_vcam(
        self,
        width: int,
        height: int,
        fps: int,
        *,
        pixel_format: str = "nv12",
    ) -> str:
        rc = get_rust_core()
        if rc is None or not hasattr(rc, "RustPipeWireVirtualCam"):
            raise RuntimeError("Rust PipeWire 虚拟摄像头内核 (vcam_core.RustPipeWireVirtualCam) 不可用。")
        pw = rc.RustPipeWireVirtualCam(
            int(width),
            int(height),
            max(1, int(fps)),
            pixel_format,
            VCAM_DEVICE_DISPLAY_NAME,
        )
        self._pw_cam = pw
        self._width = int(width)
        self._height = int(height)
        self._fps = max(1, int(fps))
        self._backend_name = "pipewire"
        self._device_name = VCAM_DEVICE_DISPLAY_NAME
        self._pixel_format = str(getattr(pw, "pixel_format", pixel_format))
        self._next_pace_ts = time.perf_counter()
        return self.device_info

    def open(
        self,
        width: int = 1280,
        height: int = 720,
        fps: int = 30,
        preferred_backend: str = "auto",
        prefer_native_format: bool = True,
    ) -> str:
        with self._lock:
            self.close()
            pref = (preferred_backend or "auto").strip().lower()
            if pref == "v4l2":
                pref = "v4l2loopback"
            if pref == "vcam":
                return self._open_native_vcam(width, height, fps, use_dshow=True, use_mf=False)
            if pref == "vcam_mf":
                return self._open_native_vcam(width, height, fps, use_dshow=False, use_mf=True)
            if pref == "pipewire":
                fmt = "nv12" if prefer_native_format else "rgb"
                return self._open_pipewire_vcam(width, height, fps, pixel_format=fmt)

            # In auto mode on Windows, feed whichever native FrameVCam drivers are registered (or BOTH simultaneously!).
            if pref == "auto" and sys.platform == "win32":
                has_ds = is_vcam_native_driver_registered()
                has_mf = is_vcam_mf_driver_registered()
                if has_ds or has_mf:
                    try:
                        return self._open_native_vcam(width, height, fps, use_dshow=has_ds, use_mf=has_mf)
                    except Exception:
                        pass

            # In auto mode on Linux, prefer rootless Secure-Boot-safe PipeWire when daemon is active,
            # falling back seamlessly to v4l2loopback if PipeWire is unavailable.
            if pref == "auto" and sys.platform.startswith("linux") and is_linux_pipewire_vcam_supported():
                try:
                    fmt = "nv12" if prefer_native_format else "rgb"
                    return self._open_pipewire_vcam(width, height, fps, pixel_format=fmt)
                except Exception:
                    pass

            try:
                import pyvirtualcam
            except ImportError as exc:
                raise RuntimeError("未安装 pyvirtualcam，请先按平台依赖文件安装。") from exc

            fmt_map = {
                "rgb": pyvirtualcam.PixelFormat.RGB,
                "nv12": pyvirtualcam.PixelFormat.NV12,
                "uyvy": pyvirtualcam.PixelFormat.UYVY,
                "i420": pyvirtualcam.PixelFormat.I420,
            }

            backends: list[str | None]
            if pref and pref != "auto":
                backends = [pref]
            else:
                backends = [
                    b for b in detect_available_backends() if b not in ("vcam", "vcam_mf", "pipewire")
                ] + [None]

            last_err: Exception | None = None
            for backend in backends:
                fmt_candidates = preferred_native_format_for_backend(backend) if prefer_native_format else ["rgb"]
                for fmt_key in fmt_candidates:
                    try:
                        kwargs = {
                            "width": int(width),
                            "height": int(height),
                            "fps": int(fps),
                            "fmt": fmt_map[fmt_key],
                        }
                        if backend is not None:
                            kwargs["backend"] = backend
                        cam = pyvirtualcam.Camera(**kwargs)
                        self._cam = cam
                        self._width = int(width)
                        self._height = int(height)
                        self._fps = int(fps)
                        self._backend_name = str(cam.backend)
                        self._device_name = str(cam.device)
                        self._pixel_format = fmt_key
                        return self.device_info
                    except Exception as exc:
                        last_err = exc

            raise RuntimeError(f"{build_missing_driver_help()}\n\n底层详情：{last_err}") from last_err

    def send(self, frame: np.ndarray) -> None:
        """Send a frame in either active native format or RGB24 (auto-converted if needed)."""
        with self._lock:
            shm_w = self._shm_writer
            mf_w = self._mf_shm_writer
            pw_cam = self._pw_cam
            cam = self._cam
            w, h, fps = self._width, self._height, self._fps
            pix_fmt = self._pixel_format

        if pw_cam is not None:
            if pix_fmt != "rgb" and frame.ndim == 3 and frame.shape == (h, w, 3):
                frame = convert_rgb_to_vcam_format(frame, pix_fmt)
            elif not frame.flags["C_CONTIGUOUS"]:
                frame = np.ascontiguousarray(frame)
            flat = frame.reshape(-1)
            with self._lock:
                if self._pw_cam is pw_cam:
                    pw_cam.send_frame(flat)
            return

        if shm_w is not None or mf_w is not None:
            if frame.ndim == 3 and frame.shape == (h, w, 3):
                frame = convert_rgb_to_vcam_format(frame, "nv12")
            elif not frame.flags["C_CONTIGUOUS"]:
                frame = np.ascontiguousarray(frame)
            flat = frame.reshape(-1)
            ts = time.monotonic_ns()
            with self._lock:
                # Re-verify writers are still open under lock so concurrent close() cannot race
                if self._shm_writer is not None:
                    self._shm_writer.write_frame(
                        flat, w, h, fps, 1, "nv12", 0, False, ts,
                    )
                if self._mf_shm_writer is not None:
                    self._mf_shm_writer.write_frame(
                        flat, w, h, fps, 1, "nv12", 0, False, ts,
                    )
            return

        if cam is None:
            return
        if pix_fmt == "rgb":
            if frame.shape != (h, w, 3):
                raise ValueError(
                    f"Expected frame {(h, w, 3)}, got {frame.shape}"
                )
            if not frame.flags["C_CONTIGUOUS"]:
                frame = np.ascontiguousarray(frame)
            with self._lock:
                if self._cam is cam:
                    self._cam.send(frame)
            return

        # Allow callers (e.g. standby test card) to still pass RGB24 seamlessly
        if frame.ndim == 3 and frame.shape == (h, w, 3):
            frame = convert_rgb_to_vcam_format(frame, pix_fmt)
        elif not frame.flags["C_CONTIGUOUS"]:
            frame = np.ascontiguousarray(frame)
        with self._lock:
            if self._cam is cam:
                self._cam.send(frame)

    def set_inactive(self) -> None:
        """Signal disconnect/idle to native SHM / PipeWire drivers so consumers immediately show standby."""
        with self._lock:
            for writer in (self._shm_writer, self._mf_shm_writer, self._pw_cam):
                if writer is not None:
                    try:
                        writer.set_inactive()
                    except Exception:
                        pass

    def sleep_until_next_frame(self) -> None:
        with self._lock:
            use_pace = (
                self._shm_writer is not None
                or self._mf_shm_writer is not None
                or self._pw_cam is not None
            )
            fps = self._fps
            cam = self._cam
        if use_pace:
            interval = 1.0 / max(1.0, float(fps))
            self._next_pace_ts += interval
            now = time.perf_counter()
            if self._next_pace_ts < now - interval:
                self._next_pace_ts = now
            rem = self._next_pace_ts - now
            if rem > 0.002:
                time.sleep(rem - 0.001)
            while time.perf_counter() < self._next_pace_ts:
                time.sleep(0)
            return
        if cam is not None:
            cam.sleep_until_next_frame()

    def close(self) -> None:
        with self._lock:
            for writer in (self._shm_writer, self._mf_shm_writer):
                if writer is not None:
                    try:
                        writer.set_inactive()
                    except Exception:
                        pass
            self._shm_writer = None
            self._mf_shm_writer = None
            if self._pw_cam is not None:
                try:
                    self._pw_cam.set_inactive()
                    self._pw_cam.close()
                except Exception:
                    pass
                self._pw_cam = None
            if self._cam is not None:
                try:
                    self._cam.close()
                except Exception:
                    pass
                self._cam = None
            self._backend_name = ""
            self._device_name = ""
            self._pixel_format = "rgb"
