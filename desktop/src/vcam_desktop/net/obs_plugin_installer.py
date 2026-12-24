"""Cross-platform installer & status detector for the native VCam OBS Shared-Memory plugin (`vcam_obs`)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys


def _repo_root_candidates() -> list[Path]:
    cands: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            cands.append(Path(meipass))
        cands.append(Path(sys.executable).resolve().parent)
    here = Path(__file__).resolve()
    # desktop/src/vcam_desktop/net/obs_plugin_installer.py -> repo root
    for p in (here.parents[4], here.parents[3], here.parents[2]):
        if p not in cands:
            cands.append(p)
    return cands


def plugin_binary_filename() -> str:
    if sys.platform == "win32":
        return "vcam_obs.dll"
    if sys.platform == "darwin":
        return "libvcam_obs.dylib"
    return "libvcam_obs.so"


def find_built_obs_plugin_binary() -> Path | None:
    """Locate compiled `vcam_obs.dll` / `libvcam_obs.dylib` in bundled or Cargo build dirs."""
    fname = plugin_binary_filename()
    rel_paths = [
        Path("vcam_desktop") / "vendor" / "obs_plugin" / fname,
        Path("vendor") / "obs_plugin" / fname,
        Path("plugins") / fname,
        Path("target") / "release" / fname,
        Path("target") / "debug" / fname,
    ]
    for root in _repo_root_candidates():
        for rel in rel_paths:
            cand = root / rel
            if cand.is_file():
                return cand
    return None


def obs_plugin_install_target() -> Path:
    """Return standard per-machine/per-user OBS 28+ plugin target path (zero OBS core tampering)."""
    if sys.platform == "win32":
        prog_data = Path(os.environ.get("ProgramData", r"C:\ProgramData"))
        return prog_data / "obs-studio" / "plugins" / "vcam-obs" / "bin" / "64bit" / "vcam_obs.dll"
    if sys.platform == "darwin":
        return (
            Path.home()
            / "Library"
            / "Application Support"
            / "obs-studio"
            / "plugins"
            / "vcam-obs.plugin"
            / "Contents"
            / "MacOS"
            / "vcam-obs"
        )
    return Path.home() / ".config" / "obs-studio" / "plugins" / "vcam-obs" / "bin" / "64bit" / "libvcam_obs.so"


def is_obs_plugin_installed() -> bool:
    return obs_plugin_install_target().is_file()


def _macos_plugin_info_plist() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleExecutable</key>
    <string>vcam-obs</string>
    <key>CFBundleIdentifier</key>
    <string>com.vcam.obs-plugin</string>
    <key>CFBundleName</key>
    <string>vcam-obs</string>
    <key>CFBundlePackageType</key>
    <string>BNDL</string>
    <key>CFBundleShortVersionString</key>
    <string>0.10.0</string>
    <key>CFBundleVersion</key>
    <string>0.10.0</string>
</dict>
</plist>
"""


def install_obs_plugin(source_binary: Path | None = None) -> tuple[bool, str]:
    """Copy `vcam_obs` plugin into OBS Studio's plugin discovery directory."""
    src = source_binary or find_built_obs_plugin_binary()
    if src is None or not src.is_file():
        return False, f"未找到已编译的 OBS 插件 ({plugin_binary_filename()})，请先构建 vcam-obs-plugin。"
    dst = obs_plugin_install_target()
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        if sys.platform == "darwin":
            os.chmod(dst, 0o755)
            plist_path = dst.parents[1] / "Info.plist"
            plist_path.write_text(_macos_plugin_info_plist(), encoding="utf-8")
        return True, f"已安装 OBS 直连插件至 {dst}（重启 OBS 后在来源中添加「VCam Direct (Shared Memory)」即可）。"
    except PermissionError as exc:
        return False, f"权限不足，无法写入 {dst}（请以管理员运行或手动复制 {src}）：{exc}"
    except OSError as exc:
        return False, f"安装 OBS 插件失败：{exc}"


def uninstall_obs_plugin() -> tuple[bool, str]:
    """Remove installed `vcam_obs` plugin from OBS Studio's plugin directory."""
    dst = obs_plugin_install_target()
    if not dst.exists():
        return True, "OBS 直连插件当前未安装。"
    try:
        # Remove the plugin root folder (vcam-obs / vcam-obs.plugin) cleanly
        plugin_root = dst.parents[2] if dst.parents[2].name.startswith("vcam-obs") else dst
        if plugin_root.is_dir():
            shutil.rmtree(plugin_root)
        else:
            dst.unlink()
        return True, f"已卸载 OBS 直连插件 ({plugin_root})。"
    except OSError as exc:
        return False, f"卸载 OBS 插件失败（请先关闭 OBS Studio 后重试）：{exc}"
