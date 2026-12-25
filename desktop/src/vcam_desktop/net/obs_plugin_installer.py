"""Cross-platform installer, multi-location OBS detector & UAC helper for the native OBS SHM plugin (`vcam_obs`)."""

from __future__ import annotations

import base64
import ctypes
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys

if sys.platform == "win32":
    from ctypes import wintypes
else:  # pragma: no cover - Windows-only types
    wintypes = None  # type: ignore[assignment]


@dataclass(frozen=True)
class ObsInstallCandidate:
    """One candidate installation destination for the FrameVCam OBS Studio plugin."""

    kind: str  # "obs_dir" | "portable" | "programdata"
    label: str
    obs_root: Path | None
    plugin_target: Path
    source_hint: str
    is_portable: bool = False
    is_running: bool = False
    needs_elevation: bool = False
    is_installed: bool = False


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
        Path("plugins") / fname,
        Path("vcam_desktop") / "vendor" / "obs_plugin" / fname,
        Path("vendor") / "obs_plugin" / fname,
        Path("target") / "release" / fname,
        Path("target") / "debug" / fname,
    ]
    for root in _repo_root_candidates():
        for rel in rel_paths:
            cand = root / rel
            if cand.is_file():
                return cand
    return None


def _linux_xdg_config_home() -> Path:
    raw = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return Path(raw) if raw else (Path.home() / ".config")


def obs_plugin_install_target() -> Path:
    """Return standard per-machine/per-user OBS 28+ plugin target path.

    On Windows, OBS 28-32+ scans `%ProgramData%\\obs-studio\\plugins\\%module%\\bin\\64bit\\%module%.dll`,
    so the folder name (`vcam_obs`) MUST match the DLL stem (`vcam_obs.dll`).
    On Linux, OBS 28-32+ scans `$XDG_CONFIG_HOME/obs-studio/plugins/%module%/bin/64bit/%module%.so`.
    """
    if sys.platform == "win32":
        prog_data = Path(os.environ.get("ProgramData", r"C:\ProgramData"))
        return prog_data / "obs-studio" / "plugins" / "vcam_obs" / "bin" / "64bit" / "vcam_obs.dll"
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
    return _linux_xdg_config_home() / "obs-studio" / "plugins" / "vcam_obs" / "bin" / "64bit" / "vcam_obs.so"


def legacy_misnamed_plugin_root() -> Path | None:
    """Return legacy Windows v0.10.0 misnamed `vcam-obs` folder that OBS skipped due to `%module%` mismatch."""
    if sys.platform != "win32":
        return None
    prog_data = Path(os.environ.get("ProgramData", r"C:\ProgramData"))
    return prog_data / "obs-studio" / "plugins" / "vcam-obs"


def infer_obs_root(selected_path: Path) -> Path | None:
    """Infer the OBS Studio installation root from any subdirectory or `obs64.exe` path."""
    p = Path(selected_path)
    if p.is_file():
        p = p.parent
    parts_lower = [part.lower() for part in p.parts]
    if len(parts_lower) >= 2 and parts_lower[-2:] == ["bin", "64bit"]:
        return p.parents[1]
    if len(parts_lower) >= 2 and parts_lower[-2:] == ["obs-plugins", "64bit"]:
        return p.parents[1]
    if parts_lower and parts_lower[-1] in ("bin", "obs-plugins"):
        return p.parent
    if (p / "bin" / "64bit" / "obs64.exe").is_file() or (p / "obs-plugins" / "64bit").is_dir():
        return p
    return None


def is_obs_portable_dir(obs_root: Path) -> bool:
    """Return True if an OBS installation directory uses portable mode."""
    for marker in ("portable_mode.txt", "obs_portable_mode.txt", "user_mode.txt"):
        if (obs_root / marker).exists():
            return True
    return False


