#!/usr/bin/env python3
"""Configure USB fallback tunnel via `adb reverse` when Wi-Fi has AP isolation.

Usage:
    python scripts/adb_usb_fallback.py --port 9000

After running this script, enter `127.0.0.1` and `<port>` in the VCam Android app.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description="Set up USB ADB reverse tunnel for VCam TCP streaming.")
    parser.add_argument("--port", type=int, default=9000, help="VCam TCP port (default: 9000)")
    parser.add_argument("--remove", action="store_true", help="Remove existing adb reverse rule")
    args = parser.parse_args()

    adb = shutil.which("adb")
    if not adb:
        print("[ERROR] 未在 PATH 中找到 adb，请确认已安装 Android Platform-Tools。", file=sys.stderr)
        return 1

    if args.remove:
        cmd = [adb, "reverse", "--remove", f"tcp:{args.port}"]
    else:
        cmd = [adb, "reverse", f"tcp:{args.port}", f"tcp:{args.port}"]

    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"[ERROR] 执行失败: {' '.join(cmd)}", file=sys.stderr)
        if proc.stderr.strip():
            print(proc.stderr.strip(), file=sys.stderr)
        print("请确认手机已通过 USB 连接并开启“USB 调试”。", file=sys.stderr)
        return proc.returncode

    if args.remove:
        print(f"[OK] 已移除 USB 反向代理规则 tcp:{args.port}")
    else:
        print(f"[OK] USB 有线备用通道已建立: 手机 127.0.0.1:{args.port} -> 电脑 127.0.0.1:{args.port}")
        print(f"请在 VCam 安卓端输入 IP: 127.0.0.1，端口: {args.port} 进行连接。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
