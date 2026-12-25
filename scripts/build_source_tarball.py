#!/usr/bin/env python3
"""Build a clean, reproducible, GPL-3.0-compliant source tarball (`framevcam-vX.Y.Z-src.tar.gz`).

Excludes local staging, internal maintenance scripts, and local build/cache directories
(`target/`, `.venv/`, `dist/`, `build/`, `vendor/`), while preserving executable bits and
strict LF endings on Linux scripts.
"""

from __future__ import annotations

import argparse
import io
from pathlib import Path
import tarfile

EXCLUDED_TOP_LEVEL = {
    ".git",
    "docs",
    "wiki",
    "AGENTS.md",
    "target",
    "release-dist",
}

EXCLUDED_TOP_PREFIXES = ("test-",)

PUBLIC_SCRIPTS = {
    "scripts/adb_usb_fallback.py",
    "scripts/benchmark_suite.py",
    "scripts/build_linux_packages.sh",
    "scripts/build_source_tarball.py",
    "scripts/fetch_adb.py",
    "scripts/sync_brand_icons.py",
    "scripts/sync_icons.py",
    "scripts/verify_linux_bundle.py",
    "scripts/verify_macos_bundle.py",
}

EXCLUDED_DIR_NAMES = {
    ".git",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".gradle",
    ".kotlin",
    "node_modules",
    "dist",
    "build",
    "vendor",
}

LF_REQUIRED_NAMES = {"gradlew", "AppRun", "Makefile", "PKGBUILD", "PKGBUILD-bin"}
EXEC_REQUIRED_NAMES = {"gradlew", "AppRun"}


def should_include_rel_path(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    if not parts or not parts[0]:
        return False
    if parts[0] in EXCLUDED_TOP_LEVEL or parts[0].startswith(EXCLUDED_TOP_PREFIXES):
        return False
    if parts[0] == "scripts" and rel_posix not in PUBLIC_SCRIPTS:
        return False
    for part in parts[:-1]:
        if part in EXCLUDED_DIR_NAMES or part.endswith(".egg-info"):
            return False
    fname = parts[-1]
    if fname.endswith((".pyc", ".pyo", ".pyd", ".so", ".dll", ".dylib", ".exe", ".apk", ".zip", ".AppImage", ".deb", ".rpm")):
        return False
    return True


def build_source_tarball(repo_root: Path, output_path: Path, version_tag: str) -> list[str]:
    """Create `<prefix>/...` gzipped tar archive and return sorted archived relative paths."""
    tag = version_tag if version_tag.startswith("v") else f"v{version_tag}"
    prefix = f"framevcam-{tag}"
    output_path.parent.mkdir(parents=True, exist_ok=True)

    archived: list[str] = []
    candidates: list[tuple[str, Path]] = []
    for p in sorted(repo_root.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = p.relative_to(repo_root).as_posix()
        if should_include_rel_path(rel):
            candidates.append((rel, p))

    with tarfile.open(output_path, "w:gz", format=tarfile.GNU_FORMAT) as tf:
        for rel, path in candidates:
            raw = path.read_bytes()
            if path.suffix == ".sh" or path.name in LF_REQUIRED_NAMES:
                raw = raw.replace(b"\r\n", b"\n")
            info = tarfile.TarInfo(name=f"{prefix}/{rel}")
            info.size = len(raw)
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            info.mtime = 0
            is_exec = path.suffix == ".sh" or path.name in EXEC_REQUIRED_NAMES
            info.mode = 0o755 if is_exec else 0o644
            tf.addfile(info, io.BytesIO(raw))
            archived.append(rel)

    return archived


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Build clean FrameVCam Linux source tarball.")
    parser.add_argument("--version", required=True, help="Release version tag (e.g. v0.12.1)")
    parser.add_argument("--out", type=Path, required=True, help="Output .tar.gz path")
    parser.add_argument("--source", type=Path, default=repo_root, help="Repository root directory")
    args = parser.parse_args()

    files = build_source_tarball(args.source.resolve(), args.out.resolve(), args.version)
    print(f"[src-tarball] Wrote {len(files)} files to {args.out} ({args.out.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
