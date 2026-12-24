"""Cross-platform virtual camera output wrapper with native VCam DirectShow SHM & NV12/UYVY support."""

from __future__ import annotations

import ctypes
from pathlib import Path
import sys
import time

import numpy as np

from vcam_desktop.media.pipeline import convert_rgb_to_vcam_format
from vcam_desktop.rust_bridge import get_rust_core

MACOS_DAL_PLUGIN_PATH = Path("/Library/CoreMediaIO/Plug-Ins/DAL/obs-mac-virtualcam.plugin")
VCAM_DSHOW_CLSID = "{7C4E9B21-6F3A-4D88-B9E2-5A1D3F8E4C01}"
VCAM_DEFAULT_SHM_CHANNEL = "VCamVideoShmV1"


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


def is_vcam_native_driver_registered() -> bool:
    """Return True if VCam standalone DirectShow driver CLSID is registered on Windows."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            rf"SOFTWARE\Classes\CLSID\{VCAM_DSHOW_CLSID}",
        ):
            return True
    except OSError:
        return False


def register_vcam_native_driver(
    dll_path: Path | None = None,
    *,
    elevated: bool = True,
) -> tuple[bool, str]:
    """Register `vcam_virtualcam64.dll` via `regsvr32` (uses UAC elevation by default on Windows)."""
    if sys.platform != "win32":
        return False, "独立 DirectShow 虚拟摄像头驱动仅支持 Windows 平台。"
    dll = dll_path or find_built_vcam_driver_dll()
    if dll is None or not dll.is_file():
        return False, "未找到 vcam_virtualcam64.dll，请先构建 crates/vcam-vcam-dshow。"
    if elevated:
        rc = int(
            ctypes.windll.shell32.ShellExecuteW(
                None,
                "runas",
                "regsvr32.exe",
                f'/s "{dll}"',
                None,
                1,
            )
        )
        if rc > 32:
            return True, f"已请求管理员权限注册 VCam 独立虚拟摄像头 ({dll.name})；同意 UAC 后即可在会议/OBS 中选择「VCam Virtual Camera」。"
        return False, f"未能拉起管理员注册流程（错误码 {rc}），请右键以管理员身份运行 regsvr32 \"{dll}\"。"
    import subprocess

    proc = subprocess.run(["regsvr32.exe", "/s", str(dll)], check=False)
    if proc.returncode == 0:
        return True, f"已注册 VCam Virtual Camera ({dll})。"
    return False, f"regsvr32 注册失败 (exit={proc.returncode})，需要管理员权限。"


def unregister_vcam_native_driver(
    dll_path: Path | None = None,
    *,
    elevated: bool = True,
) -> tuple[bool, str]:
    """Unregister `vcam_virtualcam64.dll` via `regsvr32 /u`."""
    if sys.platform != "win32":
        return False, "独立 DirectShow 虚拟摄像头驱动仅支持 Windows 平台。"
    dll = dll_path or find_built_vcam_driver_dll()
    if dll is None or not dll.is_file():
        return False, "未找到 vcam_virtualcam64.dll。"
    if elevated:
        rc = int(
            ctypes.windll.shell32.ShellExecuteW(
                None,
                "runas",
                "regsvr32.exe",
                f'/u /s "{dll}"',
                None,
                1,
            )
        )
        if rc > 32:
            return True, "已请求管理员权限卸载 VCam 独立虚拟摄像头驱动。"
        return False, f"未能拉起管理员卸载流程（错误码 {rc}）。"
    import subprocess

    proc = subprocess.run(["regsvr32.exe", "/u", "/s", str(dll)], check=False)
    if proc.returncode == 0:
        return True, "已卸载 VCam Virtual Camera 驱动。"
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
            "可点击「注册 VCam 独立驱动」安装自带的 VCam Virtual Camera（推荐，免装 OBS 且零冲突），"
            "或安装 OBS Studio / UnityCapture 驱动后重试。"
        )
    return "未检测到可用的虚拟摄像头驱动（Linux 请加载 v4l2loopback 内核模块）。"


class VirtualCamOutput:
    """Thin lifecycle manager supporting VCam native SHM DirectShow (`vcam`) and `pyvirtualcam` backends."""

    def __init__(self, shm_channel: str = VCAM_DEFAULT_SHM_CHANNEL) -> None:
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
        self._device_name = "VCam Virtual Camera"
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
