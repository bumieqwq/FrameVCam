#!/usr/bin/env python3
"""Configure USB wired tunnel via `adb reverse` (supports multi-device physical phone auto-selection).

Usage:
    python scripts/adb_usb_fallback.py --port 9000
    python scripts/adb_usb_fallback.py --port 9000 --serial DEVICE001
    python scripts/adb_usb_fallback.py --list

After running this script, enter `127.0.0.1` and `<port>` in the VCam Android app.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys


def _find_adb() -> str | None:
    found = shutil.which("adb")
    if found:
        return found
    candidates: list[Path] = []
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidates.append(Path(local_app) / "Android" / "Sdk" / "platform-tools" / "adb.exe")
    else:
        candidates.append(Path.home() / "Library" / "Android" / "sdk" / "platform-tools" / "adb")
        candidates.append(Path.home() / "Android" / "Sdk" / "platform-tools" / "adb")
    for p in candidates:
        if p.is_file():
            return str(p)
    return None


def _list_devices(adb: str) -> list[tuple[str, str, str]]:
    proc = subprocess.run([adb, "devices", "-l"], capture_output=True, text=True)
    if proc.returncode != 0:
        return []
    out: list[tuple[str, str, str]] = []
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        model = ""
        for tok in parts[2:]:
            if tok.startswith("model:"):
                model = tok.split(":", 1)[1].replace("_", " ")
        out.append((serial, state, model))
    return out


def _pick_device(
    devices: list[tuple[str, str, str]],
    serial: str | None,
) -> tuple[str, str, str] | None:
    online = [d for d in devices if d[1] == "device"]
    if serial:
        for d in online:
            if d[0] == serial:
                return d
        return None
    physical = [d for d in online if not d[0].startswith("emulator-")]
    if physical:
        return physical[0]
    return online[0] if online else None


def main() -> int:
    parser = argparse.ArgumentParser(description="Set up USB ADB reverse tunnel for VCam TCP streaming.")
    parser.add_argument("--port", type=int, default=9000, help="VCam TCP port (default: 9000)")
    parser.add_argument("--serial", type=str, default=None, help="Target ADB device serial (auto-prefers physical phone)")
    parser.add_argument("--list", action="store_true", help="List detected ADB devices and exit")
    parser.add_argument("--remove", action="store_true", help="Remove existing adb reverse rule")
    args = parser.parse_args()

    adb = _find_adb()
    if not adb:
        print("[ERROR] 未找到 adb，请确认已安装 Android Platform-Tools。", file=sys.stderr)
        return 1

    devices = _list_devices(adb)
    if args.list:
        if not devices:
            print("未检测到 ADB 设备。")
            return 0
        for serial, state, model in devices:
            label = f" ({model})" if model else ""
            print(f"  {serial}{label}  [{state}]")
        return 0

    target = _pick_device(devices, args.serial)
    if target is None:
        print("[ERROR] 未找到可用的在线安卓设备，请确认已连接 USB 并允许“USB 调试”。", file=sys.stderr)
        if devices:
            print("当前设备状态:", devices, file=sys.stderr)
        return 1

    t_serial, _, t_model = target
    t_label = f"{t_model} ({t_serial})" if t_model else t_serial
    if args.remove:
        cmd = [adb, "-s", t_serial, "reverse", "--remove", f"tcp:{args.port}"]
    else:
        cmd = [adb, "-s", t_serial, "reverse", f"tcp:{args.port}", f"tcp:{args.port}"]

    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"[ERROR] 执行失败: {' '.join(cmd)}", file=sys.stderr)
        if proc.stderr.strip():
            print(proc.stderr.strip(), file=sys.stderr)
        return proc.returncode

    if args.remove:
        print(f"[OK] 已移除 {t_label} 的 USB 反向代理规则 tcp:{args.port}")
    else:
        print(f"[OK] USB 有线通道已建立 [{t_label}]: 手机 127.0.0.1:{args.port} -> 电脑 127.0.0.1:{args.port}")
        print(f"请在 VCam 安卓端输入 IP: 127.0.0.1，端口: {args.port} 进行连接。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
