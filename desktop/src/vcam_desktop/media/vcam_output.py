"""Cross-platform virtual camera output wrapper with native FrameVCam DirectShow SHM & NV12/UYVY support."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import numpy as np

from vcam_desktop.media.pipeline import convert_rgb_to_vcam_format
from vcam_desktop.net.obs_plugin_installer import _ps_quote, _run_elevated_powershell
from vcam_desktop.rust_bridge import get_rust_core

MACOS_DAL_PLUGIN_PATH = Path("/Library/CoreMediaIO/Plug-Ins/DAL/obs-mac-virtualcam.plugin")
VCAM_DSHOW_CLSID = "{7C4E9B21-6F3A-4D88-B9E2-5A1D3F8E4C01}"
VCAM_DEFAULT_SHM_CHANNEL = "VCamVideoShmV1"
VCAM_VIRTUALCAM_SHM_CHANNEL = "VCamVirtualCamShmV1"
VCAM_DEVICE_DISPLAY_NAME = "FrameVCam"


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


def detect_available_backends() -> list[str]:
    if sys.platform == "win32":
        if is_vcam_native_driver_registered():
            return ["vcam", "obs", "unitycapture"]
        return ["obs", "unitycapture", "vcam"]
    if sys.platform == "darwin":
        return ["obs"]
    return ["v4l2loopback"]


def preferred_native_format_for_backend(backend: str | None) -> list[str]:
    """Return ordered pixel format candidates avoiding redundant CPU RGB<->YUV conversion."""
    b = (backend or "").lower()
    if b == "vcam":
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
    return "未检测到可用的虚拟摄像头驱动（Linux 请加载 v4l2loopback 内核模块）。"


class VirtualCamOutput:
    """Thin lifecycle manager supporting FrameVCam native SHM DirectShow (`vcam`) and `pyvirtualcam` backends."""

    def __init__(self, shm_channel: str = VCAM_VIRTUALCAM_SHM_CHANNEL) -> None:
        self._cam = None
        self._shm_writer = None
        self._shm_channel = shm_channel
        self._next_pace_ts = 0.0
        self._width = 1280
        self._height = 720
        self._fps = 30
        self._backend_name = ""
        self._device_name = ""
        self._pixel_format = "rgb"

    @property
    def is_open(self) -> bool:
        return self._cam is not None or self._shm_writer is not None

    @property
    def pixel_format(self) -> str:
        """Active negotiated pixel format: 'nv12' | 'uyvy' | 'i420' | 'rgb'."""
        return self._pixel_format

    @property
    def device_info(self) -> str:
        if not self.is_open:
            return ""
        return f"{self._device_name} ({self._backend_name}, {self._pixel_format.upper()})"

    def _open_native_vcam(self, width: int, height: int, fps: int) -> str:
        rc = get_rust_core()
        if rc is None or not hasattr(rc, "RustShmVideoWriter"):
            raise RuntimeError("Rust 共享内存内核 (vcam_core.RustShmVideoWriter) 不可用。")
        writer = rc.RustShmVideoWriter(self._shm_channel)
        self._shm_writer = writer
        self._width = int(width)
        self._height = int(height)
        self._fps = max(1, int(fps))
        self._backend_name = "vcam"
        self._device_name = VCAM_DEVICE_DISPLAY_NAME
        self._pixel_format = "nv12"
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
        self.close()
        pref = (preferred_backend or "auto").strip().lower()
        if pref == "vcam":
            return self._open_native_vcam(width, height, fps)

        # In auto mode on Windows, prefer native VCam Virtual Camera if registered!
        if pref == "auto" and sys.platform == "win32" and is_vcam_native_driver_registered():
            try:
                return self._open_native_vcam(width, height, fps)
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
            backends = [b for b in detect_available_backends() if b != "vcam"] + [None]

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
        if self._shm_writer is not None:
            if frame.ndim == 3 and frame.shape == (self._height, self._width, 3):
                frame = convert_rgb_to_vcam_format(frame, "nv12")
            elif not frame.flags["C_CONTIGUOUS"]:
                frame = np.ascontiguousarray(frame)
            flat = frame.reshape(-1)
            self._shm_writer.write_frame(
                flat,
                self._width,
                self._height,
                self._fps,
                1,
                "nv12",
                0,
                False,
                time.monotonic_ns(),
            )
            return

        if self._cam is None:
            return
        if self._pixel_format == "rgb":
            if frame.shape != (self._height, self._width, 3):
                raise ValueError(
                    f"Expected frame {(self._height, self._width, 3)}, got {frame.shape}"
                )
            if not frame.flags["C_CONTIGUOUS"]:
                frame = np.ascontiguousarray(frame)
            self._cam.send(frame)
            return

        # Allow callers (e.g. standby test card) to still pass RGB24 seamlessly
        if frame.ndim == 3 and frame.shape == (self._height, self._width, 3):
            frame = convert_rgb_to_vcam_format(frame, self._pixel_format)
        elif not frame.flags["C_CONTIGUOUS"]:
            frame = np.ascontiguousarray(frame)
        self._cam.send(frame)

    def set_inactive(self) -> None:
        """Signal disconnect/idle to native SHM driver so consumers immediately show standby."""
        if self._shm_writer is not None:
            try:
                self._shm_writer.set_inactive()
            except Exception:
                pass

    def sleep_until_next_frame(self) -> None:
        if self._shm_writer is not None:
            interval = 1.0 / max(1.0, float(self._fps))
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
        if self._cam is not None:
            self._cam.sleep_until_next_frame()

    def close(self) -> None:
        if self._shm_writer is not None:
            try:
                self._shm_writer.set_inactive()
            except Exception:
                pass
            self._shm_writer = None
        if self._cam is not None:
            try:
                self._cam.close()
            except Exception:
                pass
            self._cam = None
        self._backend_name = ""
        self._device_name = ""
        self._pixel_format = "rgb"