def normalize_obs_plugin_target(selected_path: Path) -> Path:
    """Normalize a user-selected OBS path (root, `bin/64bit`, `obs-plugins/64bit`, or `plugins`)
    into the exact target plugin binary path."""
    p = Path(selected_path)
    if sys.platform == "darwin":
        if p.name == "vcam-obs" or p.suffix == ".dylib":
            return p
        return obs_plugin_install_target()

    if sys.platform != "win32":
        if p.suffix.lower() == ".so":
            return p
        low_parts = [part.lower() for part in p.parts]
        if len(low_parts) >= 2 and low_parts[-2:] == ["bin", "64bit"]:
            return p / "vcam_obs.so"
        if low_parts and low_parts[-1] == "vcam_obs":
            return p / "bin" / "64bit" / "vcam_obs.so"
        if low_parts and low_parts[-1] == "plugins":
            return p / "vcam_obs" / "bin" / "64bit" / "vcam_obs.so"
        if low_parts and low_parts[-1] == "obs-studio":
            return p / "plugins" / "vcam_obs" / "bin" / "64bit" / "vcam_obs.so"
        if low_parts and low_parts[-1] == "obs-plugins":
            return p / "vcam_obs.so"
        return p / "vcam_obs" / "bin" / "64bit" / "vcam_obs.so"

    if p.suffix.lower() == ".dll":
        return p

    low_parts = [part.lower() for part in p.parts]
    if low_parts and low_parts[-1] == "plugins" and len(low_parts) >= 2 and low_parts[-2] == "obs-studio":
        return p / "vcam_obs" / "bin" / "64bit" / "vcam_obs.dll"
    if len(low_parts) >= 2 and low_parts[-2:] == ["obs-plugins", "64bit"]:
        return p / "vcam_obs.dll"
    if low_parts and low_parts[-1] == "obs-plugins":
        return p / "64bit" / "vcam_obs.dll"
    if len(low_parts) >= 2 and low_parts[-2:] == ["bin", "64bit"]:
        return p.parents[1] / "obs-plugins" / "64bit" / "vcam_obs.dll"
    if low_parts and low_parts[-1] == "bin":
        return p.parent / "obs-plugins" / "64bit" / "vcam_obs.dll"
    return p / "obs-plugins" / "64bit" / "vcam_obs.dll"


def _path_needs_elevation(target_file: Path) -> bool:
    if sys.platform != "win32":
        return False
    probe_dir = target_file.parent
    while not probe_dir.exists() and probe_dir.parent != probe_dir:
        probe_dir = probe_dir.parent
    try:
        test_file = probe_dir / f".vcam_write_probe_{os.getpid()}"
        test_file.write_bytes(b"")
        test_file.unlink(missing_ok=True)
        return False
    except OSError:
        return True


def _detect_running_obs_roots_win32() -> list[Path]:
    """Inspect running `obs64.exe` processes via Win32 Toolhelp32 API (zero subprocess overhead)."""
    if sys.platform != "win32" or wintypes is None or not hasattr(ctypes, "windll"):
        return []
    roots: list[Path] = []
    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    try:
        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32FirstW.restype = wintypes.BOOL
        k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32NextW.restype = wintypes.BOOL
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [ctypes.c_void_p]

        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return []
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                exe_name = entry.szExeFile.lower()
                if exe_name in ("obs64.exe", "obs32.exe"):
                    hproc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, entry.th32ProcessID)
                    if hproc:
                        try:
                            buf = ctypes.create_unicode_buffer(1024)
                            sz = wintypes.DWORD(1024)
                            if k32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(sz)):
                                root = infer_obs_root(Path(buf.value))
                                if root is not None and root not in roots:
                                    roots.append(root)
                        finally:
                            k32.CloseHandle(hproc)
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
    except Exception:
        return []
    return roots


def _detect_registry_obs_roots_win32() -> list[Path]:
    if sys.platform != "win32":
        return []
    roots: list[Path] = []
    try:
        import winreg
    except ImportError:
        return roots

    queries = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\OBS Studio", ""),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\OBS Studio", ""),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\OBS Studio", ""),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\OBS Studio", "InstallLocation"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\OBS Studio", "InstallLocation"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\OBS Studio", "DisplayIcon"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\OBS Studio", "DisplayIcon"),
    ]
    for hive, subkey, val_name in queries:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                val, _ = winreg.QueryValueEx(key, val_name)
                if not isinstance(val, str) or not val.strip():
                    continue
                raw = val.strip().strip('"').split(",")[0].strip()
                p = Path(raw)
                root = infer_obs_root(p) or (p if p.is_dir() else None)
                if root is not None and root.is_dir():
                    if root not in roots:
                        roots.append(root)
        except OSError:
            continue
    return roots


def _detect_common_obs_roots_win32() -> list[Path]:
    if sys.platform != "win32":
        return []
    candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "obs-studio",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "obs-studio",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        / "Steam"
        / "steamapps"
        / "common"
        / "OBS Studio",
    ]
    return [p for p in candidates if (p / "bin" / "64bit" / "obs64.exe").is_file() or (p / "obs-plugins" / "64bit").is_dir()]


