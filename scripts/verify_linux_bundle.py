#!/usr/bin/env python3
"""Gate L3 verifier for FrameVCam Linux self-contained bundles.

Scans a frozen Linux bundle directory (e.g. `desktop/dist/VCamDesktop`) and fails if:
1. Required runtime, plugin, ADB, Qt6 platform (xcb + wayland), or GPL-3.0 license files are missing.
2. Any ELF binary or shared library requires a `GLIBC_*` symbol newer than `--max-glibc`
   (default: 2.35, matching Ubuntu 22.04 LTS / Debian 12+ / Fedora / Arch compatibility).
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import shutil
import subprocess
import sys

ELF_MAGIC = b"\x7fELF"
_GLIBC_VER_RE = re.compile(r"\bGLIBC_(\d+)\.(\d+)(?:\.(\d+))?\b")


def parse_version(raw: str) -> tuple[int, int, int]:
    parts = [int(p) for p in raw.strip().split(".")[:3]]
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


def format_version(ver: tuple[int, int, int]) -> str:
    return f"{ver[0]}.{ver[1]}" if ver[2] == 0 else f"{ver[0]}.{ver[1]}.{ver[2]}"


def is_elf_file(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(4) == ELF_MAGIC
    except OSError:
        return False


def parse_readelf_max_glibc(output: str) -> tuple[int, int, int] | None:
    """Extract the highest GLIBC version referenced in `readelf -V -W` or `objdump -T` output."""
    highest: tuple[int, int, int] | None = None
    for m in _GLIBC_VER_RE.finditer(output):
        ver = (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
        if highest is None or ver > highest:
            highest = ver
    return highest


def inspect_elf_glibc(path: Path) -> tuple[tuple[int, int, int] | None, str | None]:
    tool = shutil.which("readelf")
    if tool:
        cmd = [tool, "-V", "-W", str(path)]
    else:
        objdump = shutil.which("objdump")
        if not objdump:
            return None, "neither readelf nor objdump is available in PATH"
        cmd = [objdump, "-p", str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()[:200]
        return None, f"{cmd[0]} failed (exit={proc.returncode}): {err}"
    return parse_readelf_max_glibc(proc.stdout), None


def check_required_bundle_assets(bundle_dir: Path, *, require_adb: bool = True) -> list[str]:
    """Verify mandatory executable, Rust core, OBS plugin, Qt6 plugins, ADB, and GPL notices."""
    missing: list[str] = []

    def _has_glob(pattern: str) -> bool:
        return any(bundle_dir.rglob(pattern))

    if not (bundle_dir / "VCamDesktop").is_file():
        missing.append("VCamDesktop main executable")
    if not (bundle_dir / "LICENSE").is_file():
        missing.append("LICENSE (GPL-3.0)")
    if not (bundle_dir / "THIRD_PARTY_NOTICES.md").is_file():
        missing.append("THIRD_PARTY_NOTICES.md")
    if not _has_glob("vcam_core*.so"):
        missing.append("vcam_core*.so (Rust PyO3 extension)")
    if not (_has_glob("libvcam_obs.so") or _has_glob("vcam_obs.so")):
        missing.append("libvcam_obs.so (OBS native SHM plugin)")
    if require_adb and not _has_glob("adb"):
        missing.append("vendor/adb/adb (minimal Platform-Tools)")
    if not _has_glob("libqxcb.so"):
        missing.append("PySide6 Qt platform plugin: libqxcb.so (X11)")
    if not (_has_glob("libqwayland*.so")):
        missing.append("PySide6 Qt platform plugin: libqwayland*.so (Wayland)")
    if not _has_glob("libxcb-cursor.so*"):
        missing.append("libxcb-cursor.so.0 (Qt 6.5+ XCB runtime dependency)")
    return missing


def verify_bundle(
    bundle_dir: Path,
    max_glibc: tuple[int, int, int],
    *,
    require_adb: bool = True,
    check_glibc: bool = True,
) -> int:
    if not bundle_dir.is_dir():
        print(f"ERROR: Bundle directory not found: {bundle_dir}", file=sys.stderr)
        return 1

    missing = check_required_bundle_assets(bundle_dir, require_adb=require_adb)
    if missing:
        print("ERROR: Missing required Linux bundle asset(s):", file=sys.stderr)
        for item in missing:
            print(f"  - {item}", file=sys.stderr)
        return 1

    if not check_glibc:
        print(f"PASS: Required bundle assets present in {bundle_dir} (GLIBC scan skipped).")
        return 0

    scanned = 0
    highest_ver: tuple[int, int, int] = (0, 0, 0)
    highest_rel = ""
    failures: list[str] = []

    for path in sorted(bundle_dir.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        if not is_elf_file(path):
            continue
        scanned += 1
        rel = path.relative_to(bundle_dir).as_posix()
        ver, err = inspect_elf_glibc(path)
        if err:
            failures.append(f"{rel}: {err}")
            continue
        if ver is not None:
            if ver > highest_ver:
                highest_ver = ver
                highest_rel = rel
            if ver > max_glibc:
                failures.append(
                    f"{rel}: requires GLIBC_{format_version(ver)} > allowed GLIBC_{format_version(max_glibc)}"
                )

    print(
        f"Scanned {scanned} ELF binaries in {bundle_dir.name}; "
        f"highest GLIBC = {format_version(highest_ver)} ({highest_rel or 'n/a'})"
    )

    if scanned == 0:
        print("ERROR: No ELF binaries found inside Linux bundle!", file=sys.stderr)
        return 1

    if failures:
        print(f"ERROR: Found {len(failures)} Linux compatibility violation(s):", file=sys.stderr)
        for item in failures[:40]:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print(
        f"PASS: All {scanned} ELF binaries and required assets satisfy "
        f"GLIBC <= {format_version(max_glibc)}."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Gate L3 verifier for Linux desktop bundles.")
    parser.add_argument("bundle_dir", type=Path, help="Path to desktop/dist/VCamDesktop")
    parser.add_argument(
        "--max-glibc",
        default="2.35",
        help="Maximum allowed GLIBC version (default: 2.35 for Ubuntu 22.04+ / Debian 12+)",
    )
    parser.add_argument("--no-require-adb", action="store_true", help="Do not require bundled adb binary")
    parser.add_argument("--skip-glibc", action="store_true", help="Skip ELF readelf GLIBC symbol scan")
    args = parser.parse_args()
    return verify_bundle(
        args.bundle_dir,
        parse_version(args.max_glibc),
        require_adb=not args.no_require_adb,
        check_glibc=not args.skip_glibc,
    )


if __name__ == "__main__":
    raise SystemExit(main())
