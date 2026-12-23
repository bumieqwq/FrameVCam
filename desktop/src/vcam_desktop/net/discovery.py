"""Cross-platform local LAN IPv4 discovery for Windows and macOS."""

from __future__ import annotations

import ipaddress
import socket


def _ip_priority(ip: str) -> tuple[int, str]:
    """Lower tuple sorts earlier. Prioritize real LAN subnets over VPN/Docker/WSL."""
    try:
        addr = ipaddress.IPv4Address(ip)
    except ipaddress.AddressValueError:
        return (99, ip)

    if addr.is_loopback or addr.is_link_local:
        return (90, ip)
    # Typical home/office Wi-Fi & Ethernet subnets
    if ip.startswith("192.168."):
        return (10, ip)
    if ip.startswith("10."):
        return (15, ip)
    # Deprioritize common Docker/WSL/VirtualBox/VPN/TUN ranges (incl. Clash 198.18.0.0/15)
    if ip.startswith(
        (
            "172.17.",
            "172.18.",
            "172.19.",
            "172.20.",
            "172.21.",
            "198.18.",
            "198.19.",
            "100.64.",
        )
    ):
        return (50, ip)
    if addr.is_private:
        return (20, ip)
    return (40, ip)


def _detect_primary_route_ip() -> str | None:
    for probe in ("223.5.5.5", "8.8.8.8", "1.1.1.1"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.2)
            sock.connect((probe, 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith(("127.", "169.254.")):
                return ip
        except OSError:
            continue
        finally:
            sock.close()
    return None


def get_lan_ips() -> list[str]:
    """Return deduplicated local IPv4 addresses sorted by likelihood of being the LAN IP."""
    candidates: set[str] = set()

    primary = _detect_primary_route_ip()
    if primary:
        candidates.add(primary)

    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET, socket.SOCK_STREAM):
            ip = str(info[4][0])
            if not ip.startswith(("127.", "169.254.")):
                candidates.add(ip)
    except OSError:
        pass

    ordered = sorted(candidates, key=_ip_priority)
    # Only promote primary route IP if it is a genuine LAN IP (not a VPN/TUN interface)
    if primary and primary in ordered and _ip_priority(primary)[0] < 40:
        ordered.remove(primary)
        ordered.insert(0, primary)

    if not ordered:
        return ["127.0.0.1"]
    return ordered
