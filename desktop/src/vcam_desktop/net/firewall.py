"""Cross-platform firewall & virtual-tunnel network-profile diagnostics.

Helps diagnose the #1 cause of remote tunnel (Tailscale / ZeroTier / WireGuard /
EasyTier / OpenVPN / FRP) connection timeouts on Windows: virtual TUN/Wintun
adapters defaulting to the Windows "Public" network profile where inbound TCP/UDP
traffic on VCam's listening port is silently dropped by Windows Defender Firewall.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
import subprocess
import sys

from vcam_desktop.net.discovery import NetworkInterface, get_network_interfaces


@dataclass(frozen=True, slots=True)
class WindowsNetProfile:
    interface_alias: str
    interface_index: int
    network_category: str  # "Public" | "Private" | "DomainAuthenticated" | other


@dataclass(frozen=True, slots=True)
class FirewallDiagnostic:
    platform: str
    port: int
    has_public_tunnel_nic: bool = False
    public_tunnel_nics: tuple[str, ...] = field(default_factory=tuple)
    port_allowed_public: bool = False
    port_allowed_private: bool = False
    needs_attention: bool = False
    summary_zh: str = ""
    summary_en: str = ""
    fix_command: str = ""


_TUNNEL_PROFILE_HINTS = (
    "tailscale",
    "zerotier",
    "wireguard",
    "wintun",
    "easytier",
    "openvpn",
    "tap-windows",
    "radmin",
    "hamachi",
    "vpn",
    "tun",
    "wg",
)


def parse_windows_net_profiles(output: str) -> list[WindowsNetProfile]:
    """Parse `Get-NetConnectionProfile` or `Format-List` text output into structured entries."""
    profiles: list[WindowsNetProfile] = []
    cur_alias = ""
    cur_index = -1
    cur_cat = ""

    def _flush() -> None:
        if cur_alias and cur_cat:
            profiles.append(
                WindowsNetProfile(
                    interface_alias=cur_alias,
                    interface_index=cur_index,
                    network_category=cur_cat,
                )
            )

    alias_re = re.compile(r"^\s*InterfaceAlias\s*:\s*(.+?)\s*$", re.IGNORECASE)
    index_re = re.compile(r"^\s*InterfaceIndex\s*:\s*(\d+)\s*$", re.IGNORECASE)
    cat_re = re.compile(r"^\s*NetworkCategory\s*:\s*([A-Za-z]+)\s*$", re.IGNORECASE)

    for line in output.splitlines():
        if not line.strip():
            _flush()
            cur_alias = ""
            cur_index = -1
            cur_cat = ""
            continue
        m_a = alias_re.match(line)
        if m_a:
            cur_alias = m_a.group(1).strip()
            continue
        m_i = index_re.match(line)
        if m_i:
            cur_index = int(m_i.group(1))
            continue
        m_c = cat_re.match(line)
        if m_c:
            cur_cat = m_c.group(1).strip()
            continue
    _flush()
    return profiles


def parse_windows_firewall_rules(output: str, port: int) -> tuple[bool, bool]:
    """Return `(allowed_public, allowed_private)` for enabled inbound Allow rules matching `port`."""
    allowed_public = False
    allowed_private = False
    target = str(int(port))

    # Split rule blocks on blank lines or Rule Name headers (works across English & Chinese netsh)
    blocks = re.split(r"\r?\n\s*\r?\n", output)
    for blk in blocks:
        if not blk.strip():
            continue
        low = blk.lower()
        # Must be enabled, inbound, and allow
        is_enabled = ("enabled:" in low and "yes" in low) or ("已启用:" in blk and "是" in blk)
        is_in = ("direction:" in low and "in" in low) or ("方向:" in blk and "入站" in blk)
        is_allow = ("action:" in low and "allow" in low) or ("操作:" in blk and "允许" in blk)
        if not (is_enabled and is_in and is_allow):
            continue

        # Check local port match (exact port, range covering port, or "Any" / "任何")
        port_matched = False
        for line in blk.splitlines():
            if not re.search(r"(?:LocalPort|本地端口)\s*:", line, re.IGNORECASE):
                continue
            val = line.split(":", 1)[1].strip()
            if val.lower() in ("any", "任何", "*"):
                port_matched = True
                break
            for token in val.split(","):
                tok = token.strip()
                if tok == target:
                    port_matched = True
                    break
                if "-" in tok:
                    lo_s, hi_s = tok.split("-", 1)
                    if lo_s.strip().isdigit() and hi_s.strip().isdigit():
                        if int(lo_s.strip()) <= int(port) <= int(hi_s.strip()):
                            port_matched = True
                            break
            if port_matched:
                break
        if not port_matched:
            continue

        # Inspect Profiles line
        for line in blk.splitlines():
            if not re.search(r"(?:Profiles|配置文件)\s*:", line, re.IGNORECASE):
                continue
            pval = line.split(":", 1)[1].lower()
            if "any" in pval or "任何" in pval:
                allowed_public = True
                allowed_private = True
            if "public" in pval or "公用" in pval:
                allowed_public = True
            if "private" in pval or "专用" in pval:
                allowed_private = True
            break

    return allowed_public, allowed_private


def build_windows_netsh_allow_command(port: int, rule_prefix: str = "FrameVCam") -> str:
    """Return an explicit, auditable Windows netsh command adding TCP+UDP inbound rules."""
    p = int(port)
    return (
        f'netsh advfirewall firewall delete rule name="{rule_prefix} TCP {p}" >nul 2>&1 & '
        f'netsh advfirewall firewall delete rule name="{rule_prefix} UDP {p}" >nul 2>&1 & '
        f'netsh advfirewall firewall add rule name="{rule_prefix} TCP {p}" '
        f"dir=in action=allow protocol=TCP localport={p} profile=private,public & "
        f'netsh advfirewall firewall add rule name="{rule_prefix} UDP {p}" '
        f"dir=in action=allow protocol=UDP localport={p} profile=private,public"
    )


def evaluate_windows_firewall_state(
    port: int,
    profiles: list[WindowsNetProfile],
    allowed_public: bool,
    allowed_private: bool,
    interfaces: list[NetworkInterface] | None = None,
) -> FirewallDiagnostic:
    """Pure diagnostic evaluator from parsed Windows network profiles and firewall rule flags."""
    virtual_names = {
        iface.name.lower()
        for iface in (interfaces or [])
        if iface.is_virtual and iface.category == "virtual"
    }
    public_tunnels: list[str] = []
    for prof in profiles:
        if prof.network_category.lower() != "public":
            continue
        low_alias = prof.interface_alias.lower()
        if low_alias in virtual_names or any(h in low_alias for h in _TUNNEL_PROFILE_HINTS):
            public_tunnels.append(prof.interface_alias)

    has_pub_tunnel = len(public_tunnels) > 0
    needs_attention = (has_pub_tunnel and not allowed_public) or (not allowed_private and not allowed_public)
    fix_cmd = build_windows_netsh_allow_command(port)

    if has_pub_tunnel and not allowed_public:
        nics_str = ", ".join(public_tunnels[:3])
        summary_zh = (
            f"检测到虚拟/隧道网卡 ({nics_str}) 处于 Windows「公用网络」配置文件，"
            f"且端口 {port} 未放行公用入站，可能导致 Tailscale/ZeroTier/WireGuard 等隧道 IP 连接超时。"
        )
        summary_en = (
            f"Detected virtual/tunnel NIC ({nics_str}) on Windows Public profile without an "
            f"inbound Public rule for port {port}; remote tunnel connections may time out."
        )
    elif not allowed_public and not allowed_private:
        summary_zh = (
            f"未检测到端口 {port} 的专用/公用入站放行规则。若手机通过局域网、隧道或公网 IP 连接超时，请放行该端口。"
        )
        summary_en = (
            f"No dedicated inbound firewall allow rule found for port {port}. "
            f"Allow port {port} if LAN, tunnel, or public IP connections time out."
        )
    elif allowed_public and allowed_private:
        summary_zh = f"Windows 防火墙已放行端口 {port}（专用 + 公用网络），支持局域网与隧道/公网直连。"
        summary_en = f"Windows Firewall allows port {port} on both Private and Public profiles."
    else:
        summary_zh = f"Windows 防火墙已放行端口 {port}（专用网络）；若需通过公用隧道网卡连接，建议放行公用入站。"
        summary_en = f"Windows Firewall allows port {port} on Private networks; allow Public profile for tunnel NICs."

    return FirewallDiagnostic(
        platform="win32",
        port=int(port),
        has_public_tunnel_nic=has_pub_tunnel,
        public_tunnel_nics=tuple(public_tunnels),
        port_allowed_public=allowed_public,
        port_allowed_private=allowed_private,
        needs_attention=needs_attention,
        summary_zh=summary_zh,
        summary_en=summary_en,
        fix_command=fix_cmd,
    )


def diagnose_firewall(
    port: int,
    interfaces: list[NetworkInterface] | None = None,
) -> FirewallDiagnostic:
    """Run fast, read-only OS firewall & tunnel-profile inspection (never triggers UAC)."""
    p = int(port)
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        profiles: list[WindowsNetProfile] = []
        allowed_public = False
        allowed_private = False

        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "Get-NetConnectionProfile | Select-Object InterfaceAlias,InterfaceIndex,NetworkCategory | Format-List",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3.5,
                creationflags=creationflags,
            )
            if proc.returncode == 0:
                profiles = parse_windows_net_profiles(proc.stdout)
        except Exception:
            pass

        try:
            proc_fw = subprocess.run(
                ["netsh", "advfirewall", "firewall", "show", "rule", "name=all", "dir=in"],
                capture_output=True,
                timeout=4.0,
                creationflags=creationflags,
            )
            if proc_fw.returncode == 0:
                from vcam_desktop.net.discovery import _decode_windows_oem

                fw_text = _decode_windows_oem(proc_fw.stdout)
                allowed_public, allowed_private = parse_windows_firewall_rules(fw_text, p)
        except Exception:
            pass

        ifaces = interfaces if interfaces is not None else get_network_interfaces()
        return evaluate_windows_firewall_state(
            port=p,
            profiles=profiles,
            allowed_public=allowed_public,
            allowed_private=allowed_private,
            interfaces=ifaces,
        )

    if sys.platform == "darwin":
        return FirewallDiagnostic(
            platform="darwin",
            port=p,
            needs_attention=False,
            summary_zh=f"macOS 若开启应用防火墙，请在「系统设置 → 网络 → 防火墙」中允许 FrameVCam 接收传入连接（端口 {p}）。",
            summary_en=f"If macOS Application Firewall is enabled, allow incoming connections for FrameVCam (port {p}).",
            fix_command=f"sudo /usr/libexec/ApplicationFirewall/socketfilterfw --getglobalstate",
        )

    return FirewallDiagnostic(
        platform=sys.platform,
        port=p,
        needs_attention=False,
        summary_zh=f"Linux 若启用 ufw / firewalld，请确保放行端口 {p}/tcp 与 {p}/udp（含虚拟隧道接口）。",
        summary_en=f"On Linux with ufw/firewalld enabled, allow {p}/tcp and {p}/udp including tunnel interfaces.",
        fix_command=f"sudo ufw allow {p}/tcp && sudo ufw allow {p}/udp",
    )


def allow_port_windows_uac(port: int, rule_prefix: str = "FrameVCam") -> tuple[bool, str]:
    """Explicitly request Windows UAC elevation to add TCP+UDP inbound rules for `port`."""
    if sys.platform != "win32":
        return False, "Windows firewall UAC helper is only supported on Windows."
    p = int(port)
    if not (1024 <= p <= 65535):
        return False, f"Invalid port: {p}"

    import ctypes

    cmd_args = f"/c {build_windows_netsh_allow_command(p, rule_prefix=rule_prefix)}"
    try:
        ret = ctypes.windll.shell32.ShellExecuteW(None, "runas", "cmd.exe", cmd_args, None, 0)
        if int(ret) > 32:
            return True, f"已请求 Windows 防火墙放行端口 {p}（TCP/UDP，专用 + 公用网络）。"
        return False, f"UAC 授权被取消或失败（错误码 {ret}）。"
    except Exception as exc:
        return False, f"调用 Windows 防火墙授权失败：{exc}"
