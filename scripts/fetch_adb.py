#!/usr/bin/env python3
"""Download, SHA256-verify, and extract minimal official Android Platform-Tools ADB binaries.

Used by GitHub Actions CI (`release.yml`) and local developers to bundle minimal Apache-2.0 ADB
without committing binary executables into the Git repository.

Extracted files:
  - Windows: adb.exe, AdbWinApi.dll, AdbWinUsbApi.dll, NOTICE.txt
  - macOS:   adb (universal x86_64/arm64, minos 11.0 <= 12.7), NOTICE.txt
  - Linux:   adb, NOTICE.txt
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import io
import os
from pathlib import Path
import stat
import sys
import urllib.request
import zipfile

PLATFORM_TOOLS_VERSION = "37.0.4"


@dataclass(frozen=True)
class PlatformToolsSpec:
    url: str
    sha256: str
    extract_files: tuple[str, ...]
    executable: str


SPECS: dict[str, PlatformToolsSpec] = {
    "windows": PlatformToolsSpec(
        url=f"https://dl.google.com/android/repository/platform-tools_r{PLATFORM_TOOLS_VERSION}-win.zip",
        sha256="03970b47fa3fa4115287c1ed1a47226bbee4d7af467abf42b31ddcdbac02722a",
        extract_files=(
            "platform-tools/adb.exe",
            "platform-tools/AdbWinApi.dll",
            "platform-tools/AdbWinUsbApi.dll",
            "platform-tools/NOTICE.txt",
        ),
        executable="adb.exe",
    ),
    "macos": PlatformToolsSpec(
        url=f"https://dl.google.com/android/repository/platform-tools_r{PLATFORM_TOOLS_VERSION}-darwin.zip",
        sha256="afc79bd65189cd57bbd55ee86cecbf5ceac7df986eb44c089fe20b2797112045",
        extract_files=(
            "platform-tools/adb",
            "platform-tools/NOTICE.txt",
        ),
        executable="adb",
    ),
    "linux": PlatformToolsSpec(
        url=f"https://dl.google.com/android/repository/platform-tools_r{PLATFORM_TOOLS_VERSION}-linux.zip",
        sha256="dc3b78d8707b2163a510bc6a4715315e7735df71282d5112544fceeb96ad9ec8",
        extract_files=(
            "platform-tools/adb",
            "platform-tools/NOTICE.txt",
        ),
        executable="adb",
    ),
}


def detect_target_platform() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    raise RuntimeError(f"Unsupported platform for bundled ADB fetch: {sys.platform}")


def verify_sha256(data: bytes, expected_hex: str) -> None:
    actual = hashlib.sha256(data).hexdigest().lower()
    if actual != expected_hex.lower():
        raise ValueError(
            f"Platform-Tools SHA256 mismatch!\n"
            f"  expected: {expected_hex.lower()}\n"
            f"  actual:   {actual}"
        )


def extract_minimal_adb(zip_bytes: bytes, spec: PlatformToolsSpec, dest_dir: Path) -> list[Path]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = set(zf.namelist())
        for member in spec.extract_files:
            if member not in names:
                raise FileNotFoundError(f"Archive missing expected file: {member}")
            out_path = dest_dir / Path(member).name
            out_path.write_bytes(zf.read(member))
            if out_path.name == spec.executable and os.name != "nt":
                mode = out_path.stat().st_mode
                out_path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            written.append(out_path)
    return written


def fetch_and_install(target: str, dest_dir: Path, *, local_zip: Path | None = None) -> list[Path]:
    if target not in SPECS:
        raise ValueError(f"Unknown target platform: {target!r} (expected one of {sorted(SPECS)})")
    spec = SPECS[target]
    if local_zip is not None:
        print(f"[fetch_adb] Reading local Platform-Tools r{PLATFORM_TOOLS_VERSION} ({target}) from {local_zip}...")
        archive_bytes = local_zip.read_bytes()
    else:
        print(f"[fetch_adb] Downloading Android Platform-Tools r{PLATFORM_TOOLS_VERSION} ({target})...")
        req = urllib.request.Request(spec.url, headers={"User-Agent": "vcam-fetch-adb/1.0"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status} downloading {spec.url}")
            archive_bytes = resp.read()

    verify_sha256(archive_bytes, spec.sha256)
    print(f"[fetch_adb] SHA256 verified OK ({spec.sha256[:16]}...)")

    written = extract_minimal_adb(archive_bytes, spec, dest_dir)
    for p in written:
        print(f"[fetch_adb] Extracted {p} ({p.stat().st_size:,} bytes)")
    return written


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    default_dest = repo_root / "desktop" / "src" / "vcam_desktop" / "vendor" / "adb"

    parser = argparse.ArgumentParser(description="Fetch & SHA256-verify minimal ADB binary for VCam.")
    parser.add_argument(
        "--platform",
        choices=sorted(SPECS),
        default=None,
        help="Target OS (defaults to current host OS)",
    )
    parser.add_argument(
        "--dest",
        type=Path,
        default=default_dest,
        help="Destination directory (default: desktop/src/vcam_desktop/vendor/adb)",
    )
    parser.add_argument(
        "--local-zip",
        type=Path,
        default=None,
        help="Optional pre-downloaded Platform-Tools zip (still SHA256-verified)",
    )
    args = parser.parse_args()

    target = args.platform or detect_target_platform()
    fetch_and_install(target, args.dest, local_zip=args.local_zip)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
