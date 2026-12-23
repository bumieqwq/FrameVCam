#!/usr/bin/env python3
"""Sync Material Symbols SVG icons from Iconify and generate Android VectorDrawables.

Single source of truth: assets/icons/manifest.json
Desktop target:         desktop/src/vcam_desktop/assets/icons/<name>.svg
Android target:         android/app/src/main/res/drawable/ic_ms_<snake_name>.xml
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = ROOT / "assets" / "icons" / "manifest.json"
DESKTOP_ICON_DIR = ROOT / "desktop" / "src" / "vcam_desktop" / "assets" / "icons"
ANDROID_DRAWABLE_DIR = (
    ROOT / "android" / "app" / "src" / "main" / "res" / "drawable"
)

SVG_NS = "{http://www.w3.org/2000/svg}"


def to_android_resource_name(icon_name: str) -> str:
    return f"ic_ms_{icon_name.replace('-', '_')}"


def download_svg(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "vcam-icon-sync/1.0"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status} for {url}")
        return resp.read().decode("utf-8")


def svg_to_android_vector(svg_text: str, icon_name: str) -> str:
    root = ET.fromstring(svg_text)
    view_box = root.attrib.get("viewBox", "0 0 24 24").split()
    if len(view_box) == 4:
        vw, vh = view_box[2], view_box[3]
    else:
        vw, vh = "24", "24"

    paths: list[str] = []
    for elem in root.iter():
        tag = elem.tag.replace(SVG_NS, "")
        if tag == "path":
            d = elem.attrib.get("d")
            if d:
                paths.append(d)

    if not paths:
        raise ValueError(f"No <path> elements found in SVG for '{icon_name}'")

    path_lines = "\n".join(
        f'    <path\n        android:fillColor="#FFFFFFFF"\n        android:pathData="{d}" />'
        for d in paths
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f"<!-- Material Symbols: {icon_name} (Apache-2.0, synced via Iconify) -->\n"
        '<vector xmlns:android="http://schemas.android.com/apk/res/android"\n'
        '    android:width="24dp"\n'
        '    android:height="24dp"\n'
        f'    android:viewportWidth="{vw}"\n'
        f'    android:viewportHeight="{vh}">\n'
        f"{path_lines}\n"
        "</vector>\n"
    )


def main() -> int:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    api_template: str = manifest["api_template"]
    icons: list[str] = manifest["icons"]

    DESKTOP_ICON_DIR.mkdir(parents=True, exist_ok=True)
    ANDROID_DRAWABLE_DIR.mkdir(parents=True, exist_ok=True)

    failed: list[str] = []
    for name in icons:
        url = api_template.format(name=name)
        try:
            svg_text = download_svg(url)
            if "<svg" not in svg_text:
                raise ValueError("Response is not valid SVG")
            (DESKTOP_ICON_DIR / f"{name}.svg").write_text(svg_text, encoding="utf-8")

            android_xml = svg_to_android_vector(svg_text, name)
            android_file = ANDROID_DRAWABLE_DIR / f"{to_android_resource_name(name)}.xml"
            android_file.write_text(android_xml, encoding="utf-8")
            print(f"[OK] {name} -> SVG + {android_file.name}")
        except (urllib.error.URLError, ValueError, RuntimeError, ET.ParseError) as exc:
            print(f"[FAIL] {name}: {exc}", file=sys.stderr)
            failed.append(name)

    if failed:
        print(f"\nFailed to sync {len(failed)} icons: {', '.join(failed)}", file=sys.stderr)
        return 1

    print(f"\nSuccessfully synced {len(icons)} Material Symbols icons.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
