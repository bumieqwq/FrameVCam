"""Cross-platform virtual camera output wrapper with native FrameVCam DirectShow SHM & NV12/UYVY support."""

from __future__ import annotations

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


def installed_vcam_driver_dir() -> Path:
    """Return persistent system-readable driver directory (`%ProgramData%\\FrameVCam\\drivers`)."""
    prog_data = Path(os.environ.get("ProgramData", r"C:\ProgramData"))
    return prog_data / "FrameVCam" / "drivers"


def get_registered_vcam_driver_path() -> Path | None:
    """Return the registered `InprocServer32` DLL path for FrameVCam DirectShow driver, or None."""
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


def is_vcam_native_driver_registered() -> bool:
    """Return True if FrameVCam DirectShow CLSID is registered AND its backing DLL exists on disk."""
    if sys.platform != "win32":
        return False
    reg_path = get_registered_vcam_driver_path()
    return reg_path is not None and reg_path.is_file()


def register_vcam_native_driver(
    dll_path: Path | None = None,
    *,
    elevated: bool = True,
    persist_to_programdata: bool = True,
) -> tuple[bool, str]:
    """Deploy `vcam_virtualcam64.dll` to `%ProgramData%\\FrameVCam\\drivers` and register via `regsvr32`."""
    if sys.platform != "win32":
        return False, "独立 DirectShow 虚拟摄像头驱动仅支持 Windows 平台。"
    dll = dll_path or find_built_vcam_driver_dll()
    if dll is None or not dll.is_file():
        return False, "未找到 vcam_virtualcam64.dll，请先构建 crates/vcam-vcam-dshow。"

    target_dll = (installed_vcam_driver_dir() / dll.name) if persist_to_programdata else dll
    if elevated:
        copy_block = ""
        if target_dll.resolve() != dll.resolve():
            copy_block = (
                f"New-Item -ItemType Directory -Force -Path {_ps_quote(str(target_dll.parent))} | Out-Null; "
                f"Copy-Item -LiteralPath {_ps_quote(str(dll))} -Destination {_ps_quote(str(target_dll))} -Force; "
                f"Unblock-File -LiteralPath {_ps_quote(str(target_dll))} -ErrorAction SilentlyContinue; "
                f"icacls {_ps_quote(str(target_dll.parent))} /grant '*S-1-5-19:(OI)(CI)RX' '*S-1-5-32-545:(OI)(CI)RX' '*S-1-15-2-1:(OI)(CI)RX' /Q | Out-Null; "
            )
        ps = (
            "$ErrorActionPreference = 'Stop'; "
            f"{copy_block}"
            f"$p = Start-Process -FilePath 'regsvr32.exe' -ArgumentList @('/s', {_ps_quote(str(target_dll))}) -Wait -PassThru; "
            "exit $p.ExitCode"
        )
        ok, code = _run_elevated_powershell(ps)
        if ok and is_vcam_native_driver_registered():
            return (
                True,
                f"已成功注册 FrameVCam 独立虚拟摄像头驱动（{target_dll}）。\n"
                "现在可在浏览器（Chrome/Edge）、微信、QQ、会议软件与 OBS 中选择「FrameVCam」。",
            )
        return (
            False,
            f"管理员注册未完成（退出码 {code}，可能取消了 UAC 或旧驱动正被其他软件占用）。\n"
            f"请关闭正在使用虚拟摄像头的软件后重试，或以管理员身份运行 regsvr32 \"{dll}\"。",
        )

    if target_dll.resolve() != dll.resolve():
        try:
            target_dll.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dll, target_dll)
        except OSError as exc:
            return False, f"复制驱动到 {target_dll} 失败：{exc}"
    proc = subprocess.run(["regsvr32.exe", "/s", str(target_dll)], check=False)
    if proc.returncode == 0:
        return True, f"已注册 {VCAM_DEVICE_DISPLAY_NAME} 虚拟摄像头驱动 ({target_dll})。"
    return False, f"regsvr32 注册失败 (exit={proc.returncode})，需要管理员权限。"


def unregister_vcam_native_driver(
    dll_path: Path | None = None,
    *,
    elevated: bool = True,
) -> tuple[bool, str]:
    """Unregister `vcam_virtualcam64.dll` via `regsvr32 /u` and clean up `%ProgramData%\\FrameVCam\\drivers`."""
    if sys.platform != "win32":
        return False, "独立 DirectShow 虚拟摄像头驱动仅支持 Windows 平台。"
    reg_dll = get_registered_vcam_driver_path()
    dll = dll_path or (reg_dll if reg_dll is not None and reg_dll.is_file() else None) or find_built_vcam_driver_dll()
    if dll is None or not dll.is_file():
        return False, "未找到已注册的 vcam_virtualcam64.dll。"

    persisted_dir = installed_vcam_driver_dir()
    persisted_dll = persisted_dir / "vcam_virtualcam64.dll"
    if elevated:
        ps = (
            "$ErrorActionPreference = 'Continue'; "
            f"$p = Start-Process -FilePath 'regsvr32.exe' -ArgumentList @('/u', '/s', {_ps_quote(str(dll))}) -Wait -PassThru; "
            f"if (Test-Path -LiteralPath {_ps_quote(str(persisted_dll))}) {{ Remove-Item -LiteralPath {_ps_quote(str(persisted_dll))} -Force -ErrorAction SilentlyContinue }}; "
            f"if ((Test-Path -LiteralPath {_ps_quote(str(persisted_dir))}) -and @(Get-ChildItem -LiteralPath {_ps_quote(str(persisted_dir))} -ErrorAction SilentlyContinue).Count -eq 0) {{ Remove-Item -LiteralPath {_ps_quote(str(persisted_dir))} -Force -ErrorAction SilentlyContinue }}; "
            "exit $p.ExitCode"
        )
        ok, code = _run_elevated_powershell(ps)
        if ok and not is_vcam_native_driver_registered():
            return True, "已卸载 FrameVCam 独立虚拟摄像头驱动并清理持久化文件。"
        return False, f"卸载未完成（退出码 {code}，请先关闭占用虚拟摄像头的软件后重试）。"

    proc = subprocess.run(["regsvr32.exe", "/u", "/s", str(dll)], check=False)
    if proc.returncode == 0:
        try:
            if persisted_dll.is_file():
                persisted_dll.unlink()
        except OSError:
            pass
        return True, f"已卸载 {VCAM_DEVICE_DISPLAY_NAME} 虚拟摄像头驱动。"
    return False, f"regsvr32 卸载失败 (exit={proc.returncode})。"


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
