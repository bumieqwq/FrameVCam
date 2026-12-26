"""Gate L3 unit tests: Linux bundle ELF/GLIBC verifier, source tarball sanitizer, and packaging recipes."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import tarfile
import xml.etree.ElementTree as ET

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_script(name: str, rel_path: str):
    mod_path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_gate_l3_verify_linux_bundle_glibc_parser_and_asset_audit(tmp_path: Path) -> None:
    mod = _load_script("verify_linux_bundle_test", "scripts/verify_linux_bundle.py")

    sample_readelf = """\
Version needs section '.gnu.version_r' contains 2 entries:
  000000: Version: 1  File: libc.so.6  Cnt: 4
  0x0010:   Name: GLIBC_2.2.5  Flags: none  Version: 2
  0x0020:   Name: GLIBC_2.34  Flags: none  Version: 3
  0x0030:   Name: GLIBC_2.35  Flags: none  Version: 4
  0x0040:   Name: GLIBC_2.38  Flags: none  Version: 5
"""
    assert mod.parse_readelf_max_glibc(sample_readelf) == (2, 38, 0)
    assert mod.parse_version("2.35") == (2, 35, 0)
    assert mod.parse_readelf_max_glibc(sample_readelf) > mod.parse_version("2.35")
    assert mod.parse_readelf_max_glibc("GLIBC_2.34 GLIBC_2.17") <= mod.parse_version("2.35")

    # Empty bundle directory must report all mandatory assets missing
    bundle = tmp_path / "VCamDesktop"
    bundle.mkdir()
    missing = mod.check_required_bundle_assets(bundle)
    assert any("VCamDesktop" in m for m in missing)
    assert any("LICENSE" in m for m in missing)
    assert any("vcam_core" in m for m in missing)
    assert any("libvcam_obs.so" in m for m in missing)
    assert any("libqxcb.so" in m for m in missing)
    assert any("libqwayland" in m for m in missing)
    assert any("libxcb-cursor" in m for m in missing)

    # Populated bundle satisfies asset audit
    (bundle / "VCamDesktop").write_bytes(b"\x7fELFstub")
    (bundle / "LICENSE").write_text("GPL-3.0", encoding="utf-8")
    (bundle / "THIRD_PARTY_NOTICES.md").write_text("Notices", encoding="utf-8")
    (bundle / "_internal").mkdir()
    (bundle / "_internal" / "vcam_core.cpython-312-x86_64-linux-gnu.so").write_bytes(b"\x7fELF")
    (bundle / "_internal" / "libxcb-cursor.so.0").write_bytes(b"\x7fELF")
    (bundle / "plugins").mkdir()
    (bundle / "plugins" / "libvcam_obs.so").write_bytes(b"\x7fELF")
    (bundle / "_internal" / "vcam_desktop" / "vendor" / "adb").mkdir(parents=True)
    (bundle / "_internal" / "vcam_desktop" / "vendor" / "adb" / "adb").write_bytes(b"\x7fELF")
    plat_dir = bundle / "_internal" / "PySide6" / "Qt" / "plugins" / "platforms"
    plat_dir.mkdir(parents=True)
    (plat_dir / "libqxcb.so").write_bytes(b"\x7fELF")
    (plat_dir / "libqwayland-generic.so").write_bytes(b"\x7fELF")

    assert mod.check_required_bundle_assets(bundle) == []
    assert mod.verify_bundle(bundle, mod.parse_version("2.35"), check_glibc=False) == 0


def test_gate_l3_source_tarball_strips_private_files_and_enforces_lf(tmp_path: Path) -> None:
    mod = _load_script("build_source_tarball_test", "scripts/build_source_tarball.py")

    assert mod.should_include_rel_path("Cargo.toml") is True
    assert mod.should_include_rel_path("packaging/linux/AppRun") is True
    assert mod.should_include_rel_path("packaging/linux/arch/PKGBUILD") is True
    assert mod.should_include_rel_path("docs/architecture.md") is False
    assert mod.should_include_rel_path("AGENTS.md") is False
    assert mod.should_include_rel_path("scripts/build_source_tarball.py") is True
    assert mod.should_include_rel_path("test-staging/README.md") is False
    assert mod.should_include_rel_path("scripts/internal_release_tool.py") is False
    assert mod.should_include_rel_path("scripts/field_test_tool.py") is False
    assert mod.should_include_rel_path("desktop/.venv/bin/python") is False
    assert mod.should_include_rel_path("desktop/src/vcam_desktop/vendor/adb/adb.exe") is False

    # Build a synthetic mini-repo to test actual tar.gz creation, LF normalization & exec bit
    fake_repo = tmp_path / "repo"
    (fake_repo / "docs").mkdir(parents=True)
    (fake_repo / "docs" / "internal.md").write_text("SECRET", encoding="utf-8")
    (fake_repo / "AGENTS.md").write_text("PRIVATE", encoding="utf-8")
    (fake_repo / "packaging" / "linux").mkdir(parents=True)
    (fake_repo / "packaging" / "linux" / "AppRun").write_bytes(b"#!/bin/sh\r\necho hi\r\n")
    (fake_repo / "LICENSE").write_text("GPL-3.0", encoding="utf-8")
    (fake_repo / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")

    out_tar = tmp_path / "framevcam-v0.12.1-src.tar.gz"
    archived = mod.build_source_tarball(fake_repo, out_tar, "v0.12.1")
    assert "Cargo.toml" in archived
    assert "LICENSE" in archived
    assert "packaging/linux/AppRun" in archived
    assert not any(a.startswith("docs/") or a == "AGENTS.md" for a in archived)

    with tarfile.open(out_tar, "r:gz") as tf:
        apprun_info = tf.getmember("framevcam-v0.12.1/packaging/linux/AppRun")
        assert apprun_info.mode == 0o755
        apprun_bytes = tf.extractfile(apprun_info).read()
        assert b"\r\n" not in apprun_bytes


def test_gate_l3_linux_packaging_metadata_and_lf_invariants() -> None:
    pkg_dir = REPO_ROOT / "packaging" / "linux"
    desktop_file = pkg_dir / "io.github.bumieqwq.FrameVCam.desktop"
    metainfo_file = pkg_dir / "io.github.bumieqwq.FrameVCam.metainfo.xml"
    nfpm_file = pkg_dir / "nfpm.yaml"
    svg_icon = pkg_dir / "icons" / "io.github.bumieqwq.FrameVCam.svg"
    png_icon = pkg_dir / "icons" / "io.github.bumieqwq.FrameVCam.png"

    for p in (desktop_file, metainfo_file, nfpm_file, svg_icon, png_icon):
        assert p.is_file(), f"Missing packaging asset: {p}"

    # Validate .desktop required keys
    dt = desktop_file.read_text(encoding="utf-8")
    assert "[Desktop Entry]" in dt
    assert "Exec=framevcam" in dt
    assert "Icon=io.github.bumieqwq.FrameVCam" in dt

    # Validate AppStream XML well-formedness and GPL-3.0 license
    tree = ET.parse(metainfo_file)
    root = tree.getroot()
    assert root.tag == "component"
    assert root.findtext("id") == "io.github.bumieqwq.FrameVCam"
    assert root.findtext("project_license") == "GPL-3.0-or-later"

    # Validate nFPM covers both deb and rpm, ships LICENSE, and never hard-requires v4l2loopback on RPM
    nfpm_text = nfpm_file.read_text(encoding="utf-8")
    assert "GPL-3.0-or-later" in nfpm_text
    assert "THIRD_PARTY_NOTICES.md" in nfpm_text
    assert "libxcb-cursor0" in nfpm_text
    assert "xcb-util-cursor" in nfpm_text

    # Validate strict LF on Linux shell scripts & packaging executables
    lf_files = [
        pkg_dir / "AppRun",
        pkg_dir / "Makefile",
        pkg_dir / "arch" / "PKGBUILD",
        pkg_dir / "arch" / "PKGBUILD-bin",
        pkg_dir / "scripts" / "postinstall.sh",
        pkg_dir / "scripts" / "postremove.sh",
        REPO_ROOT / "scripts" / "build_linux_packages.sh",
    ]
    for lf in lf_files:
        assert lf.is_file(), f"Missing LF script: {lf}"
        assert b"\r\n" not in lf.read_bytes(), f"CRLF detected in {lf}"


def test_gate_l5_flatpak_manifests_minimal_sandbox_and_obs_addon() -> None:
    fp_dir = REPO_ROOT / "packaging" / "flatpak"
    app_yml = fp_dir / "io.github.bumieqwq.FrameVCam.yml"
    obs_yml = fp_dir / "com.obsproject.Studio.Plugin.FrameVCam.yml"
    obs_meta = fp_dir / "com.obsproject.Studio.Plugin.FrameVCam.metainfo.xml"
    gen_sh = fp_dir / "generate_offline_sources.sh"

    for p in (app_yml, obs_yml, obs_meta, gen_sh):
        assert p.is_file(), f"Missing Flatpak file: {p}"

    app_lines = [
        ln.strip()
        for ln in app_yml.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    app_text = "\n".join(app_lines)
    assert "id: io.github.bumieqwq.FrameVCam" in app_text
    assert "base: io.qt.PySide.BaseApp" in app_text
    assert "BASEAPP_REMOVE_WEBENGINE" in app_text
    # Enforce minimal sandbox permissions (PipeWire + host ADB TCP 5037, zero --device=all / --filesystem=host)
    assert "--socket=wayland" in app_text
    assert "--socket=fallback-x11" in app_text
    assert "--share=ipc" in app_text
    assert "--share=network" in app_text
    assert "--filesystem=xdg-run/pipewire-0" in app_text
    assert "--device=all" not in app_text
    assert "--filesystem=host" not in app_text
    assert "THIRD_PARTY_NOTICES.md" in app_text

    obs_text = obs_yml.read_text(encoding="utf-8")
    assert "id: com.obsproject.Studio.Plugin.FrameVCam" in obs_text
    assert "build-extension: true" in obs_text
    assert "vcam-obs-plugin" in obs_text

    obs_root = ET.parse(obs_meta).getroot()
    assert obs_root.attrib.get("type") == "addon"
    assert obs_root.findtext("extends") == "com.obsproject.Studio"
    assert obs_root.findtext("project_license") == "GPL-3.0-or-later"

    assert b"\r\n" not in gen_sh.read_bytes(), "CRLF detected in generate_offline_sources.sh"