def _is_obs_running_linux(proc_root: Path = Path("/proc")) -> bool:
    if not proc_root.is_dir():
        return False
    try:
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            comm_path = entry / "comm"
            try:
                if comm_path.read_text(encoding="utf-8", errors="ignore").strip() == "obs":
                    return True
            except OSError:
                continue
    except OSError:
        return False
    return False


def _linux_plugin_present(target: Path) -> bool:
    return target.is_file() or (target.parent / "libvcam_obs.so").is_file()


def _detect_linux_obs_installations(
    *,
    home: Path | None = None,
    xdg_config_home: Path | None = None,
    proc_root: Path = Path("/proc"),
) -> list[ObsInstallCandidate]:
    home_dir = home or Path.home()
    xdg_cfg = xdg_config_home or _linux_xdg_config_home()
    running = _is_obs_running_linux(proc_root)

    candidates: list[ObsInstallCandidate] = []
    native_target = xdg_cfg / "obs-studio" / "plugins" / "vcam_obs" / "bin" / "64bit" / "vcam_obs.so"
    candidates.append(
        ObsInstallCandidate(
            kind="programdata",
            label=f"OBS Studio 用户插件目录: {native_target.parents[2]}",
            obs_root=xdg_cfg / "obs-studio",
            plugin_target=native_target,
            source_hint="Linux 原生 OBS 28-32+ 标准插件目录",
            is_running=running,
            is_installed=_linux_plugin_present(native_target),
        )
    )

    flatpak_root = home_dir / ".var" / "app" / "com.obsproject.Studio"
    if flatpak_root.is_dir():
        fp_target = (
            flatpak_root
            / "config"
            / "obs-studio"
            / "plugins"
            / "vcam_obs"
            / "bin"
            / "64bit"
            / "vcam_obs.so"
        )
        candidates.append(
            ObsInstallCandidate(
                kind="obs_dir",
                label=f"Flatpak OBS 插件目录: {fp_target.parents[2]}",
                obs_root=flatpak_root / "config" / "obs-studio",
                plugin_target=fp_target,
                source_hint="Flatpak 版 OBS (需共享 IPC/SHM，否则建议使用本地 HTTP 拉流)",
                is_running=running,
                is_installed=_linux_plugin_present(fp_target),
            )
        )

    snap_root = home_dir / "snap" / "obs-studio" / "current"
    if snap_root.is_dir():
        snap_target = (
            snap_root
            / ".config"
            / "obs-studio"
            / "plugins"
            / "vcam_obs"
            / "bin"
            / "64bit"
            / "vcam_obs.so"
        )
        candidates.append(
            ObsInstallCandidate(
                kind="obs_dir",
                label=f"Snap OBS 插件目录: {snap_target.parents[2]}",
                obs_root=snap_root / ".config" / "obs-studio",
                plugin_target=snap_target,
                source_hint="Snap 版 OBS 用户插件目录",
                is_running=running,
                is_installed=_linux_plugin_present(snap_target),
            )
        )
    return candidates


def detect_obs_installations() -> list[ObsInstallCandidate]:
    """Detect all candidate OBS Studio plugin installation locations on the current OS."""
    if sys.platform == "darwin":
        target = obs_plugin_install_target()
        return [
            ObsInstallCandidate(
                kind="programdata",
                label="OBS Studio 用户插件目录",
                obs_root=None,
                plugin_target=target,
                source_hint="macOS 标准插件目录",
                is_installed=target.is_file(),
            )
        ]
    if sys.platform != "win32":
        return _detect_linux_obs_installations()

    candidates: list[ObsInstallCandidate] = []
    seen_targets: set[str] = set()

    def _add_obs_root(root: Path, hint: str, *, running: bool = False) -> None:
        resolved_root = root.resolve()
        target = normalize_obs_plugin_target(resolved_root)
        key = str(target).lower()
        if key in seen_targets:
            return
        seen_targets.add(key)
        portable = is_obs_portable_dir(resolved_root)
        kind = "portable" if portable else "obs_dir"
        tag = "便携版 OBS 目录" if portable else "OBS 安装目录"
        candidates.append(
            ObsInstallCandidate(
                kind=kind,
                label=f"{tag}: {resolved_root}",
                obs_root=resolved_root,
                plugin_target=target,
                source_hint=hint,
                is_portable=portable,
                is_running=running,
                needs_elevation=_path_needs_elevation(target),
                is_installed=target.is_file(),
            )
        )

    for root in _detect_running_obs_roots_win32():
        _add_obs_root(root, "正在运行的 OBS 进程", running=True)
    for root in _detect_registry_obs_roots_win32():
        _add_obs_root(root, "Windows 注册表自动检测")
    for root in _detect_common_obs_roots_win32():
        _add_obs_root(root, "默认安装路径检测")

    # Always offer the official OBS 28-32+ %ProgramData% %module%-compliant directory
    global_target = obs_plugin_install_target()
    global_key = str(global_target).lower()
    if global_key not in seen_targets:
        seen_targets.add(global_key)
        candidates.append(
            ObsInstallCandidate(
                kind="programdata",
                label=f"系统全局 OBS 插件目录 (ProgramData): {global_target.parents[2]}",
                obs_root=None,
                plugin_target=global_target,
                source_hint="OBS 28-32+ 标准全局目录 (升级 OBS 不丢插件，不适用便携版)",
                is_portable=False,
                is_running=False,
                needs_elevation=_path_needs_elevation(global_target),
                is_installed=global_target.is_file(),
            )
        )

    return candidates


