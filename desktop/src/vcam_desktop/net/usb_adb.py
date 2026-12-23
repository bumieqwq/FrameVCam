"""ADB USB wired reverse-tunnel helper with multi-device physical phone auto-selection."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import sys


@dataclass(frozen=True)
class AdbDevice:
    """Single entry parsed from `adb devices -l`."""

    serial: str
    state: str
    model: str = ""
    device: str = ""
    transport_id: str = ""

    @property
    def is_emulator(self) -> bool:
        return self.serial.startswith("emulator-") or self.model.lower().startswith("sdk_gphone")

    @property
    def display_name(self) -> str:
        if self.model:
            return f"{self.model} ({self.serial})"
        return self.serial


def find_adb_binary() -> str | None:
    """Locate `adb` on PATH or in standard Windows/macOS/Linux Android SDK folders."""
    found = shutil.which("adb")
    if found:
        return found

    candidates: list[Path] = []
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidates.append(Path(local_app) / "Android" / "Sdk" / "platform-tools" / "adb.exe")
        for env_key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
            val = os.environ.get(env_key, "")
            if val:
                candidates.append(Path(val) / "platform-tools" / "adb.exe")
    else:
        home = Path.home()
        candidates.append(home / "Library" / "Android" / "sdk" / "platform-tools" / "adb")
        candidates.append(home / "Android" / "Sdk" / "platform-tools" / "adb")
        for env_key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
            val = os.environ.get(env_key, "")
            if val:
                candidates.append(Path(val) / "platform-tools" / "adb")

    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def parse_adb_devices(output: str) -> list[AdbDevice]:
    """Parse `adb devices -l` stdout into structured AdbDevice entries."""
    devices: list[AdbDevice] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial = parts[0]
        state = parts[1]
        meta: dict[str, str] = {}
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                meta[k] = v
        devices.append(
            AdbDevice(
                serial=serial,
                state=state,
                model=meta.get("model", "").replace("_", " "),
                device=meta.get("device", ""),
                transport_id=meta.get("transport_id", ""),
            )
        )
    return devices


def select_preferred_device(
    devices: list[AdbDevice],
    serial: str | None = None,
) -> AdbDevice | None:
    """Pick explicit serial if given, else prefer online physical phone over emulator."""
    online = [d for d in devices if d.state == "device"]
    if serial:
        for d in online:
            if d.serial == serial:
                return d
        return None
    physical = [d for d in online if not d.is_emulator]
    if physical:
        return physical[0]
    return online[0] if online else None


def setup_usb_reverse(
    port: int,
    serial: str | None = None,
    remove: bool = False,
    timeout_s: float = 5.0,
) -> tuple[bool, str, AdbDevice | None]:
    """Configure or remove `adb -s <serial> reverse tcp:<port> tcp:<port>`."""
    adb = find_adb_binary()
    if not adb:
        return (
            False,
            "未找到 adb 工具。请安装 Android Platform-Tools 并确保 adb 在系统 PATH 或默认 SDK 目录中。",
            None,
        )

    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        list_proc = subprocess.run(
            [adb, "devices", "-l"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            creationflags=creationflags,
        )
    except Exception as exc:
        return False, f"查询 ADB 设备失败: {exc}", None

    if list_proc.returncode != 0:
        err = list_proc.stderr.strip() or list_proc.stdout.strip()
        return False, f"执行 adb devices 失败: {err}", None

    devices = parse_adb_devices(list_proc.stdout)
    target = select_preferred_device(devices, serial=serial)
    if target is None:
        unauthorized = [d for d in devices if d.state == "unauthorized"]
        if unauthorized:
            return (
                False,
                f"检测到设备 {unauthorized[0].serial} 未授权 USB 调试，请在手机屏幕点击“允许 USB 调试”后重试。",
                None,
            )
        if serial:
            return False, f"未找到在线设备 {serial}，请检查 USB 连接。", None
        return (
            False,
            "未检测到已连接且开启“USB 调试”的安卓手机，请用数据线连接并确认手机已授权调试。",
            None,
        )

    if remove:
        cmd = [adb, "-s", target.serial, "reverse", "--remove", f"tcp:{port}"]
    else:
        cmd = [adb, "-s", target.serial, "reverse", f"tcp:{port}", f"tcp:{port}"]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            creationflags=creationflags,
        )
    except Exception as exc:
        return False, f"配置 USB 反向代理失败: {exc}", target

    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f"exit={proc.returncode}"
        return False, f"ADB reverse 执行失败 ({target.display_name}): {err}", target

    if remove:
        return True, f"已移除 {target.display_name} 的 USB 转发规则 tcp:{port}", target
    return (
        True,
        f"USB 有线通道已就绪 ({target.display_name}) -> 手机输入 127.0.0.1:{port}",
        target,
    )
