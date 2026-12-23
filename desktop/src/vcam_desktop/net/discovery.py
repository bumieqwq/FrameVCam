"""Cross-platform local LAN IPv4 & network adapter discovery (Windows & macOS 12.7)."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import locale
import re
import socket
import subprocess
import sys


@dataclass(frozen=True, slots=True)
class NetworkInterface:
    name: str
    ip: str
    is_virtual: bool = False

    @property
    def display_label(self) -> str:
        prefix = "[虚拟/VPN] " if self.is_virtual else ""
        return f"{prefix}{self.name} ({self.ip})"


_VIRTUAL_NAME_KEYWORDS = (
    "vmware",
    "vmnet",
    "virtualbox",
    "vbox",
    "wsl",
    "hyper-v",
    "vethernet",
    "docker",
    "clash",
    "mihomo",
    "meta",
    "tun",
    "tap",
    "wireguard",
    "zerotier",
    "tailscale",
    "vpn",
    "utun",
    "bridge",
    "awdl",
    "llw",
    "loopback",
    "bluetooth",
    "蓝牙",
)

_PHYSICAL_NAME_KEYWORDS = (
    "wlan",
    "wi-fi",
    "wifi",
    "en0",
    "无线局域网",
)

_VIRTUAL_IP_PREFIXES = (
    "198.18.",
    "198.19.",
    "100.64.",
)


def _is_virtual_adapter(name: str, ip: str) -> bool:
    low = name.lower()
    if any(k in low for k in _VIRTUAL_NAME_KEYWORDS):
        return True
    if any(k in low for k in _PHYSICAL_NAME_KEYWORDS):
        return False
    if ip.startswith(_VIRTUAL_IP_PREFIXES):
        return True
    return False


def _iface_sort_key(iface: NetworkInterface) -> tuple[int, int, str]:
    low = iface.name.lower()
    is_wifi_or_lan = any(k in low for k in ("wlan", "wi-fi", "wifi", "en0", "ethernet", "以太网"))
    virt_rank = 1 if iface.is_virtual else 0
    if not iface.is_virtual and is_wifi_or_lan:
        name_rank = 0
    elif not iface.is_virtual:
        name_rank = 1
    else:
        name_rank = 2

    if iface.ip.startswith("192.168."):
        ip_rank = 0
    elif iface.ip.startswith("10."):
        ip_rank = 1
    else:
        ip_rank = 2
    return (virt_rank, name_rank * 10 + ip_rank, iface.ip)


def parse_windows_ipconfig(output: str) -> list[NetworkInterface]:
    """Parse Chinese or English Windows `ipconfig` output into NetworkInterface entries."""
    results: list[NetworkInterface] = []
    current_adapter = ""

    # Section headers start at column 0 and end with ':' (e.g. "无线局域网适配器 WLAN:")
    header_re = re.compile(r"^([^\s].+?):\s*$")
    ipv4_re = re.compile(r"IPv4[^:]*:\s*([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)")

    for line in output.splitlines():
        m_hdr = header_re.match(line)
        if m_hdr and not line.startswith(" "):
            raw_name = m_hdr.group(1).strip()
            # Clean verbose Chinese/English adapter prefixes for concise dropdown display
            for prefix in (
                "无线局域网适配器 ",
                "以太网适配器 ",
                "未知适配器 ",
                "隧道适配器 ",
                "Wireless LAN adapter ",
                "Ethernet adapter ",
                "Unknown adapter ",
                "Tunnel adapter ",
            ):
                if raw_name.startswith(prefix):
                    raw_name = raw_name[len(prefix) :].strip()
                    break
            current_adapter = raw_name
            continue

        m_ip = ipv4_re.search(line)
        if m_ip:
            ip = m_ip.group(1).strip()
            if ip.startswith(("127.", "169.254.")):
                continue
            try:
                ipaddress.IPv4Address(ip)
            except ipaddress.AddressValueError:
                continue
            name = current_adapter or "网卡"
            results.append(NetworkInterface(name=name, ip=ip, is_virtual=_is_virtual_adapter(name, ip)))

    return results


def parse_macos_ifconfig(output: str) -> list[NetworkInterface]:
    """Parse macOS `ifconfig` output into NetworkInterface entries."""
    results: list[NetworkInterface] = []
    current_iface = ""
    iface_re = re.compile(r"^([a-zA-Z0-9_]+):\s+flags=")
    inet_re = re.compile(r"^\s+inet\s+([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)\s+")

    for line in output.splitlines():
        m_if = iface_re.match(line)
        if m_if:
            current_iface = m_if.group(1)
            continue
        m_ip = inet_re.match(line)
        if m_ip and current_iface:
            ip = m_ip.group(1)
            if ip.startswith(("127.", "169.254.")):
                continue
            label = "Wi-Fi (en0)" if current_iface == "en0" else current_iface
            results.append(
                NetworkInterface(
                    name=label,
                    ip=ip,
                    is_virtual=_is_virtual_adapter(current_iface, ip),
                )
            )
    return results


def _probe_os_interfaces() -> list[NetworkInterface]:
    try:
        if sys.platform == "win32":
            proc = subprocess.run(
                ["ipconfig"],
                capture_output=True,
                timeout=3.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                text = proc.stdout.decode("utf-8")
            except UnicodeDecodeError:
                text = proc.stdout.decode("gbk", errors="replace")
            return parse_windows_ipconfig(text)
        if sys.platform == "darwin":
            proc = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=3.0)
            return parse_macos_ifconfig(proc.stdout)
    except Exception:
        pass
    return []


def _fallback_socket_ips() -> list[NetworkInterface]:
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM):
            ip = str(info[4][0])
            if not ip.startswith(("127.", "169.254.")):
                ips.add(ip)
    except OSError:
        pass
    return [
        NetworkInterface(name="本地网卡", ip=ip, is_virtual=_is_virtual_adapter("", ip))
        for ip in ips
    ]


def get_network_interfaces() -> list[NetworkInterface]:
    """Return deduplicated local IPv4 network interfaces with human-readable adapter names."""
    found = _probe_os_interfaces()
    if not found:
        found = _fallback_socket_ips()

    seen: set[str] = set()
    unique: list[NetworkInterface] = []
    for iface in sorted(found, key=_iface_sort_key):
        if iface.ip not in seen:
            seen.add(iface.ip)
            unique.append(iface)

    if not unique:
        unique.append(NetworkInterface(name="本机回环", ip="127.0.0.1", is_virtual=True))
    return unique


def get_lan_ips() -> list[str]:
    """Convenience wrapper returning sorted IP strings."""
    return [iface.ip for iface in get_network_interfaces()]
