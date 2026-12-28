"""Cross-platform firewall, virtual-tunnel, and transparent-proxy diagnostics.

Helps diagnose common causes of remote tunnel (Tailscale / ZeroTier / WireGuard /
EasyTier / OpenVPN / FRP) connection failures:
1. Windows Defender Firewall blocking Public-profile virtual TUN/Wintun adapters.
2. Third-party WFP security suites or coexisting proxy TUN adapters (Clash/Mihomo/sing-box).
3. EasyTier KCP/QUIC transparent TCP proxy blackholes when kernel stack NAT is incompatible.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import ipaddress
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
    firewall_enabled_public: bool = True
    firewall_enabled_private: bool = True
    detected_tunnel_nics: tuple[str, ...] = field(default_factory=tuple)
    tunnel_warnings_zh: tuple[str, ...] = field(default_factory=tuple)
    tunnel_warnings_en: tuple[str, ...] = field(default_factory=tuple)
    lang: str = "zh"

    def summary_for(self, lang: str = "zh") -> str:
        return self.summary_en if str(lang).lower().startswith("en") else self.summary_zh

    def details_for(self, lang: str = "zh") -> str:
        is_en = str(lang).lower().startswith("en")
        parts: list[str] = []
        if self.detected_tunnel_nics:
            lbl = "Detected virtual/tunnel NICs: " if is_en else "已检测到虚拟/隧道网卡："
            parts.append(lbl + ", ".join(self.detected_tunnel_nics))
        warnings = self.tunnel_warnings_en if is_en else self.tunnel_warnings_zh
        for w in warnings:
            parts.append("- " + w)
        return "\n".join(parts)

    @property
    def summary(self) -> str:
        return self.summary_for(self.lang)

    @property
    def details(self) -> str:
        return self.details_for(self.lang)

    @property
    def public_tunnel_adapters(self) -> tuple[str, ...]:
        return self.public_tunnel_nics

    @property
    def severity(self) -> str:
        return "warn" if (self.needs_attention or bool(self.tunnel_warnings_zh)) else "info"

    @property
    def can_elevate_windows(self) -> bool:
        if self.platform != "win32":
            return False
        fw_active = self.firewall_enabled_public or self.firewall_enabled_private
        missing_rule = (self.firewall_enabled_public and not self.port_allowed_public) or (
            self.firewall_enabled_private and not self.port_allowed_private
        )
        return fw_active and missing_rule


_TUNNEL_PROFILE_HINTS = (
    "tailscale",
    "zerotier",
    "wireguard",
    "wintun",
    "easytier",
    "softether",
    "openvpn",
    "tap-windows",
    "radmin",
    "hamachi",
    "netbird",
    "nebula",
    "headscale",
    "clash",
    "mihomo",
    "sing-box",
    "meta",
    "vpn",
    "tun",
    "wg",
)

_EASYTIER_NIC_RE = re.compile(r"^et(?:_[a-z0-9]+|\d+)$", re.IGNORECASE)
_BENCHMARK_PROXY_NET = ipaddress.IPv4Network("198.18.0.0/15")

_THIRD_PARTY_SECURITY_PROCS: tuple[tuple[str, str, str], ...] = (
    ("hipsdaemon", "火绒安全 (HipsDaemon)", "Huorong Security (HipsDaemon)"),
    ("360tray", "360 安全卫士", "360 Total Security"),
    ("zhudongfangyu", "360 主动防御", "360 Active Defense"),
    ("avp", "卡巴斯基安全软件", "Kaspersky Security"),
    ("egui", "ESET 安全软件", "ESET Security"),
)

_PROXY_TUN_PROCS = ("mihomo", "clash", "clash-meta", "sing-box", "v2ray", "xray", "flclash")


def _is_tunnel_name(name: str, description: str = "") -> bool:
    low_name = name.strip().lower()
    low_desc = description.strip().lower()
    if _EASYTIER_NIC_RE.match(low_name):
        return True
    combined = f"{low_name} {low_desc}".strip()
    if any(h in combined for h in _TUNNEL_PROFILE_HINTS):
        return True
    tokens = set(re.split(r"[^a-z0-9\u4e00-\u9fff]+", combined))
    return bool(tokens & {"tunnel", "tun", "tap", "wg"})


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


def parse_windows_firewall_profiles_enabled(output: str) -> dict[str, bool]:
    """Parse `Get-NetFirewallProfile` or `netsh advfirewall show allprofiles state` output.

    Returns a mapping of lowercase profile keys (`domain`, `private`, `public`) to bool.
    """
    states: dict[str, bool] = {}

    # Format 1: PowerShell `Name : Public` + `Enabled : False`
    cur_name = ""
    name_re = re.compile(r"^\s*Name\s*:\s*(Domain|Private|Public)\s*$", re.IGNORECASE)
    enabled_re = re.compile(r"^\s*Enabled\s*:\s*(True|False|1|0)\s*$", re.IGNORECASE)
    for line in output.splitlines():
        m_n = name_re.match(line)
        if m_n:
            cur_name = m_n.group(1).lower()
            continue
        m_e = enabled_re.match(line)
        if m_e and cur_name:
            states[cur_name] = m_e.group(1).lower() in ("true", "1")
            cur_name = ""
            continue

    if states:
        return states

    # Format 2: `netsh advfirewall show allprofiles state` (English & Chinese)
    cur_netsh = ""
    for line in output.splitlines():
        low = line.lower()
        if "domain profile" in low or "域配置文件" in line:
            cur_netsh = "domain"
            continue
        if "private profile" in low or "专用配置文件" in line:
            cur_netsh = "private"
            continue
        if "public profile" in low or "公用配置文件" in line:
            cur_netsh = "public"
            continue
        if cur_netsh and ("state" in low or "状态" in line):
            if "off" in low or "关闭" in line:
                states[cur_netsh] = False
                cur_netsh = ""
            elif "on" in low or "启用" in line:
                states[cur_netsh] = True
                cur_netsh = ""

    return states


def parse_windows_firewall_rules(output: str, port: int) -> tuple[bool, bool]:
    """Return `(allowed_public, allowed_private)` for enabled inbound Allow rules matching `port`."""
    allowed_public = False
    allowed_private = False
    target = str(int(port))

    blocks = re.split(r"\r?\n\s*\r?\n", output)
    for blk in blocks:
        if not blk.strip():
            continue
        low = blk.lower()
        is_enabled = ("enabled:" in low and "yes" in low) or ("已启用:" in blk and "是" in blk)
        is_in = ("direction:" in low and "in" in low) or ("方向:" in blk and "入站" in blk)
        is_allow = ("action:" in low and "allow" in low) or ("操作:" in blk and "允许" in blk)
        if not (is_enabled and is_in and is_allow):
            continue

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


def detect_tunnel_and_security_hints(
    interfaces: list[NetworkInterface] | None = None,
    process_names: list[str] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Return `(detected_tunnel_nics, warnings_zh, warnings_en)` purely from read-only inputs."""
    ifaces = interfaces or []
    procs_low = {p.strip().lower().removesuffix(".exe") for p in (process_names or []) if p and p.strip()}

    tunnel_nics: list[str] = []
    has_easytier = False
    has_proxy_tun = False

    for iface in ifaces:
        if iface.category in ("loopback", "link_local"):
            continue
        is_tun = _is_tunnel_name(iface.name, iface.description)
        is_proxy_ip = False
        if iface.family != "ipv6":
            try:
                is_proxy_ip = ipaddress.IPv4Address(iface.ip) in _BENCHMARK_PROXY_NET
            except ipaddress.AddressValueError:
                pass
        if is_tun or is_proxy_ip:
            label = f"{iface.name} ({iface.ip})"
            if label not in tunnel_nics:
                tunnel_nics.append(label)
        low_comb = f"{iface.name} {iface.description}".lower()
        if _EASYTIER_NIC_RE.match(iface.name.strip()) or "easytier" in low_comb:
            has_easytier = True
        if is_proxy_ip or any(k in low_comb for k in ("clash", "mihomo", "meta tunnel", "sing-box")):
            has_proxy_tun = True

    if any("easytier" in p for p in procs_low):
        has_easytier = True
    if any(any(k in p for k in _PROXY_TUN_PROCS) for p in procs_low):
        has_proxy_tun = True

    warnings_zh: list[str] = []
    warnings_en: list[str] = []

    if has_easytier:
        warnings_zh.append(
            "检测到 EasyTier 虚拟组网：若能 Ping 通但直连超时，可能是 EasyTier 开启了 KCP/QUIC 代理冲突；"
            "FrameVCam 会自动尝试同端口 UDP-TLS 回退，也建议在 EasyTier 中关闭 KCP/QUIC 代理或开启 smoltcp 用户态栈。"
        )
        warnings_en.append(
            "EasyTier mesh tunnel detected: if ping succeeds while TCP times out, EasyTier's KCP/QUIC TCP proxy "
            "may be blackholing TCP; FrameVCam automatically falls back to UDP-TLS on the same port, or disable "
            "KCP/QUIC proxy / enable use_smoltcp in EasyTier."
        )

    if has_proxy_tun:
        warnings_zh.append(
            "检测到代理软件 TUN 虚拟网卡（Clash/Mihomo/sing-box 等）：请确保已排除虚拟组网与局域网网段，避免劫持连接流量。"
        )
        warnings_en.append(
            "Coexisting proxy TUN adapter detected (Clash/Mihomo/sing-box): ensure virtual-LAN and private CIDRs "
            "are excluded from TUN routing."
        )

    found_sec_zh: list[str] = []
    found_sec_en: list[str] = []
    for proc_key, label_zh, label_en in _THIRD_PARTY_SECURITY_PROCS:
        if any(proc_key in p for p in procs_low):
            found_sec_zh.append(label_zh)
            found_sec_en.append(label_en)
    if found_sec_zh:
        warnings_zh.append(
            f"检测到第三方安全/过滤软件（{'、'.join(found_sec_zh)}）：即使系统自带 Windows 防火墙已关闭，"
            "仍可能拦截入站端口或虚拟网卡驱动，建议将 FrameVCam 与隧道客户端加入信任列表。"
        )
        warnings_en.append(
            f"Third-party security software detected ({', '.join(found_sec_en)}): inbound ports or virtual tunnel "
            "traffic may still be filtered even when Windows Firewall is disabled; trust FrameVCam and your tunnel app."
        )

    return tuple(tunnel_nics[:6]), tuple(warnings_zh), tuple(warnings_en)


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
    *,
    firewall_profiles_enabled: dict[str, bool] | None = None,
    process_names: list[str] | None = None,
    lang: str = "zh",
) -> FirewallDiagnostic:
    """Pure diagnostic evaluator from parsed Windows network profiles, firewall state, and tunnel hints."""
    virtual_names = {
        iface.name.lower()
        for iface in (interfaces or [])
        if (iface.is_virtual and iface.category == "virtual") or _is_tunnel_name(iface.name, iface.description)
    }
    public_tunnels: list[str] = []
    for prof in profiles:
        if prof.network_category.lower() != "public":
            continue
        low_alias = prof.interface_alias.lower()
        if low_alias in virtual_names or _is_tunnel_name(prof.interface_alias):
            public_tunnels.append(prof.interface_alias)

    fw_pub_on = True if firewall_profiles_enabled is None else bool(firewall_profiles_enabled.get("public", True))
    fw_priv_on = True if firewall_profiles_enabled is None else bool(firewall_profiles_enabled.get("private", True))

    detected_tunnels, warnings_zh, warnings_en = detect_tunnel_and_security_hints(
        interfaces=interfaces,
        process_names=process_names,
    )

    has_pub_tunnel = len(public_tunnels) > 0
    pub_blocked = fw_pub_on and has_pub_tunnel and not allowed_public
    both_missing_while_enabled = (fw_pub_on or fw_priv_on) and (not allowed_private and not allowed_public)
    needs_attention = pub_blocked or both_missing_while_enabled
    fix_cmd = build_windows_netsh_allow_command(port)

    if not fw_pub_on and not fw_priv_on:
        summary_zh = (
            f"Windows 自带防火墙（专用与公用）当前已关闭，不会阻断端口 {port}。"
            "若隧道仍无法连接，请重点排查下方第三方安全软件、代理 TUN 路由或隧道透明代理设置。"
        )
        summary_en = (
            f"Windows Defender Firewall (Private & Public) is currently disabled and is not blocking port {port}. "
            "If tunnel connections still fail, inspect third-party firewalls, proxy TUN routes, or tunnel TCP proxies below."
        )
    elif pub_blocked:
        nics_str = ", ".join(public_tunnels[:3])
        summary_zh = (
            f"检测到虚拟/隧道网卡 ({nics_str}) 处于 Windows「公用网络」配置文件，"
            f"且端口 {port} 未放行公用入站，可能导致 Tailscale/ZeroTier/WireGuard/EasyTier 等隧道 IP 连接超时。"
        )
        summary_en = (
            f"Detected virtual/tunnel NIC ({nics_str}) on Windows Public profile without an "
            f"inbound Public rule for port {port}; remote tunnel connections may time out."
        )
    elif both_missing_while_enabled:
        summary_zh = (
            f"未检测到端口 {port} 的专用/公用入站放行规则。若手机通过局域网、隧道或公网 IP 连接超时，请放行该端口。"
        )
        summary_en = (
            f"No dedicated inbound firewall allow rule found for port {port}. "
            f"Allow port {port} if LAN, tunnel, or public IP connections time out."
        )
    elif (allowed_public or not fw_pub_on) and (allowed_private or not fw_priv_on):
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
        firewall_enabled_public=fw_pub_on,
        firewall_enabled_private=fw_priv_on,
        detected_tunnel_nics=detected_tunnels,
        tunnel_warnings_zh=warnings_zh,
        tunnel_warnings_en=warnings_en,
        lang=lang,
    )


