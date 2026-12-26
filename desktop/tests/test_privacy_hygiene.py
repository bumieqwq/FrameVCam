"""Generic source-first privacy and hygiene unit gate for public repository files.

Contains strictly generic structural rules (zero host-specific identifiers):
- Strict IPv4 allowlist (blocks accidentally pasted real LAN/hotspot/VPN/APIPA addresses)
- Generic local user-home / Windows drive-letter path blocking
- Generic secret/credential & internal-navigation marker blocking
- PNG screenshot metadata stripping verification
"""

from __future__ import annotations

from pathlib import Path
import re

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]

EXCLUDED_TOP_LEVEL = {
    ".git",
    "docs",
    "wiki",
    "AGENTS.md",
    "target",
    "release-dist",
}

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

SKIP_DIR_NAMES = {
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
    "target",
    "vendor",
}

TEXT_EXTENSIONS = {
    ".py",
    ".rs",
    ".kt",
    ".java",
    ".xml",
    ".md",
    ".toml",
    ".yml",
    ".yaml",
    ".txt",
    ".kts",
    ".json",
    ".qss",
    ".gradle",
    ".properties",
    ".cpp",
    ".h",
    ".hpp",
    ".def",
    ".cmake",
    ".sh",
    ".desktop",
    ".rules",
    ".example",
}

SPECIAL_TEXT_NAMES = {
    "LICENSE",
    "README.md",
    "README_EN.md",
    "CHANGELOG.md",
    "AppRun",
    "Makefile",
    "PKGBUILD",
    "PKGBUILD-bin",
}

CPP_EXTENSIONS = {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx"}

# Strictly generic structural patterns (no personal identifiers stored in public tests)
GENERIC_FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("user_home_path", re.compile(r"(?:C:\\Users\\|/Users/|/home/)(?!runner\b|user\b|demo\b)[A-Za-z0-9._-]+", re.I)),
    ("local_drive_path", re.compile(r"\b[D-Z]:\\[A-Za-z0-9_.-]+")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("private_remote_ref", re.compile(r"http://127\.0\.0\.1:\d+/\S+\.git")),
]

# Strict IPv4 allowlist: RFC 5737 doc blocks, loopback/masks, and standard synthetic test ranges
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
ALLOWED_EXACT_IPV4 = {
    "0.0.0.0",
    "0.0.0.1",
    "1.0.0.0",
    "127.0.0.1",
    "255.255.255.255",
    "255.255.255.0",
    "255.255.0.0",
    "255.0.0.0",
    # Standard Docker /16 synthetic broadcast addresses paired with 172.17.0.1/16 & 172.20.0.1/16
    "172.17.255.255",
    "172.20.255.255",
}
ALLOWED_IPV4_PREFIXES = (
    # RFC 5737 documentation blocks (preferred for all new tests)
    "192.0.2.",
    "198.51.100.",
    "203.0.113.",
    # Generic synthetic RFC 1918 examples & standard Docker/libvirt defaults
    "192.168.1.",
    "192.168.10.",
    "192.168.42.",
    "192.168.50.",
    "192.168.99.",
    "192.168.122.",
    "10.0.0.",
    "10.0.10.",
    "10.8.0.",
    "10.9.0.",
    "10.10.0.",
    "10.20.0.",
    "172.16.0.",
    "172.17.0.",
    "172.20.0.",
    # Standard RFC 2544, RFC 6598 (CGNAT), and RFC 3927 (APIPA) synthetic test ranges
    "198.18.0.",
    "100.64.0.",
    "169.254.1.",
    "169.254.2.",
    "169.254.10.",
    "169.254.12.",
)

IPV4_EXEMPT_FILES = {
    "Cargo.lock",
    "desktop/tests/test_privacy_hygiene.py",
    "scripts/fetch_adb.py",
    "android/gradle/wrapper/gradle-wrapper.properties",
}


def _iter_public_text_files() -> list[tuple[str, Path]]:
    results: list[tuple[str, Path]] = []
    for p in sorted(REPO_ROOT.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(REPO_ROOT).parts
        if not rel_parts:
            continue
        if rel_parts[0] in EXCLUDED_TOP_LEVEL or rel_parts[0].startswith("test-"):
            continue
        if any(part in SKIP_DIR_NAMES or part.endswith(".egg-info") for part in rel_parts[:-1]):
            continue
        rel = p.relative_to(REPO_ROOT).as_posix()
        if rel_parts[0] == "scripts" and rel not in PUBLIC_SCRIPTS:
            continue
        if p.suffix.lower() not in TEXT_EXTENSIONS and p.name not in SPECIAL_TEXT_NAMES:
            continue
        results.append((rel, p))
    return results


def _is_valid_ipv4(token: str) -> bool:
    parts = token.split(".")
    if len(parts) != 4:
        return False
    return all(part.isdigit() and 0 <= int(part) <= 255 for part in parts)


def _is_allowed_ipv4(token: str) -> bool:
    if token in ALLOWED_EXACT_IPV4:
        return True
    return token.startswith(ALLOWED_IPV4_PREFIXES)


def test_public_source_files_have_no_leaked_paths_secrets_or_nonstandard_ips() -> None:
    violations: list[str] = []

    for rel, path in _iter_public_text_files():
        if rel == "desktop/tests/test_privacy_hygiene.py":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), 1):
            for label, pat in GENERIC_FORBIDDEN_PATTERNS:
                m = pat.search(line)
                if m:
                    violations.append(f"[{label}] {rel}:{lineno} matched {m.group(0)!r}")

            if rel not in IPV4_EXEMPT_FILES:
                for m in IPV4_RE.finditer(line):
                    ip = m.group(0)
                    if not _is_valid_ipv4(ip):
                        continue
                    prefix_ctx = line[max(0, m.start() - 16) : m.start()]
                    if re.search(
                        r"(?:version|ver|v|r|==|>=|<=|SDK|API|GLIBC|Qt|Python|OBS|Android)\s*[:=]?\s*$",
                        prefix_ctx,
                        re.I,
                    ):
                        continue
                    if not _is_allowed_ipv4(ip):
                        violations.append(
                            f"[non_standard_ipv4] {rel}:{lineno} -> {ip!r} "
                            "(use RFC 5737 192.0.2.x / 198.51.100.x / 203.0.113.x or standard synthetic placeholders)"
                        )

    assert not violations, "Source-first hygiene check FAILED:\n" + "\n".join(violations[:40])


def test_public_screenshots_have_no_embedded_text_metadata() -> None:
    screenshots_dir = REPO_ROOT / "assets" / "screenshots"
    if not screenshots_dir.is_dir():
        return
    violations: list[str] = []
    forbidden_meta_keys = {"exif", "comment", "description", "author", "software", "title", "xml:com.adobe.xmp"}
    for png in sorted(screenshots_dir.glob("*.png")):
        with Image.open(png) as im:
            for k, v in im.info.items():
                kl = k.lower()
                if kl in forbidden_meta_keys or (isinstance(v, str) and len(v) > 0):
                    violations.append(f"{png.name} contains PNG metadata key {k!r}={str(v)[:60]!r}")
    assert not violations, "Screenshot metadata hygiene check FAILED:\n" + "\n".join(violations)