def list_installed_obs_plugins() -> list[Path]:
    """Return all currently installed `vcam_obs` plugin binary paths across known locations."""
    found: list[Path] = []
    seen: set[str] = set()
    for cand in detect_obs_installations():
        if cand.plugin_target.is_file():
            k = str(cand.plugin_target).lower()
            if k not in seen:
                seen.add(k)
                found.append(cand.plugin_target)
    global_target = obs_plugin_install_target()
    if global_target.is_file() and str(global_target).lower() not in seen:
        found.append(global_target)
    return found


def is_obs_plugin_installed() -> bool:
    return bool(list_installed_obs_plugins())


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(262144):
            h.update(chunk)
    return h.hexdigest()


def _ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def _run_elevated_powershell(script: str, timeout_ms: int = 60_000) -> tuple[bool, int]:
    """Run a PowerShell snippet via Windows UAC (`ShellExecuteExW` runas) and wait for exit code."""
    if sys.platform != "win32" or wintypes is None or not hasattr(ctypes, "windll"):
        return False, -1

    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    SW_HIDE = 0
    WAIT_OBJECT_0 = 0x00000000

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", wintypes.ULONG),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIconOrMonitor", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    params = f"-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -EncodedCommand {encoded}"

    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = "powershell.exe"
    sei.lpParameters = params
    sei.nShow = SW_HIDE

    shell32 = ctypes.windll.shell32
    k32 = ctypes.windll.kernel32
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        return False, int(ctypes.GetLastError())

    if not sei.hProcess:
        return True, 0
    try:
        wait_res = k32.WaitForSingleObject(sei.hProcess, timeout_ms)
        if wait_res != WAIT_OBJECT_0:
            return False, -2
        exit_code = wintypes.DWORD(1)
        k32.GetExitCodeProcess(sei.hProcess, ctypes.byref(exit_code))
        return exit_code.value == 0, int(exit_code.value)
    finally:
        k32.CloseHandle(sei.hProcess)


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
    <string>0.11.1</string>
    <key>CFBundleVersion</key>
    <string>0.11.1</string>
