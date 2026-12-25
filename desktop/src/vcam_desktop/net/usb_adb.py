"""ADB USB wired reverse-tunnel manager with 5037 socket protocol, bundled ADB, and hotplug tracking."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Literal

from vcam_desktop.net.adb_protocol import (
    DEFAULT_ADB_HOST,
    DEFAULT_ADB_PORT,
    AdbProtocolError,
    AdbSocketClient,
)

logger = logging.getLogger(__name__)

_IPV4_PORT_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}:\d+$")
_LOCAL_EMULATOR_PREFIXES = (
    "emulator-",
    "127.0.0.1:",
    "localhost:",
    "[::1]:",
)
_EMULATOR_MODEL_MARKERS = (
    "sdk_gphone",
    "android_sdk",
    "emulator",
    "bluestacks",
    "mumu",
    "nox",
    "genymotion",
    "wsa",
    "subsystem_for_android",
)

# In-memory cache of queried friendly marketing names keyed by serial
_FRIENDLY_NAME_CACHE: dict[str, str] = {}
_FRIENDLY_NAME_LOCK = threading.Lock()


@dataclass(frozen=True)
class AdbDevice:
    """Single entry parsed from `adb devices -l` / `host:devices-l`."""

    serial: str
    state: str
    model: str = ""
    device: str = ""
    product: str = ""
    usb_port: str = ""
    transport_id: str = ""
    friendly_name: str = ""

    @property
    def transport_kind(self) -> Literal["usb", "wifi_adb", "emulator"]:
        ser_low = self.serial.lower()
        mod_low = self.model.lower()
        prod_low = self.product.lower()
        if any(ser_low.startswith(p) for p in _LOCAL_EMULATOR_PREFIXES) or any(
            m in mod_low or m in prod_low for m in _EMULATOR_MODEL_MARKERS
        ):
            return "emulator"
        if "_adb-tls-connect" in ser_low or "_adb-tls-pairing" in ser_low:
            return "wifi_adb"
        if _IPV4_PORT_RE.match(self.serial):
            return "wifi_adb"
        return "usb"

    @property
    def is_emulator(self) -> bool:
        return self.transport_kind == "emulator"

    @property
    def is_wifi_adb(self) -> bool:
        return self.transport_kind == "wifi_adb"

    @property
    def is_usb_physical(self) -> bool:
        return self.transport_kind == "usb"

    @property
    def display_name(self) -> str:
        label = self.friendly_name or self.model
        if label:
            return f"{label} ({self.serial})"
        return self.serial


def get_bundled_adb_candidates() -> list[Path]:
    """Return candidate paths for VCam-bundled minimal Platform-Tools `adb`."""
    exe = "adb.exe" if sys.platform == "win32" else "adb"
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "vcam_desktop" / "vendor" / "adb" / exe)
        candidates.append(Path(meipass) / "vendor" / "adb" / exe)
        candidates.append(Path(meipass) / exe)
    pkg_root = Path(__file__).resolve().parent.parent
    candidates.append(pkg_root / "vendor" / "adb" / exe)
    return candidates


def find_adb_binary() -> str | None:
    """Locate `adb`: bundled VCam binary first, then PATH, then standard Android SDK folders."""
    override = os.environ.get("VCAM_ADB_PATH", "").strip()
    if override and Path(override).is_file():
        return override

    for bundled in get_bundled_adb_candidates():
        if bundled.is_file():
            return str(bundled)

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
    """Parse `adb devices -l` or `host:devices-l` output into structured AdbDevice entries."""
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
        with _FRIENDLY_NAME_LOCK:
            cached_name = _FRIENDLY_NAME_CACHE.get(serial, "")
        devices.append(
            AdbDevice(
                serial=serial,
                state=state,
                model=meta.get("model", "").replace("_", " "),
                device=meta.get("device", ""),
                product=meta.get("product", ""),
                usb_port=meta.get("usb", ""),
                transport_id=meta.get("transport_id", ""),
                friendly_name=cached_name,
            )
        )
    return devices


def select_preferred_device(
    devices: list[AdbDevice],
    serial: str | None = None,
    *,
    prefer_usb_only: bool = False,
) -> AdbDevice | None:
    """Pick explicit serial if given, else prefer online physical USB > Wi-Fi ADB > emulator."""
    online = [d for d in devices if d.state == "device"]
    if serial:
        for d in online:
            if d.serial == serial:
                return d
        return None
    usb_physical = [d for d in online if d.is_usb_physical]
    if usb_physical:
        return usb_physical[0]
    if prefer_usb_only:
        return None
    wifi_devices = [d for d in online if d.is_wifi_adb]
    if wifi_devices:
        return wifi_devices[0]
    return online[0] if online else None


def format_no_device_diagnostic(devices: list[AdbDevice], serial: str | None = None) -> str:
    """Return actionable Chinese diagnostics covering unauthorized/offline/no-permissions states."""
    if serial:
        matching = [d for d in devices if d.serial == serial]
        if matching:
            st = matching[0].state
            if st == "unauthorized":
                return f"设备 {serial} 未授权 USB 调试，请在手机屏幕点击“允许 USB 调试”后重试。"
            if st == "offline":
                return f"设备 {serial} 当前处于 offline 状态，请重新插拔数据线或将 USB 模式切换为“传输文件(MTP)”后重试。"
            return f"设备 {serial} 当前状态为 {st}，请检查 USB 连接后重试。"
        return f"未找到在线设备 {serial}，请检查 USB 数据线连接。"

    unauthorized = [d for d in devices if d.state in ("unauthorized", "authorizing")]
    if unauthorized:
        return (
            f"检测到设备 {unauthorized[0].serial} 尚未授权 USB 调试，"
            "请在手机屏幕勾选“始终允许”并点击“允许 USB 调试”后重试。"
        )
    offline = [d for d in devices if d.state == "offline"]
    if offline:
        return (
            f"检测到设备 {offline[0].serial} 处于离线 (offline) 状态，"
            "请重新插拔数据线、解锁手机屏幕，或将 USB 用途切换为“文件传输”后重试。"
        )
    no_perm = [d for d in devices if d.state == "no permissions" or "permission" in d.state]
    if no_perm:
        if sys.platform.startswith("linux"):
            return (
                f"检测到设备 {no_perm[0].serial} 但缺少 USB 权限（udev 规则未配置）。"
                "请安装 android-udev-rules（Ubuntu: android-sdk-platform-tools-common / Fedora: android-udev-rules / Arch: android-udev）"
                "并执行 sudo udevadm control --reload-rules && sudo udevadm trigger 后重插数据线。"
            )
        return f"检测到设备 {no_perm[0].serial} 但缺少 USB 权限，请检查系统 USB 驱动或 udev/安全权限设置。"
    return "未检测到已连接且开启“USB 调试”的安卓手机，请使用支持数据传输的 USB 线连接手机并授权调试。"


def _parse_friendly_props(raw_props: str) -> str:
    """Extract human-friendly phone name from `getprop` lines (marketname > manufacturer+model)."""
    lines = [ln.strip() for ln in raw_props.splitlines()]
    while len(lines) < 4:
        lines.append("")
    market1, market2, manuf, model = lines[0], lines[1], lines[2], lines[3]
    for candidate in (market1, market2):
        if candidate and candidate.lower() not in ("unknown", "none"):
            return candidate
    if manuf and model:
        if model.lower().startswith(manuf.lower()):
            return model
        return f"{manuf} {model}"
    return model or manuf


def resolve_device_friendly_name(
    device: AdbDevice,
    client: AdbSocketClient | None = None,
) -> AdbDevice:
    """Query and cache human-readable marketing name via 5037 socket without spawning subprocesses."""
    if device.state != "device":
        return device
    with _FRIENDLY_NAME_LOCK:
        cached = _FRIENDLY_NAME_CACHE.get(device.serial)
    if cached:
        return AdbDevice(
            serial=device.serial,
            state=device.state,
            model=device.model,
            device=device.device,
            product=device.product,
            usb_port=device.usb_port,
            transport_id=device.transport_id,
            friendly_name=cached,
        )

    sock_client = client or AdbSocketClient()
    cmd = (
        "getprop ro.product.marketname; "
        "getprop ro.config.marketing_name; "
        "getprop ro.product.manufacturer; "
        "getprop ro.product.model"
    )
    try:
        raw = sock_client.shell(device.serial, cmd, timeout=1.8)
        name = _parse_friendly_props(raw)
        if name:
            with _FRIENDLY_NAME_LOCK:
                _FRIENDLY_NAME_CACHE[device.serial] = name
            return AdbDevice(
                serial=device.serial,
                state=device.state,
                model=device.model,
                device=device.device,
                product=device.product,
                usb_port=device.usb_port,
                transport_id=device.transport_id,
                friendly_name=name,
            )
    except Exception:
        pass
    return device


def ensure_adb_server_running(
    host: str = DEFAULT_ADB_HOST,
    port: int = DEFAULT_ADB_PORT,
    startup_timeout_s: float = 10.0,
) -> tuple[bool, str]:
    """Reuse an already-running ADB daemon on port 5037; only start bundled/system ADB if absent."""
    client = AdbSocketClient(host=host, port=port, timeout=3.0)
    if client.is_server_running(timeout=0.5):
        return True, ""

    adb = find_adb_binary()
    if not adb:
        return (
            False,
            "未找到可用的 adb 工具（未检测到运行中的 ADB 服务，且系统或安装包内未包含 adb）。"
            "请下载官方完整发行包或安装 Android Platform-Tools。",
        )

    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    env = os.environ.copy()
    if port != DEFAULT_ADB_PORT:
        env["ANDROID_ADB_SERVER_PORT"] = str(port)
    try:
        proc = subprocess.run(
            [adb, "start-server"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=startup_timeout_s,
            creationflags=creationflags,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return False, "ADB 守护进程冷启动超时，请检查杀毒软件拦截或重新插拔数据线后重试。"
    except Exception as exc:
        return False, f"启动 ADB 守护进程失败: {exc}"

    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f"exit={proc.returncode}"
        return False, f"启动 ADB 服务失败: {err}"

    # Wait briefly for port 5037 readiness & initial USB enumeration
    deadline = time.monotonic() + min(3.0, startup_timeout_s)
    while time.monotonic() < deadline:
        if client.is_server_running(timeout=0.4):
            return True, ""
        time.sleep(0.15)
    return False, "ADB 服务启动后 5037 端口未就绪，请重试。"


def list_adb_devices(
    *,
    host: str = DEFAULT_ADB_HOST,
    port: int = DEFAULT_ADB_PORT,
    enrich_names: bool = False,
    retry_on_empty_cold_start: bool = True,
) -> tuple[bool, list[AdbDevice], str]:
    """List ADB devices via 5037 socket protocol (cold-starting bundled ADB only when needed)."""
    client = AdbSocketClient(host=host, port=port, timeout=4.0)
    was_running = client.is_server_running(timeout=0.4)
    if not was_running:
        ok, err = ensure_adb_server_running(host=host, port=port)
        if not ok:
            return False, [], err

    try:
        raw = client.list_devices_raw()
        devices = parse_adb_devices(raw)
        # Immediately after cold-starting adb daemon, Windows USB enumeration may take ~400-800ms
        if not devices and not was_running and retry_on_empty_cold_start:
            time.sleep(0.6)
            raw = client.list_devices_raw()
            devices = parse_adb_devices(raw)
    except (OSError, AdbProtocolError) as exc:
        return False, [], f"查询 ADB 设备列表失败: {exc}"

    if enrich_names and devices:
        devices = [resolve_device_friendly_name(d, client=client) for d in devices]
    return True, devices, ""


def setup_usb_reverse(
    port: int,
    serial: str | None = None,
    remove: bool = False,
    timeout_s: float = 10.0,
    adb_host: str = DEFAULT_ADB_HOST,
    adb_port: int = DEFAULT_ADB_PORT,
) -> tuple[bool, str, AdbDevice | None]:
    """Configure or remove `reverse tcp:<port> tcp:<port>` directly via 5037 socket protocol."""
    ok, devices, err = list_adb_devices(
        host=adb_host,
        port=adb_port,
        enrich_names=False,
        retry_on_empty_cold_start=True,
    )
    if not ok:
        return False, err, None

    target = select_preferred_device(devices, serial=serial)
    if target is None:
        return False, format_no_device_diagnostic(devices, serial=serial), None

    client = AdbSocketClient(host=adb_host, port=adb_port, timeout=min(timeout_s, 6.0))
    target = resolve_device_friendly_name(target, client=client)

    spec = f"tcp:{int(port)}"
    try:
        if remove:
            client.reverse_remove(target.serial, spec)
        else:
            client.reverse_forward(target.serial, spec, spec)
    except (OSError, AdbProtocolError) as exc:
        return False, f"ADB reverse 执行失败 ({target.display_name}): {exc}", target

    if remove:
        return True, f"已移除 {target.display_name} 的 USB 转发规则 {spec}", target

    note = "（检测到无线 ADB，建议插上 USB 数据线获得更低延迟）" if target.is_wifi_adb else ""
    return (
        True,
        f"USB 有线通道已就绪 ({target.display_name}) -> 手机输入 127.0.0.1:{port}{note}",
        target,
    )


class AdbDeviceMonitor:
    """Background USB hotplug monitor using `host:track-devices-l` with auto reverse-tunnel restore."""

    def __init__(
        self,
        on_devices_changed: Callable[[list[AdbDevice]], None] | None = None,
        on_reverse_restored: Callable[[AdbDevice, int], None] | None = None,
        adb_host: str = DEFAULT_ADB_HOST,
        adb_port: int = DEFAULT_ADB_PORT,
    ) -> None:
        self._on_devices_changed = on_devices_changed
        self._on_reverse_restored = on_reverse_restored
        self._adb_host = adb_host
        self._adb_port = adb_port

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._devices: list[AdbDevice] = []
        self._auto_reverse_serial: str | None = None
        self._auto_reverse_port: int = 0
        self._last_online_serials: set[str] = set()

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def devices(self) -> list[AdbDevice]:
        with self._lock:
            return list(self._devices)

    def set_auto_reverse(self, serial: str | None, port: int) -> None:
        with self._lock:
            self._auto_reverse_serial = serial
            self._auto_reverse_port = int(port) if serial else 0

    def start(self) -> None:
        if self.is_running:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="vcam-adb-monitor",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _loop(self) -> None:
        client = AdbSocketClient(host=self._adb_host, port=self._adb_port, timeout=3.0)
        while not self._stop.is_set():
            if not client.is_server_running(timeout=0.5):
                self._stop.wait(2.5)
                continue
            try:
                for raw in client.track_devices_raw(self._stop, poll_timeout=1.0):
                    if self._stop.is_set():
                        break
                    devs = [
                        resolve_device_friendly_name(d, client=client) if d.state == "device" else d
                        for d in parse_adb_devices(raw)
                    ]
                    self._handle_snapshot(devs, client)
            except (OSError, AdbProtocolError) as exc:
                logger.debug("ADB track-devices stream interrupted (%s); retrying", exc)
                self._stop.wait(1.5)

    def _handle_snapshot(self, devs: list[AdbDevice], client: AdbSocketClient) -> None:
        online_now = {d.serial for d in devs if d.state == "device"}
        with self._lock:
            prev_online = self._last_online_serials
            self._devices = devs
            self._last_online_serials = online_now
            auto_serial = self._auto_reverse_serial
            auto_port = self._auto_reverse_port

        if self._on_devices_changed is not None:
            try:
                self._on_devices_changed(list(devs))
            except Exception:
                pass

        # Auto-reapply `adb reverse` when a previously bound phone re-attaches after USB blip
        if auto_serial and auto_port > 0 and auto_serial in online_now and auto_serial not in prev_online:
            spec = f"tcp:{auto_port}"
            try:
                client.reverse_forward(auto_serial, spec, spec)
                matched = next((d for d in devs if d.serial == auto_serial), None)
                if matched and self._on_reverse_restored is not None:
                    self._on_reverse_restored(matched, auto_port)
            except (OSError, AdbProtocolError) as exc:
                logger.warning("Auto-restore ADB reverse failed for %s: %s", auto_serial, exc)
