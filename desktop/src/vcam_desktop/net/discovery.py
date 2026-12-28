"""Cross-platform local LAN IPv4 & network adapter discovery (Windows & macOS 12.7+).

Uses a zero-extra-dependency multi-source union pipeline:
1. Windows primary: Win32 `iphlpapi.GetAdaptersAddresses` via stdlib `ctypes`
   (UTF-16 FriendlyName + Description, OperStatus, IfType, default gateways, all unicast IPv4s).
2. Cross-platform native: `PySide6.QtNetwork.QNetworkInterface` (wraps `getifaddrs` on macOS/Linux
   and complements Win32 on Windows).
3. Fallback & union supplement: upgraded `ipconfig`/`ifconfig` parser + `socket.getaddrinfo()`.

Active interfaces are classified into 4 clear priority tiers so physical LAN/Wi-Fi and routable
external bridges always appear first, while host-only virtual/VPN, active link-local (169.254.x.x),
and loopback/USB (127.0.0.1) remain selectable without being silently dropped.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import ipaddress
import re
import socket
import subprocess
import sys


@dataclass(frozen=True, slots=True)
class NetworkInterface:
    name: str
    ip: str
    is_virtual: bool = False
    category: str = ""
    has_gateway: bool = False
    description: str = ""
    family: str = ""

    def __post_init__(self) -> None:
        if not self.family:
            object.__setattr__(self, "family", "ipv6" if ":" in self.ip else "ipv4")
        if not self.category:
            if self.ip.startswith("127.") or self.ip == "::1":
                object.__setattr__(self, "category", "loopback")
            elif self.ip.startswith("169.254.") or self.ip.lower().startswith("fe80:"):
                object.__setattr__(self, "category", "link_local")
            elif self.is_virtual:
                object.__setattr__(self, "category", "virtual")
            else:
                object.__setattr__(self, "category", "physical")

    def format_label(self, lang: str = "zh") -> str:
        is_en = str(lang).lower().startswith("en")
        if self.category == "loopback":
            prefix = "[USB/Local] " if is_en else "[USB/回环] "
            display_name = (
                "Loopback"
                if (is_en and self.name in ("本机回环", "Loopback", "Loopback Pseudo-Interface 1"))
                else ("本机回环" if (not is_en and self.name in ("Loopback", "Loopback Pseudo-Interface 1")) else self.name)
            )
            return f"{prefix}{display_name} ({self.ip})"
        if self.category == "link_local":
            prefix = "[Link-Local] " if is_en else "[链路本地] "
            return f"{prefix}{self.name} ({self.ip})"
        if self.is_virtual or self.category == "virtual":
            prefix = "[Virtual/VPN] " if is_en else "[虚拟/VPN] "
            return f"{prefix}{self.name} ({self.ip})"
        return f"{self.name} ({self.ip})"

    @property
    def display_label(self) -> str:
        return self.format_label("zh")


_STRONG_VIRTUAL_KEYWORDS = (
    "vmware",
    "vmnet",
    "virtualbox",
    "vbox",
    "wsl",
    "docker",
    "podman",
    "virbr",
    "waydroid",
    "lxcbr",
    "incusbr",
    "cni",
    "flannel",
    "cilium",
    "clash",
    "mihomo",
    "meta tunnel",
    "sing-box",
    "v2ray",
    "xray",
    "wintun",
    "tap-windows",
    "openvpn",
    "wireguard",
    "zerotier",
    "tailscale",
    "easytier",
    "softether",
    "radmin",
    "hamachi",
    "netbird",
    "nebula",
    "headscale",
    "cpolar",
    "frp",
    "vpn",
    "utun",
    "tun0",
    "tun1",
    "awdl",
    "llw",
    "loopback",
    "bluetooth",
    "蓝牙",
    "teredo",
    "isatap",
    "default switch",
    "npcap",
)

_BRIDGE_VIRTUAL_KEYWORDS = (
    "vethernet",
    "hyper-v",
    "bridge",
    "网桥",
    "multiplexor",
    "br-",
)

_PHYSICAL_NAME_KEYWORDS = (
    "wlan",
    "wi-fi",
    "wifi",
    "en0",
    "wlp",
    "wlo",
    "enp",
    "ens",
    "eno",
    "eth",
    "无线局域网",
    "ethernet",
    "以太网",
)

_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
_BENCHMARK_NET = ipaddress.IPv4Network("198.18.0.0/15")
_RFC1918_172 = ipaddress.IPv4Network("172.16.0.0/12")
_TAILSCALE_IPV6_NET = ipaddress.IPv6Network("fd7a:115c:a1e0::/48")
_ULA_IPV6_NET = ipaddress.IPv6Network("fc00::/7")


def _normalize_ipv6(raw: str) -> str | None:
    """Return compressed routable IPv6 string (Global or ULA), or None for link-local/loopback/invalid."""
    cleaned = raw.strip().split("%", 1)[0]
    if not cleaned or ":" not in cleaned:
        return None
    try:
        addr = ipaddress.IPv6Address(cleaned)
    except ipaddress.AddressValueError:
        return None
    if addr.is_loopback or addr.is_unspecified or addr.is_link_local or addr.is_multicast:
        return None
    if addr.ipv4_mapped is not None:
        return None
    # Keep Global Unicast and Unique Local (ULA — Tailscale / ZeroTier / WireGuard IPv6 tunnels)
    if addr.is_global or (addr in _ULA_IPV6_NET):
        return addr.compressed
    return None


def _is_vpn_ip(ip: str) -> bool:
    if ":" in ip:
        try:
            addr6 = ipaddress.IPv6Address(ip.split("%", 1)[0])
        except ipaddress.AddressValueError:
            return False
        return addr6 in _TAILSCALE_IPV6_NET
    try:
        addr = ipaddress.IPv4Address(ip)
    except ipaddress.AddressValueError:
        return False
    return (addr in _BENCHMARK_NET) or (addr in _CGNAT_NET)


def _classify_adapter(
    name: str,
    ip: str,
    *,
    description: str = "",
    has_gateway: bool = False,
    is_loopback: bool = False,
    is_tunnel_or_p2p: bool = False,
) -> tuple[str, bool]:
    """Return `(category, is_virtual)` for a discovered IPv4/IPv6 interface."""
    if is_loopback or ip.startswith("127.") or ip == "::1":
        return ("loopback", True)
    if ip.startswith("169.254.") or ip.lower().startswith("fe80:"):
        return ("link_local", True)

    low_name = name.lower()
    low_desc = description.lower()
    combined = f"{low_name} {low_desc}".strip()

    if is_tunnel_or_p2p or _is_vpn_ip(ip):
        return ("virtual", True)

    if any(k in combined for k in _STRONG_VIRTUAL_KEYWORDS):
        return ("virtual", True)

    if low_name.startswith("veth") and not low_name.startswith("vethernet"):
        return ("virtual", True)

    # EasyTier default Windows/Linux TUN adapter names (e.g., "et0", "et_11_xxxx")
    if re.match(r"^et(?:_[a-z0-9]+|\d+)$", low_name):
        return ("virtual", True)

    # Exact token match for short virtual tokens ("meta", "tun", "tap", "tunnel") to avoid false positives
    tokens = set(re.split(r"[^a-z0-9\u4e00-\u9fff]+", combined))
    if tokens & {"meta", "tun", "tap", "wg", "ppp", "tunnel"}:
        return ("virtual", True)

    # Hyper-V external switches / OS bridges WITH a real default gateway route external LAN traffic
    if any(k in combined for k in _BRIDGE_VIRTUAL_KEYWORDS):
        if has_gateway:
            return ("physical", False)
        return ("virtual", True)

    if any(k in low_name for k in _PHYSICAL_NAME_KEYWORDS):
        return ("physical", False)

    return ("physical", False)


def _is_virtual_adapter(name: str, ip: str, *, description: str = "", has_gateway: bool = False) -> bool:
    _, is_virt = _classify_adapter(name, ip, description=description, has_gateway=has_gateway)
    return is_virt


def _ip_subnet_rank(ip: str) -> int:
    if ip.startswith("192.168."):
        return 0
    if ip.startswith("10."):
        return 1
    try:
        addr = ipaddress.IPv4Address(ip)
        if addr in _RFC1918_172:
            return 2
        if addr in _CGNAT_NET:
            return 3
    except ipaddress.AddressValueError:
        pass
    return 4


def _iface_sort_key(iface: NetworkInterface) -> tuple[int, int, int, int, int, str]:
    cat_rank = {
        "physical": 0,
        "virtual": 1,
        "link_local": 2,
        "loopback": 3,
    }.get(iface.category, 1 if iface.is_virtual else 0)

    family_rank = 0 if iface.family != "ipv6" else 1
    low = iface.name.lower()
    is_wifi_or_lan = any(k in low for k in _PHYSICAL_NAME_KEYWORDS)
    gw_rank = 0 if iface.has_gateway else 1
    if cat_rank == 0:
        name_rank = 0 if is_wifi_or_lan else 1
    else:
        name_rank = 2
    return (cat_rank, family_rank, gw_rank, name_rank, _ip_subnet_rank(iface.ip), iface.ip)


def _decode_windows_oem(raw: bytes) -> str:
    """Decode Windows console command output using active OEM codepage before UTF-8/GBK fallbacks."""
    encodings: list[str] = []
    if sys.platform == "win32":
        try:
            oem_cp = int(ctypes.windll.kernel32.GetOEMCP())
            if oem_cp > 0:
                encodings.append(f"cp{oem_cp}")
        except Exception:
            pass
    for enc in ("utf-8", "mbcs", "gbk"):
        if enc not in encodings:
            encodings.append(enc)
    for enc in encodings:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def parse_windows_ipconfig(output: str, *, include_link_local: bool = False) -> list[NetworkInterface]:
    """Parse Chinese, English, or localized Windows `ipconfig` output into NetworkInterface entries."""
    results: list[NetworkInterface] = []
    current_adapter = ""
    section_ips: list[str] = []
    section_has_gw = False
    section_disconnected = False

    # Section headers start at column 0 and end with ':' (e.g. "无线局域网适配器 WLAN:")
    header_re = re.compile(r"^([^\s].+?):\s*$")
    ipv4_re = re.compile(
        r"(?:IPv4|IP[\s-]*Address|IP-Adresse|Adresse\s+IP)[^:]*:\s*([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)",
        re.IGNORECASE,
    )
    gw_re = re.compile(
        r"(?:Default\s+Gateway|默认网关|Standardgateway|Passerelle)[^:]*:\s*([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)",
        re.IGNORECASE,
    )
    disconnected_re = re.compile(r"(?:Media\s+disconnected|媒体已断开连接)", re.IGNORECASE)

    prefixes = (
        "无线局域网适配器 ",
        "以太网适配器 ",
        "未知适配器 ",
        "隧道适配器 ",
        "移动宽带适配器 ",
        "PPP 适配器 ",
        "拨号适配器 ",
        "Wireless LAN adapter ",
        "Ethernet adapter ",
        "Unknown adapter ",
        "Tunnel adapter ",
        "Mobile Broadband adapter ",
        "PPP adapter ",
        "Dial-up adapter ",
    )

    def _flush_section() -> None:
        if not current_adapter or not section_ips or section_disconnected:
            return
        for ip in section_ips:
            if ip.startswith("127."):
                continue
            if ip.startswith("169.254.") and not include_link_local:
                continue
            cat, is_virt = _classify_adapter(current_adapter, ip, has_gateway=section_has_gw)
            results.append(
                NetworkInterface(
                    name=current_adapter,
                    ip=ip,
                    is_virtual=is_virt,
                    category=cat,
                    has_gateway=section_has_gw,
                )
            )

    for line in output.splitlines():
        m_hdr = header_re.match(line)
        if m_hdr and not line.startswith(" "):
            _flush_section()
            raw_name = m_hdr.group(1).strip()
            for prefix in prefixes:
                if raw_name.startswith(prefix):
                    raw_name = raw_name[len(prefix) :].strip()
                    break
            current_adapter = raw_name
            section_ips = []
            section_has_gw = False
            section_disconnected = False
            continue

        if disconnected_re.search(line):
            section_disconnected = True
            continue

        m_gw = gw_re.search(line)
        if m_gw:
            try:
                gw_addr = ipaddress.IPv4Address(m_gw.group(1).strip())
                if not gw_addr.is_unspecified:
                    section_has_gw = True
            except ipaddress.AddressValueError:
                pass
            continue

        m_ip = ipv4_re.search(line)
        if m_ip:
            ip = m_ip.group(1).strip()
            try:
                ipaddress.IPv4Address(ip)
            except ipaddress.AddressValueError:
                continue
            section_ips.append(ip)

    _flush_section()
    return results


def parse_macos_ifconfig(
    output: str,
    *,
    include_link_local: bool = False,
    include_ipv6: bool = True,
) -> list[NetworkInterface]:
    """Parse macOS / BSD `ifconfig` output into NetworkInterface entries (IPv4 + routable IPv6)."""
    results: list[NetworkInterface] = []
    current_iface = ""
    current_is_up = True
    current_is_p2p = False
    iface_re = re.compile(r"^([a-zA-Z0-9_.:-]+):\s+flags=[0-9a-fA-Fx]+<([^>]*)>")
    inet_re = re.compile(r"^\s+inet\s+([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)\b")
    inet6_re = re.compile(r"^\s+inet6\s+([0-9a-fA-F:]+)(?:%[^\s]+)?\b")

    for line in output.splitlines():
        m_if = iface_re.match(line)
        if m_if:
            current_iface = m_if.group(1)
            flag_tokens = {t.strip().upper() for t in m_if.group(2).split(",")}
            current_is_up = ("UP" in flag_tokens) and ("RUNNING" in flag_tokens)
            current_is_p2p = "POINTOPOINT" in flag_tokens
            continue
        if not current_iface or not current_is_up:
            continue
        m_ip = inet_re.match(line)
        if m_ip:
            ip = m_ip.group(1)
            if ip.startswith("127."):
                continue
            if ip.startswith("169.254.") and not include_link_local:
                continue
            try:
                ipaddress.IPv4Address(ip)
            except ipaddress.AddressValueError:
                continue
            label = "Wi-Fi (en0)" if current_iface == "en0" else current_iface
            cat, is_virt = _classify_adapter(
                current_iface,
                ip,
                is_tunnel_or_p2p=current_is_p2p,
            )
            results.append(
                NetworkInterface(
                    name=label,
                    ip=ip,
                    is_virtual=is_virt,
                    category=cat,
                )
            )
            continue
        if include_ipv6:
            m_ip6 = inet6_re.match(line)
            if m_ip6:
                ip6 = _normalize_ipv6(m_ip6.group(1))
                if ip6 is None:
                    continue
                label = "Wi-Fi (en0)" if current_iface == "en0" else current_iface
                cat, is_virt = _classify_adapter(
                    current_iface,
                    ip6,
                    is_tunnel_or_p2p=current_is_p2p,
                )
                results.append(
                    NetworkInterface(
                        name=label,
                        ip=ip6,
                        is_virtual=is_virt,
                        category=cat,
                        family="ipv6",
                    )
                )
    return results


def parse_linux_ip_route_default_ifaces(route_output: str) -> set[str]:
    """Extract interface names carrying an IPv4 default route from `ip -4 route show default`."""
    devs: set[str] = set()
    for line in route_output.splitlines():
        s = line.strip()
        if not s.startswith("default "):
            continue
        m = re.search(r"\bdev\s+([^\s]+)", s)
        if m:
            devs.add(m.group(1).strip())
    return devs


def parse_linux_ip_addr(
    addr_output: str,
    *,
    route_output: str = "",
    include_link_local: bool = False,
    include_ipv6: bool = True,
) -> list[NetworkInterface]:
    """Parse Linux `ip -o addr show up` (IPv4 & routable IPv6) + optional default routes."""
    gw_ifaces = parse_linux_ip_route_default_ifaces(route_output)
    results: list[NetworkInterface] = []
    line4_re = re.compile(r"^\d+:\s+([^\s:@]+)(?:@[^\s]+)?\s+inet\s+([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)/\d+")
    line6_re = re.compile(r"^\d+:\s+([^\s:@]+)(?:@[^\s]+)?\s+inet6\s+([0-9a-fA-F:]+)/\d+")
    for raw in addr_output.splitlines():
        s = raw.strip()
        m4 = line4_re.match(s)
        if m4:
            iface_name = m4.group(1).strip()
            ip = m4.group(2).strip()
            try:
                ipaddress.IPv4Address(ip)
            except ipaddress.AddressValueError:
                continue
            if ip.startswith("127.") or iface_name == "lo":
                continue
            if ip.startswith("169.254.") and not include_link_local:
                continue
            has_gw = iface_name in gw_ifaces
            is_p2p = " peer " in raw
            cat, is_virt = _classify_adapter(
                iface_name,
                ip,
                has_gateway=has_gw,
                is_tunnel_or_p2p=is_p2p,
            )
            results.append(
                NetworkInterface(
                    name=iface_name,
                    ip=ip,
                    is_virtual=is_virt,
                    category=cat,
                    has_gateway=has_gw,
                )
            )
            continue
        if include_ipv6:
            m6 = line6_re.match(s)
            if m6:
                iface_name = m6.group(1).strip()
                if iface_name == "lo":
                    continue
                ip6 = _normalize_ipv6(m6.group(2))
                if ip6 is None:
                    continue
                has_gw = iface_name in gw_ifaces
                is_p2p = " peer " in raw
                cat, is_virt = _classify_adapter(
                    iface_name,
                    ip6,
                    has_gateway=has_gw,
                    is_tunnel_or_p2p=is_p2p,
                )
                results.append(
                    NetworkInterface(
                        name=iface_name,
                        ip=ip6,
                        is_virtual=is_virt,
                        category=cat,
                        has_gateway=has_gw,
                        family="ipv6",
                    )
                )
    return results


def _probe_windows_native_adapters() -> list[NetworkInterface]:
    """Enumerate all active IPv4 & routable IPv6 unicast addresses via Win32 GetAdaptersAddresses."""
    if sys.platform != "win32":
        return []

    import ctypes.wintypes as wt

    af_unspec = 0
    af_inet = 2
    af_inet6 = int(socket.AF_INET6)
    gaa_flags = 0x0002 | 0x0004 | 0x0008 | 0x0080  # SKIP_ANYCAST|MULTICAST|DNS | INCLUDE_GATEWAYS
    err_buffer_overflow = 111
    if_oper_status_up = 1
    if_type_loopback = 24
    if_type_tunnel = 131
    if_type_ppp = 23

    class _SockAddrIn(ctypes.Structure):
        _fields_ = [
            ("sin_family", ctypes.c_ushort),
            ("sin_port", ctypes.c_ushort),
            ("sin_addr", ctypes.c_ubyte * 4),
            ("sin_zero", ctypes.c_char * 8),
        ]

    class _SockAddrIn6(ctypes.Structure):
        _fields_ = [
            ("sin6_family", ctypes.c_ushort),
            ("sin6_port", ctypes.c_ushort),
            ("sin6_flowinfo", ctypes.c_uint32),
            ("sin6_addr", ctypes.c_ubyte * 16),
            ("sin6_scope_id", ctypes.c_uint32),
        ]

    class _SocketAddress(ctypes.Structure):
        _fields_ = [
            ("lpSockaddr", ctypes.c_void_p),
            ("iSockaddrLength", ctypes.c_int),
        ]

    class _IpAdapterUnicast(ctypes.Structure):
        pass

    _IpAdapterUnicast._fields_ = [
        ("Length", wt.ULONG),
        ("Flags", wt.DWORD),
        ("Next", ctypes.POINTER(_IpAdapterUnicast)),
        ("Address", _SocketAddress),
        ("PrefixOrigin", ctypes.c_int),
        ("SuffixOrigin", ctypes.c_int),
        ("DadState", ctypes.c_int),
        ("ValidLifetime", wt.ULONG),
        ("PreferredLifetime", wt.ULONG),
        ("LeaseLifetime", wt.ULONG),
        ("OnLinkPrefixLength", ctypes.c_ubyte),
    ]

    class _IpAdapterGateway(ctypes.Structure):
        pass

    _IpAdapterGateway._fields_ = [
        ("Length", wt.ULONG),
        ("Reserved", wt.DWORD),
        ("Next", ctypes.POINTER(_IpAdapterGateway)),
        ("Address", _SocketAddress),
    ]

    class _IpAdapterAddresses(ctypes.Structure):
        pass

    _IpAdapterAddresses._fields_ = [
        ("Length", wt.ULONG),
        ("IfIndex", wt.DWORD),
        ("Next", ctypes.POINTER(_IpAdapterAddresses)),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.POINTER(_IpAdapterUnicast)),
        ("FirstAnycastAddress", ctypes.c_void_p),
        ("FirstMulticastAddress", ctypes.c_void_p),
        ("FirstDnsServerAddress", ctypes.c_void_p),
        ("DnsSuffix", wt.LPWSTR),
        ("Description", wt.LPWSTR),
        ("FriendlyName", wt.LPWSTR),
        ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", wt.DWORD),
        ("Flags", wt.DWORD),
        ("Mtu", wt.DWORD),
        ("IfType", wt.DWORD),
        ("OperStatus", ctypes.c_int),
        ("Ipv6IfIndex", wt.DWORD),
        ("ZoneIndices", wt.DWORD * 16),
        ("FirstPrefix", ctypes.c_void_p),
        ("TransmitLinkSpeed", ctypes.c_uint64),
        ("ReceiveLinkSpeed", ctypes.c_uint64),
        ("FirstWinsServerAddress", ctypes.c_void_p),
        ("FirstGatewayAddress", ctypes.POINTER(_IpAdapterGateway)),
    ]

    try:
        iphlpapi = ctypes.windll.iphlpapi
        buf_len = wt.ULONG(16384)
        buf = None
        for _ in range(4):
            buf = ctypes.create_string_buffer(buf_len.value)
            ret = iphlpapi.GetAdaptersAddresses(
                af_unspec,
                gaa_flags,
                None,
                buf,
                ctypes.byref(buf_len),
            )
            if ret == 0:
                break
            if ret != err_buffer_overflow:
                return []
        else:
            return []
    except Exception:
        return []

    results: list[NetworkInterface] = []
    cur = ctypes.cast(buf, ctypes.POINTER(_IpAdapterAddresses))
    while cur:
        adapter = cur.contents
        if adapter.OperStatus == if_oper_status_up:
            friendly = (adapter.FriendlyName or "").strip()
            desc = (adapter.Description or "").strip()
            name = friendly or desc or "网卡"
            is_lo = adapter.IfType == if_type_loopback
            is_tunnel = adapter.IfType in (if_type_tunnel, if_type_ppp)

            has_gw = False
            gw_ptr = adapter.FirstGatewayAddress
            while gw_ptr:
                sa = gw_ptr.contents.Address
                if sa.lpSockaddr and sa.iSockaddrLength >= 16:
                    sin = ctypes.cast(sa.lpSockaddr, ctypes.POINTER(_SockAddrIn)).contents
                    if sin.sin_family == af_inet:
                        gw_ip = socket.inet_ntoa(bytes(sin.sin_addr))
                        if gw_ip != "0.0.0.0":
                            has_gw = True
                            break
                gw_ptr = gw_ptr.contents.Next

            uni_ptr = adapter.FirstUnicastAddress
            while uni_ptr:
                sa = uni_ptr.contents.Address
                if sa.lpSockaddr and sa.iSockaddrLength >= 16:
                    fam = ctypes.cast(sa.lpSockaddr, ctypes.POINTER(ctypes.c_ushort)).contents.value
                    if fam == af_inet:
                        sin = ctypes.cast(sa.lpSockaddr, ctypes.POINTER(_SockAddrIn)).contents
                        ip = socket.inet_ntoa(bytes(sin.sin_addr))
                        if ip != "0.0.0.0":
                            cat, is_virt = _classify_adapter(
                                name,
                                ip,
                                description=desc,
                                has_gateway=has_gw,
                                is_loopback=is_lo,
                                is_tunnel_or_p2p=is_tunnel,
                            )
                            results.append(
                                NetworkInterface(
                                    name="本机回环" if cat == "loopback" else name,
                                    ip=ip,
                                    is_virtual=is_virt,
                                    category=cat,
                                    has_gateway=has_gw,
                                    description=desc,
                                    family="ipv4",
                                )
                            )
                    elif fam == af_inet6 and sa.iSockaddrLength >= 28 and not is_lo:
                        sin6 = ctypes.cast(sa.lpSockaddr, ctypes.POINTER(_SockAddrIn6)).contents
                        raw6 = socket.inet_ntop(socket.AF_INET6, bytes(sin6.sin6_addr))
                        ip6 = _normalize_ipv6(raw6)
                        if ip6 is not None:
                            cat, is_virt = _classify_adapter(
                                name,
                                ip6,
                                description=desc,
                                has_gateway=has_gw,
                                is_loopback=False,
                                is_tunnel_or_p2p=is_tunnel,
                            )
                            results.append(
                                NetworkInterface(
                                    name=name,
                                    ip=ip6,
                                    is_virtual=is_virt,
                                    category=cat,
                                    has_gateway=has_gw,
                                    description=desc,
                                    family="ipv6",
                                )
                            )
                uni_ptr = uni_ptr.contents.Next
        cur = adapter.Next
    return results


def _probe_qt_network_interfaces() -> list[NetworkInterface]:
    """Cross-platform native interface probe via PySide6.QtNetwork (getifaddrs / Win32)."""
    try:
        from PySide6.QtNetwork import QAbstractSocket, QNetworkInterface
    except Exception:
        return []

    results: list[NetworkInterface] = []
    try:
        for qi in QNetworkInterface.allInterfaces():
            flags = qi.flags()
            is_up = bool(flags & QNetworkInterface.InterfaceFlag.IsUp)
            is_run = bool(flags & QNetworkInterface.InterfaceFlag.IsRunning)
            if not (is_up and is_run):
                continue
            is_lo = bool(flags & QNetworkInterface.InterfaceFlag.IsLoopBack)
            is_p2p = bool(flags & QNetworkInterface.InterfaceFlag.IsPointToPoint)
            raw_name = (qi.humanReadableName() or qi.name() or "").strip()
            if sys.platform == "darwin" and raw_name == "en0":
                display_name = "Wi-Fi (en0)"
            else:
                display_name = raw_name or "网卡"

            for entry in qi.addressEntries():
                addr = entry.ip()
                proto = addr.protocol()
                if proto == QAbstractSocket.NetworkLayerProtocol.IPv4Protocol:
                    ip = addr.toString().strip()
                    if not ip or ip == "0.0.0.0":
                        continue
                    cat, is_virt = _classify_adapter(
                        display_name,
                        ip,
                        is_loopback=is_lo,
                        is_tunnel_or_p2p=is_p2p,
                    )
                    results.append(
                        NetworkInterface(
                            name="本机回环" if cat == "loopback" else display_name,
                            ip=ip,
                            is_virtual=is_virt,
                            category=cat,
                            family="ipv4",
                        )
                    )
                elif proto == QAbstractSocket.NetworkLayerProtocol.IPv6Protocol and not is_lo:
                    ip6 = _normalize_ipv6(addr.toString())
                    if ip6 is None:
                        continue
                    cat, is_virt = _classify_adapter(
                        display_name,
                        ip6,
                        is_loopback=False,
                        is_tunnel_or_p2p=is_p2p,
                    )
                    results.append(
                        NetworkInterface(
                            name=display_name,
                            ip=ip6,
                            is_virtual=is_virt,
                            category=cat,
                            family="ipv6",
                        )
                    )
    except Exception:
        return []
    return results


def _probe_os_interfaces() -> list[NetworkInterface]:
    """Probe active network interfaces using native OS APIs with safe CLI fallback."""
    if sys.platform == "win32":
        native = _probe_windows_native_adapters()
        qt_ifaces = _probe_qt_network_interfaces()
        merged = _merge_interface_sources(native, qt_ifaces)
        if merged:
            return merged
        try:
            proc = subprocess.run(
                ["ipconfig"],
                capture_output=True,
                timeout=3.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            text = _decode_windows_oem(proc.stdout)
            return parse_windows_ipconfig(text, include_link_local=True)
        except Exception:
            return []

    qt_ifaces = _probe_qt_network_interfaces()
    cli_ifaces: list[NetworkInterface] = []
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=3.0)
            cli_ifaces = parse_macos_ifconfig(proc.stdout, include_link_local=True)
        except Exception:
            cli_ifaces = []
    elif sys.platform.startswith("linux"):
        try:
            addr_proc = subprocess.run(
                ["ip", "-o", "addr", "show", "up"],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            route_out = ""
            try:
                rt_proc = subprocess.run(
                    ["ip", "-4", "route", "show", "default"],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                )
                if rt_proc.returncode == 0:
                    route_out = rt_proc.stdout
            except Exception:
                route_out = ""
            if addr_proc.returncode == 0:
                cli_ifaces = parse_linux_ip_addr(
                    addr_proc.stdout,
                    route_output=route_out,
                    include_link_local=True,
                )
        except Exception:
            cli_ifaces = []
    return _merge_interface_sources(qt_ifaces, cli_ifaces)


def _fallback_socket_ips() -> list[NetworkInterface]:
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM):
            ip = str(info[4][0])
            if ip and ip != "0.0.0.0":
                ips.add(ip)
    except OSError:
        pass
    out: list[NetworkInterface] = []
    for ip in sorted(ips):
        cat, is_virt = _classify_adapter("", ip)
        out.append(
            NetworkInterface(
                name="本机回环" if cat == "loopback" else "本地网卡",
                ip=ip,
                is_virtual=is_virt,
                category=cat,
            )
        )
    return out


def _merge_interface_sources(*sources: list[NetworkInterface]) -> list[NetworkInterface]:
    """Union-merge multiple interface probes by IPv4, keeping richest metadata per IP."""
    by_ip: dict[str, NetworkInterface] = {}
    for src in sources:
        for iface in src:
            existing = by_ip.get(iface.ip)
            if existing is None:
                by_ip[iface.ip] = iface
                continue
            # Prefer entries with real adapter names, descriptions, or gateway flags
            score_old = (
                int(existing.has_gateway) * 4
                + int(bool(existing.description)) * 2
                + int(existing.name not in ("", "本地网卡", "网卡"))
            )
            score_new = (
                int(iface.has_gateway) * 4
                + int(bool(iface.description)) * 2
                + int(iface.name not in ("", "本地网卡", "网卡"))
            )
            if score_new > score_old:
                by_ip[iface.ip] = iface
    return list(by_ip.values())


def get_network_interfaces(*, include_loopback: bool = True) -> list[NetworkInterface]:
    """Return deduplicated local IPv4 network interfaces across all active NICs.

    Priority tiers:
      0. Physical LAN / Wi-Fi & routable external bridges (default gateway first)
      1. Host-only virtual adapters, VPN & tunnels
      2. Active link-local (169.254.x.x) adapters (Up only)
      3. Loopback (127.0.0.1) for USB wired ADB / emulator direct connect & QR scan
    """
    primary = _probe_os_interfaces()
    supplement = _fallback_socket_ips()
    merged = _merge_interface_sources(primary, supplement)

    if include_loopback and not any(i.ip == "127.0.0.1" for i in merged):
        merged.append(
            NetworkInterface(
                name="本机回环",
                ip="127.0.0.1",
                is_virtual=True,
                category="loopback",
            )
        )

    ordered = sorted(merged, key=_iface_sort_key)
    if not ordered:
        ordered.append(
            NetworkInterface(
                name="本机回环",
                ip="127.0.0.1",
                is_virtual=True,
                category="loopback",
            )
        )
    return ordered


def get_lan_ips() -> list[str]:
    """Convenience wrapper returning sorted IP strings."""
    return [iface.ip for iface in get_network_interfaces()]
