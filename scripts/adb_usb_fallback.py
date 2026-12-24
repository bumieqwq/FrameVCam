#!/usr/bin/env python3
"""Configure USB wired tunnel via VCam ADB 5037 socket client (multi-device USB auto-selection).

Usage:
    python scripts/adb_usb_fallback.py --port 9000
    python scripts/adb_usb_fallback.py --port 9000 --serial DEVICE001
    python scripts/adb_usb_fallback.py --list

After running this script, enter `127.0.0.1` and `<port>` in the VCam Android app.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

# Ensure desktop/src is importable when running standalone from repository root
_DESKTOP_SRC = Path(__file__).resolve().parents[1] / "desktop" / "src"
if _DESKTOP_SRC.is_dir() and str(_DESKTOP_SRC) not in sys.path:
    sys.path.insert(0, str(_DESKTOP_SRC))

from vcam_desktop.net.usb_adb import list_adb_devices, setup_usb_reverse  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Set up USB ADB reverse tunnel for VCam TCP streaming.")
    parser.add_argument("--port", type=int, default=9000, help="VCam TCP port (default: 9000)")
    parser.add_argument("--serial", type=str, default=None, help="Target ADB device serial (auto-prefers USB phone)")
    parser.add_argument("--list", action="store_true", help="List detected ADB devices and exit")
    parser.add_argument("--remove", action="store_true", help="Remove existing adb reverse rule")
    args = parser.parse_args()

    if args.list:
        ok, devices, err = list_adb_devices(enrich_names=True)
        if not ok:
            print(f"[ERROR] {err}", file=sys.stderr)
            return 1
        if not devices:
            print("未检测到 ADB 设备。")
            return 0
        for d in devices:
            print(f"  {d.display_name}  [{d.state}]  <{d.transport_kind}>")
        return 0

    ok, msg, _ = setup_usb_reverse(port=args.port, serial=args.serial, remove=args.remove)
    if not ok:
        print(f"[ERROR] {msg}", file=sys.stderr)
        return 1
    print(f"[OK] {msg}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
