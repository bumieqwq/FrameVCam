#!/usr/bin/env python3
"""Verify macOS .app bundle metadata and Mach-O minimum macOS version (minos) compatibility.

Scans every Mach-O binary inside a macOS .app bundle and fails if:
1. Info.plist is missing required bundle metadata or LSMinimumSystemVersion > max-macos.
2. Any Mach-O binary lacks an x86_64 slice or declares minos > max-macos (e.g. macOS 14.0+).
"""

from __future__ import annotations

import argparse
from pathlib import Path
import plistlib
import re
import struct
import subprocess
import sys

THIN_MAGICS = {
    b"\xcf\xfa\xed\xfe",  # MH_MAGIC_64 (little-endian)
    b"\xfe\xed\xfa\xcf",  # MH_CIGAM_64
    b"\xce\xfa\xed\xfe",  # MH_MAGIC (32-bit)
    b"\xfe\xed\xfa\xce",  # MH_CIGAM
}
FAT_MAGICS = {
    b"\xca\xfe\xba\xbe",  # FAT_MAGIC
    b"\xbe\xba\xfe\xca",  # FAT_CIGAM
    b"\xca\xfe\xba\xbf",  # FAT_MAGIC_64
    b"\xbf\xba\xfe\xca",  # FAT_CIGAM_64
}

_VERSION_RE = re.compile(r"^\s*(?:minos|version)\s+(\d+)\.(\d+)(?:\.(\d+))?\s*$")


def parse_version(raw: str) -> tuple[int, int]:
    parts = [int(p) for p in raw.strip().split(".")[:2]]
    if len(parts) == 1:
        return (parts[0], 0)
    return (parts[0], parts[1])


def detect_macho_kind(path: Path) -> str | None:
    """Return 'thin', 'fat', or None if the file is not a Mach-O binary."""
    try:
        with path.open("rb") as fh:
            header = fh.read(8)
    except OSError:
        return None
    if len(header) < 8:
        return None
    magic = header[:4]
    if magic in THIN_MAGICS:
        return "thin"
    if magic in FAT_MAGICS:
        # Distinguish Mach-O universal fat binary from Java .class files (0xCAFEBABE + major >= 45)
        nfat_arch = struct.unpack(">I", header[4:8])[0]
        if 1 <= nfat_arch <= 16:
            return "fat"
    return None


def parse_otool_min_macos(otool_output: str) -> tuple[int, int] | None:
    """Extract the highest macOS minos/version declared in `otool -l` output."""
    highest: tuple[int, int] | None = None
    active_cmd: str | None = None
    is_macos_platform = True

    for line in otool_output.splitlines():
        stripped = line.strip()
        if stripped.startswith("cmd "):
            active_cmd = stripped.split(None, 1)[1].strip()
            is_macos_platform = active_cmd == "LC_VERSION_MIN_MACOSX"
            continue

        if active_cmd == "LC_BUILD_VERSION":
            if stripped.startswith("platform "):
                plat = stripped.split(None, 1)[1].strip().lower()
                is_macos_platform = plat in {"1", "macos", "platform_macos"}
                continue
            if is_macos_platform and stripped.startswith("minos "):
                m = _VERSION_RE.match(stripped)
                if m:
                    ver = (int(m.group(1)), int(m.group(2)))
                    if highest is None or ver > highest:
                        highest = ver
        elif active_cmd == "LC_VERSION_MIN_MACOSX":
            if stripped.startswith("version "):
                m = _VERSION_RE.match(stripped)
                if m:
                    ver = (int(m.group(1)), int(m.group(2)))
                    if highest is None or ver > highest:
                        highest = ver

    return highest


def inspect_macho(path: Path, kind: str) -> tuple[tuple[int, int] | None, str | None]:
    cmd = ["otool", "-arch", "x86_64", "-l", str(path)] if kind == "fat" else ["otool", "-l", str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0 or "does not contain architecture: x86_64" in combined:
        return None, f"missing x86_64 slice or otool error: {combined.strip()[:200]}"
    return parse_otool_min_macos(proc.stdout), None


def verify_bundle(app_path: Path, max_macos: tuple[int, int]) -> int:
    if not app_path.is_dir():
        print(f"ERROR: Bundle directory not found: {app_path}", file=sys.stderr)
        return 1

    plist_path = app_path / "Contents" / "Info.plist"
    if not plist_path.is_file():
        print(f"ERROR: Info.plist missing at {plist_path}", file=sys.stderr)
        return 1

    with plist_path.open("rb") as fh:
        plist = plistlib.load(fh)

    bundle_id = plist.get("CFBundleIdentifier")
    ls_min = plist.get("LSMinimumSystemVersion")
    print(f"Info.plist: CFBundleIdentifier={bundle_id}, LSMinimumSystemVersion={ls_min}")
    if not bundle_id:
        print("ERROR: CFBundleIdentifier missing from Info.plist", file=sys.stderr)
        return 1
    if not ls_min or parse_version(str(ls_min)) > max_macos:
        print(
            f"ERROR: LSMinimumSystemVersion={ls_min!r} exceeds max macOS {max_macos[0]}.{max_macos[1]}",
            file=sys.stderr,
        )
        return 1

    scanned = 0
    highest_ver: tuple[int, int] = (0, 0)
    highest_rel = ""
    failures: list[str] = []

    for path in sorted(app_path.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        kind = detect_macho_kind(path)
        if kind is None:
            continue
        scanned += 1
        rel = path.relative_to(app_path).as_posix()
        ver, err = inspect_macho(path, kind)
        if err:
            failures.append(f"{rel}: {err}")
            continue
        if ver is not None:
            if ver > highest_ver:
                highest_ver = ver
                highest_rel = rel
            if ver > max_macos:
                failures.append(
                    f"{rel}: minos {ver[0]}.{ver[1]} > allowed {max_macos[0]}.{max_macos[1]}"
                )

    print(
        f"Scanned {scanned} Mach-O binaries in {app_path.name}; "
        f"highest x86_64 minos = {highest_ver[0]}.{highest_ver[1]} ({highest_rel or 'n/a'})"
    )

    if scanned == 0:
        print("ERROR: No Mach-O binaries found inside bundle!", file=sys.stderr)
        return 1

    if failures:
        print(f"ERROR: Found {len(failures)} macOS compatibility violation(s):", file=sys.stderr)
        for item in failures[:40]:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print(f"PASS: All {scanned} Mach-O binaries are compatible with macOS <= {max_macos[0]}.{max_macos[1]}.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify macOS .app bundle compatibility.")
    parser.add_argument("app_bundle", type=Path, help="Path to VCamDesktop.app")
    parser.add_argument(
        "--max-macos",
        default="12.7",
        help="Maximum allowed macOS deployment version (default: 12.7)",
    )
    args = parser.parse_args()
    return verify_bundle(args.app_bundle, parse_version(args.max_macos))


if __name__ == "__main__":
    raise SystemExit(main())