def _list_running_process_names_win32() -> list[str]:
    if sys.platform != "win32":
        return []
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            timeout=2.5,
            creationflags=creationflags,
        )
        if proc.returncode != 0:
            return []
        from vcam_desktop.net.discovery import _decode_windows_oem

        text = _decode_windows_oem(proc.stdout)
        names: list[str] = []
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith('"'):
                continue
            first = line.split('","', 1)[0].strip('"').strip()
            if first:
                names.append(first)
        return names
    except Exception:
        return []


def diagnose_firewall(
    port: int,
    interfaces: list[NetworkInterface] | None = None,
    *,
    lang: str = "zh",
) -> FirewallDiagnostic:
    """Run fast, read-only OS firewall, tunnel-profile, and proxy-conflict inspection (never triggers UAC)."""
    p = int(port)
    ifaces = interfaces if interfaces is not None else get_network_interfaces()

    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        profiles: list[WindowsNetProfile] = []
        fw_enabled_map: dict[str, bool] | None = None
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
            proc_state = subprocess.run(
                ["netsh", "advfirewall", "show", "allprofiles", "state"],
                capture_output=True,
                timeout=3.0,
                creationflags=creationflags,
            )
            if proc_state.returncode == 0:
                from vcam_desktop.net.discovery import _decode_windows_oem

                parsed_states = parse_windows_firewall_profiles_enabled(_decode_windows_oem(proc_state.stdout))
                if parsed_states:
                    fw_enabled_map = parsed_states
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

        proc_names = _list_running_process_names_win32()
        return evaluate_windows_firewall_state(
            port=p,
            profiles=profiles,
            allowed_public=allowed_public,
            allowed_private=allowed_private,
            interfaces=ifaces,
            firewall_profiles_enabled=fw_enabled_map,
            process_names=proc_names,
            lang=lang,
        )

    detected_tunnels, warnings_zh, warnings_en = detect_tunnel_and_security_hints(interfaces=ifaces)
    if sys.platform == "darwin":
        return FirewallDiagnostic(
            platform="darwin",
            port=p,
            needs_attention=False,
            summary_zh=f"macOS 若开启应用防火墙，请在「系统设置 -> 网络 -> 防火墙」中允许 FrameVCam 接收传入连接（端口 {p}）。",
            summary_en=f"If macOS Application Firewall is enabled, allow incoming connections for FrameVCam (port {p}).",
            fix_command="sudo /usr/libexec/ApplicationFirewall/socketfilterfw --getglobalstate",
            detected_tunnel_nics=detected_tunnels,
            tunnel_warnings_zh=warnings_zh,
            tunnel_warnings_en=warnings_en,
            lang=lang,
        )

    return FirewallDiagnostic(
        platform=sys.platform,
        port=p,
        needs_attention=False,
        summary_zh=f"Linux 若启用 ufw / firewalld，请确保放行端口 {p}/tcp 与 {p}/udp（含虚拟隧道接口）。",
        summary_en=f"On Linux with ufw/firewalld enabled, allow {p}/tcp and {p}/udp including tunnel interfaces.",
        fix_command=f"sudo ufw allow {p}/tcp && sudo ufw allow {p}/udp",
        detected_tunnel_nics=detected_tunnels,
        tunnel_warnings_zh=warnings_zh,
        tunnel_warnings_en=warnings_en,
        lang=lang,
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