</dict>
</plist>
"""


def _cleanup_legacy_misnamed_plugin(*, elevated: bool = False) -> None:
    legacy = legacy_misnamed_plugin_root()
    if legacy is None or not legacy.exists():
        return
    try:
        shutil.rmtree(legacy)
    except OSError:
        if elevated and sys.platform == "win32":
            _run_elevated_powershell(
                f"if (Test-Path -LiteralPath {_ps_quote(str(legacy))}) {{ Remove-Item -LiteralPath {_ps_quote(str(legacy))} -Recurse -Force }}"
            )


def install_obs_plugin(
    source_binary: Path | None = None,
    *,
    target_path: Path | None = None,
    elevated: bool = True,
) -> tuple[bool, str]:
    """Copy `vcam_obs` plugin into the selected OBS Studio plugin directory (with optional Windows UAC elevation)."""
    src = source_binary or find_built_obs_plugin_binary()
    if src is None or not src.is_file():
        return False, f"未找到已编译的 OBS 插件 ({plugin_binary_filename()})，请先构建 vcam-obs-plugin。"

    dst = normalize_obs_plugin_target(target_path) if target_path is not None else obs_plugin_install_target()
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        if sys.platform == "darwin":
            os.chmod(dst, 0o755)
            plist_path = dst.parents[1] / "Info.plist"
            plist_path.write_text(_macos_plugin_info_plist(), encoding="utf-8")
        elif sys.platform != "win32":
            os.chmod(dst, 0o755)
            # Clean up legacy sibling libvcam_obs.so when installing canonical vcam_obs.so
            legacy_so = dst.parent / "libvcam_obs.so"
            if dst.name == "vcam_obs.so" and legacy_so.is_file() and legacy_so.resolve() != dst.resolve():
                try:
                    legacy_so.unlink()
                except OSError:
                    pass
        _cleanup_legacy_misnamed_plugin(elevated=False)
        return (
            True,
            f"已安装 OBS 直连插件至 {dst}（重启 OBS 后在来源中添加「FrameVCam Direct (Shared Memory)」即可）。",
        )
    except PermissionError as exc:
        if sys.platform == "win32" and elevated:
            legacy = legacy_misnamed_plugin_root()
            cleanup_cmd = (
                f"if (Test-Path -LiteralPath {_ps_quote(str(legacy))}) {{ Remove-Item -LiteralPath {_ps_quote(str(legacy))} -Recurse -Force -ErrorAction SilentlyContinue }}; "
                if legacy is not None and legacy.exists()
                else ""
            )
            ps = (
                "$ErrorActionPreference = 'Stop'; "
                f"New-Item -ItemType Directory -Force -Path {_ps_quote(str(dst.parent))} | Out-Null; "
                f"Copy-Item -LiteralPath {_ps_quote(str(src))} -Destination {_ps_quote(str(dst))} -Force; "
                f"{cleanup_cmd}"
                "exit 0"
            )
            ok, code = _run_elevated_powershell(ps)
            if ok and dst.is_file() and _file_sha256(dst) == _file_sha256(src):
                return (
                    True,
                    f"已通过管理员权限安装 OBS 直连插件至 {dst}（重启 OBS 后在来源中添加「FrameVCam Direct (Shared Memory)」即可）。",
                )
            return (
                False,
                f"管理员提权安装未完成（退出码 {code}，可能取消了 UAC 或 OBS 正在占用文件）。请关闭 OBS 后重试，或点击「打开插件位置」手动复制。",
            )
        return False, f"权限不足，无法写入 {dst}（请允许管理员权限或手动复制 {src}）：{exc}"
    except OSError as exc:
        return False, f"安装 OBS 插件失败（若 OBS 正在运行请先关闭 OBS 后重试）：{exc}"


def _uninstall_single_path(dst: Path, *, elevated: bool) -> tuple[bool, str]:
    if not dst.exists():
        return True, ""
    # Only delete the parent folder if it is our dedicated `vcam_obs` / `vcam-obs.plugin` bundle directory;
    # NEVER delete OBS's own `obs-plugins/64bit` folder!
    target_to_remove: Path = dst
    if len(dst.parents) >= 3 and dst.parents[2].name.lower() in ("vcam_obs", "vcam-obs", "vcam-obs.plugin"):
        target_to_remove = dst.parents[2]
    try:
        if target_to_remove.is_dir():
            shutil.rmtree(target_to_remove)
        else:
            target_to_remove.unlink()
        return True, str(target_to_remove)
    except PermissionError:
        if sys.platform == "win32" and elevated:
            ps = (
                "$ErrorActionPreference = 'Stop'; "
                f"Remove-Item -LiteralPath {_ps_quote(str(target_to_remove))} -Recurse -Force; "
                "exit 0"
            )
            ok, _code = _run_elevated_powershell(ps)
            if ok and not target_to_remove.exists():
                return True, str(target_to_remove)
        return False, f"权限不足或文件被占用，无法删除 {target_to_remove}"
    except OSError as exc:
        return False, f"删除失败 ({target_to_remove})：{exc}"


def uninstall_obs_plugin(
    *,
    target_path: Path | None = None,
    elevated: bool = True,
) -> tuple[bool, str]:
    """Remove installed `vcam_obs` plugin from the given path or all detected OBS plugin locations."""
    targets: list[Path]
    if target_path is not None:
        targets = [normalize_obs_plugin_target(target_path)]
    else:
        targets = list_installed_obs_plugins()
        default_dst = obs_plugin_install_target()
        if default_dst.exists() and default_dst not in targets:
            targets.append(default_dst)

    _cleanup_legacy_misnamed_plugin(elevated=elevated)

    if not targets:
        return True, "OBS 直连插件当前未安装。"

    removed: list[str] = []
    errors: list[str] = []
    for dst in targets:
        ok, info = _uninstall_single_path(dst, elevated=elevated)
        if ok and info:
            removed.append(info)
        elif not ok:
            errors.append(info)

    if errors:
        return False, "部分插件卸载失败（请先关闭 OBS Studio 后重试）：" + "；".join(errors)
    return True, f"已卸载 OBS 直连插件（{', '.join(removed)}）。"


def reveal_plugin_binary(source_binary: Path | None = None) -> tuple[bool, str]:
    """Open the OS file manager highlighting the compiled OBS plugin binary for manual installation."""
    src = source_binary or find_built_obs_plugin_binary()
    if src is None or not src.is_file():
        return False, f"未找到插件文件 ({plugin_binary_filename()})。"
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer.exe", f"/select,{src.resolve()}"])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(src.resolve())])
        else:
            subprocess.Popen(["xdg-open", str(src.resolve().parent)])
        return True, f"已在文件管理器中定位插件文件：{src.resolve()}"
    except OSError as exc:
        return False, f"无法打开文件管理器：{exc}"


def build_manual_install_guide(source_binary: Path | None = None, *, lang: str = "zh") -> str:
    """Return concise step-by-step manual OBS plugin installation instructions."""
    src = source_binary or find_built_obs_plugin_binary()
    src_str = str(src.resolve()) if src is not None else plugin_binary_filename()
    if lang.lower().startswith("en"):
        if sys.platform == "win32":
            return (
                "Manual install (OBS Studio 28-32+, standard or portable):\n"
                f"1. Binary: {src_str}\n"
                "2. Copy vcam_obs.dll into <OBS>\\obs-plugins\\64bit\\vcam_obs.dll\n"
                "   or C:\\ProgramData\\obs-studio\\plugins\\vcam_obs\\bin\\64bit\\vcam_obs.dll\n"
                "3. Restart OBS Studio and add 'FrameVCam Direct (Shared Memory)'."
            )
        if sys.platform == "darwin":
            return (
                "macOS manual install:\n"
                f"1. Binary: {src_str}\n"
                "2. Copy to ~/Library/Application Support/obs-studio/plugins/vcam-obs.plugin/Contents/MacOS/vcam-obs\n"
                "3. Restart OBS Studio and add 'FrameVCam Direct (Shared Memory)'."
            )
        return (
            "Linux manual install:\n"
            f"1. Binary: {src_str}\n"
            "2. Copy to ~/.config/obs-studio/plugins/vcam_obs/bin/64bit/vcam_obs.so\n"
            "   (Flatpak OBS: ~/.var/app/com.obsproject.Studio/config/obs-studio/plugins/vcam_obs/bin/64bit/vcam_obs.so)\n"
            "3. Restart OBS Studio and add 'FrameVCam Direct (Shared Memory)'."
        )
    if sys.platform == "win32":
        return (
            "手动安装步骤（OBS Studio 28-32+）：\n"
            f"1. 插件位置：{src_str}\n"
            "2. 复制 vcam_obs.dll 到 <OBS>\\obs-plugins\\64bit\\vcam_obs.dll\n"
            "   或 C:\\ProgramData\\obs-studio\\plugins\\vcam_obs\\bin\\64bit\\vcam_obs.dll\n"
            "3. 重启 OBS Studio，在「来源」添加「FrameVCam Direct (Shared Memory)」。"
        )
    if sys.platform == "darwin":
        return (
            "macOS 手动安装：\n"
            f"1. 插件位置：{src_str}\n"
            "2. 复制至 ~/Library/Application Support/obs-studio/plugins/vcam-obs.plugin/Contents/MacOS/vcam-obs\n"
            "3. 重启 OBS Studio，添加「FrameVCam Direct (Shared Memory)」。"
        )
    return (
        "Linux 手动安装：\n"
        f"1. 插件位置：{src_str}\n"
        "2. 复制并重命名为 ~/.config/obs-studio/plugins/vcam_obs/bin/64bit/vcam_obs.so\n"
        "   （Flatpak 版 OBS：~/.var/app/com.obsproject.Studio/config/obs-studio/plugins/vcam_obs/bin/64bit/vcam_obs.so）\n"
        "3. 重启 OBS Studio，添加「FrameVCam Direct (Shared Memory)」。"
    )
