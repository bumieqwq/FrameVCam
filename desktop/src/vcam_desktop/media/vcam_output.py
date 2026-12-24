"""Cross-platform virtual camera output wrapper with native NV12/UYVY zero-roundtrip support."""

from __future__ import annotations

from pathlib import Path
import sys

import numpy as np

from vcam_desktop.media.pipeline import convert_rgb_to_vcam_format

MACOS_DAL_PLUGIN_PATH = Path("/Library/CoreMediaIO/Plug-Ins/DAL/obs-mac-virtualcam.plugin")


def detect_available_backends() -> list[str]:
    if sys.platform == "win32":
        return ["obs", "unitycapture"]
    if sys.platform == "darwin":
        return ["obs"]
    return ["v4l2loopback"]


def preferred_native_format_for_backend(backend: str | None) -> list[str]:
    """Return ordered pixel format candidates avoiding redundant CPU RGB<->YUV conversion."""
    b = (backend or "").lower()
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
            "可能黑屏或裁切；2K/4K/竖屏输出请改选 obs 虚拟摄像头驱动。"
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
            "请安装 OBS Studio（内置 OBS Virtual Camera），或注册开源 UnityCapture 驱动后重试。"
        )
    return "未检测到可用的虚拟摄像头驱动（Linux 请加载 v4l2loopback 内核模块）。"


class VirtualCamOutput:
    """Thin lifecycle manager around pyvirtualcam.Camera with native NV12/UYVY negotiation."""

    def __init__(self) -> None:
        self._cam = None
        self._width = 1280
        self._height = 720
        self._fps = 30
        self._backend_name = ""
        self._device_name = ""
        self._pixel_format = "rgb"

    @property
    def is_open(self) -> bool:
        return self._cam is not None

    @property
    def pixel_format(self) -> str:
        """Active negotiated pixel format: 'nv12' | 'uyvy' | 'i420' | 'rgb'."""
        return self._pixel_format

    @property
    def device_info(self) -> str:
        if not self.is_open:
            return ""
        return f"{self._device_name} ({self._backend_name}, {self._pixel_format.upper()})"

    def open(
        self,
        width: int = 1280,
        height: int = 720,
        fps: int = 30,
        preferred_backend: str = "auto",
        prefer_native_format: bool = True,
    ) -> str:
        self.close()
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
        if preferred_backend and preferred_backend != "auto":
            backends = [preferred_backend]
        else:
            backends = [*detect_available_backends(), None]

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

    def sleep_until_next_frame(self) -> None:
        if self._cam is not None:
            self._cam.sleep_until_next_frame()

    def close(self) -> None:
        if self._cam is not None:
            try:
                self._cam.close()
            except Exception:
                pass
            self._cam = None
            self._backend_name = ""
            self._device_name = ""
            self._pixel_format = "rgb"
