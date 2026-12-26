"""Static enforcement tests: Material Symbols icon completeness and zero Emoji policy."""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = REPO_ROOT / "assets" / "icons" / "manifest.json"
DESKTOP_ICONS = REPO_ROOT / "desktop" / "src" / "vcam_desktop" / "assets" / "icons"
ANDROID_DRAWABLES = REPO_ROOT / "android" / "app" / "src" / "main" / "res" / "drawable"

# Covers standard Emoji unicode blocks (Emoticons, Misc Symbols & Pictographs, Supplemental Symbols, Dingbats)
EMOJI_PATTERN = re.compile(
    "["
    "\U0001F300-\U0001F5FF"
    "\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\u2600-\u26FF"
    "\u2700-\u27BF"
    "]"
)


def test_material_symbols_assets_present_for_both_platforms() -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    icons: list[str] = manifest["icons"]
    assert len(icons) >= 20

    for name in icons:
        svg_file = DESKTOP_ICONS / f"{name}.svg"
        assert svg_file.exists(), f"Missing desktop SVG icon: {svg_file}"
        svg_text = svg_file.read_text(encoding="utf-8")
        assert "<svg" in svg_text and "<path" in svg_text

        xml_file = ANDROID_DRAWABLES / f"ic_ms_{name.replace('-', '_')}.xml"
        assert xml_file.exists(), f"Missing Android VectorDrawable: {xml_file}"
        xml_text = xml_file.read_text(encoding="utf-8")
        assert "<vector" in xml_text and "android:pathData=" in xml_text


def test_zero_emoji_in_desktop_and_android_sources() -> None:
    scan_roots = [
        REPO_ROOT / "desktop" / "src",
        REPO_ROOT / "android" / "app" / "src",
    ]
    extensions = {".py", ".kt", ".java", ".xml", ".qss"}
    violations: list[str] = []

    for root in scan_roots:
        if not root.exists():
            continue
        for file_path in root.rglob("*"):
            if file_path.suffix.lower() not in extensions or not file_path.is_file():
                continue
            content = file_path.read_text(encoding="utf-8", errors="ignore")
            for idx, line in enumerate(content.splitlines(), start=1):
                match = EMOJI_PATTERN.search(line)
                if match:
                    violations.append(f"{file_path.relative_to(REPO_ROOT)}:{idx} -> {match.group(0)!r}")

    assert not violations, "Emoji characters are forbidden in UI/source files:\n" + "\n".join(violations)


def test_unified_brand_app_icons_present_across_platforms() -> None:
    """Verify the unified Obsidian Minimal FrameVCam app icon is synced across Linux, Desktop, Windows, macOS, and Android."""
    master_svg = REPO_ROOT / "packaging" / "linux" / "icons" / "io.github.bumieqwq.FrameVCam.svg"
    linux_png = REPO_ROOT / "packaging" / "linux" / "icons" / "io.github.bumieqwq.FrameVCam.png"
    desktop_svg = DESKTOP_ICONS / "app_icon.svg"
    desktop_png = DESKTOP_ICONS / "app_icon.png"
    desktop_1024 = DESKTOP_ICONS / "app_icon_1024.png"
    desktop_ico = DESKTOP_ICONS / "app_icon.ico"

    for p in (master_svg, linux_png, desktop_svg, desktop_png, desktop_1024, desktop_ico):
        assert p.is_file() and p.stat().st_size > 500, f"Missing or empty brand icon asset: {p}"

    # Desktop SVG must match the Linux master SVG verbatim
    assert desktop_svg.read_text(encoding="utf-8") == master_svg.read_text(encoding="utf-8")
    # Windows ICO header magic: 00 00 01 00
    assert desktop_ico.read_bytes()[:4] == b"\x00\x00\x01\x00"

    # Android Adaptive Icon (API 26+) + legacy API 24-25 vector fallback + manifest wiring
    android_res = REPO_ROOT / "android" / "app" / "src" / "main" / "res"
    for rel in (
        "drawable/ic_launcher_background.xml",
        "drawable/ic_launcher_foreground.xml",
        "drawable/ic_launcher_monochrome.xml",
        "mipmap-anydpi-v26/ic_launcher.xml",
        "mipmap-anydpi-v26/ic_launcher_round.xml",
        "mipmap-anydpi/ic_launcher.xml",
        "mipmap-anydpi/ic_launcher_round.xml",
    ):
        p = android_res / rel
        assert p.is_file(), f"Missing Android brand launcher resource: {p}"

    manifest = (REPO_ROOT / "android" / "app" / "src" / "main" / "AndroidManifest.xml").read_text(encoding="utf-8")
    assert 'android:icon="@mipmap/ic_launcher"' in manifest
    assert 'android:roundIcon="@mipmap/ic_launcher_round"' in manifest
