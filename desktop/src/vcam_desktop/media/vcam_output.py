"""Cross-platform virtual camera output wrapper (Windows OBS/UnityCapture & macOS 12.7 OBS DAL)."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

MACOS_DAL_PLUGIN_PATH = Path("/Library/CoreMediaIO/Plug-Ins/DAL/obs-mac-virtualcam.plugin")


def detect_available_backends() -> list[str]:
    if sys.platform == "win32":
        return ["obs", "unitycapture"]
    if sys.platform == "darwin":
        return ["obs"]
    return ["v4l2loopback"]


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
    """Thin lifecycle manager around pyvirtualcam.Camera."""

    def __init__(self) -> None:
        self._cam = None
        self._width = 1280
        self._height = 720
        self._fps = 30
        self._backend_name = ""
        self._device_name = ""

    @property
    def is_open(self) -> bool:
        return self._cam is not None

    @property
    def device_info(self) -> str:
        if not self.is_open:
            return ""
        return f"{self._device_name} ({self._backend_name})"

    def open(
        self,
        width: int = 1280,
        height: int = 720,
        fps: int = 30,
        preferred_backend: str = "auto",
    ) -> str:
        self.close()
        try:
            import pyvirtualcam
        except ImportError as exc:
            raise RuntimeError("未安装 pyvirtualcam，请先按平台依赖文件安装。") from exc

        backends: list[str | None]
        if preferred_backend and preferred_backend != "auto":
            backends = [preferred_backend]
        else:
            backends = [*detect_available_backends(), None]

        last_err: Exception | None = None
        for backend in backends:
            try:
                kwargs = {
                    "width": int(width),
                    "height": int(height),
                    "fps": int(fps),
                    "fmt": pyvirtualcam.PixelFormat.RGB,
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
                return self.device_info
            except Exception as exc:
                last_err = exc

        raise RuntimeError(f"{build_missing_driver_help()}\n\n底层详情：{last_err}") from last_err

    def send(self, frame_rgb: np.ndarray) -> None:
        if self._cam is None:
            return
        if frame_rgb.shape != (self._height, self._width, 3):
            raise ValueError(
                f"Expected frame {(self._height, self._width, 3)}, got {frame_rgb.shape}"
            )
        if not frame_rgb.flags["C_CONTIGUOUS"]:
            frame_rgb = np.ascontiguousarray(frame_rgb)
        self._cam.send(frame_rgb)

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
