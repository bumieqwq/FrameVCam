"""Unit tests for cross-platform multi-source NIC discovery, classification, and sorting."""

from __future__ import annotations

import sys

import pytest

from vcam_desktop.net.discovery import (
    NetworkInterface,
    _classify_adapter,
    _iface_sort_key,
    _merge_interface_sources,
    _probe_windows_native_adapters,
    get_network_interfaces,
    parse_macos_ifconfig,
    parse_windows_ipconfig,
)


def test_parse_windows_ipconfig_chinese_and_priority() -> None:
    sample = """
Windows IP 配置

以太网适配器 VMware Network Adapter VMnet8:
   IPv4 地址 . . . . . . . . . . . . : 198.51.100.1

未知适配器 Meta:
   IPv4 地址 . . . . . . . . . . . . : 198.18.0.1

无线局域网适配器 WLAN:
   IPv4 地址 . . . . . . . . . . . . : 192.168.1.10
"""
    ifaces = sorted(parse_windows_ipconfig(sample), key=_iface_sort_key)
    assert len(ifaces) == 3
    assert ifaces[0].name == "WLAN"
    assert ifaces[0].ip == "192.168.1.10"
    assert ifaces[0].is_virtual is False
    assert all(i.is_virtual for i in ifaces[1:])


def test_parse_windows_ipconfig_multi_ip_external_bridge_ppp_and_disconnected() -> None:
    sample = """
Windows IP Configuration

Ethernet adapter vEthernet (External Switch):
   IPv4 Address. . . . . . . . . . . : 10.0.10.50(Preferred)
   IPv4 Address. . . . . . . . . . . : 10.0.10.51(Preferred)
   Default Gateway . . . . . . . . . : 10.0.10.1

Ethernet adapter vEthernet (Default Switch):
   IPv4 Address. . . . . . . . . . . : 172.16.0.1
   Default Gateway . . . . . . . . . :

Ethernet adapter OfflineNIC:
   Media State . . . . . . . . . . . : Media disconnected
   IPv4 Address. . . . . . . . . . . : 169.254.1.10

PPP adapter SampleVPN:
   IP Address. . . . . . . . . . . . : 100.64.0.10

Unknown adapter DirectUSB:
   Autoconfiguration IPv4 Address. . : 169.254.2.20
"""
    ifaces = sorted(parse_windows_ipconfig(sample, include_link_local=True), key=_iface_sort_key)
    by_ip = {i.ip: i for i in ifaces}

    # Disconnected adapter OfflineNIC must be excluded even with include_link_local=True
    assert "169.254.1.10" not in by_ip

    # Multi-IP external Hyper-V bridge with real gateway must BOTH appear as physical (Tier 0)
    assert "10.0.10.50" in by_ip and "10.0.10.51" in by_ip
    assert by_ip["10.0.10.50"].category == "physical"
    assert by_ip["10.0.10.50"].is_virtual is False
    assert by_ip["10.0.10.50"].has_gateway is True
    assert by_ip["10.0.10.51"].category == "physical"

    # Host-only Default Switch & CGNAT PPP VPN stay virtual (Tier 1)
    assert by_ip["172.16.0.1"].category == "virtual"
    assert by_ip["100.64.0.10"].category == "virtual"

    # Active link-local adapter is kept at Tier 2
    assert by_ip["169.254.2.20"].category == "link_local"

    # Tier ordering: physical (external bridge) -> virtual -> link_local
    assert [i.category for i in ifaces] == ["physical", "physical", "virtual", "virtual", "link_local"]


def test_classify_adapter_uses_kernel_description_and_gateway() -> None:
    # Renamed VPN adapter caught via kernel Description ("Meta Tunnel", "Tailscale Tunnel")
    assert _classify_adapter("CustomTunnel", "198.18.0.1", description="Meta Tunnel") == ("virtual", True)
    assert _classify_adapter("MyCustomLink", "10.8.0.2", description="Tailscale Tunnel") == ("virtual", True)
    assert _classify_adapter("WorkNet", "10.9.0.2", description="Wintun Userspace Tunnel") == ("virtual", True)

    # Routable Hyper-V external switch with default gateway vs isolated host-only switch
    assert _classify_adapter(
        "vEthernet (External Switch)",
        "10.0.10.50",
        description="Hyper-V Virtual Ethernet Adapter #3",
        has_gateway=True,
    ) == ("physical", False)
    assert _classify_adapter(
        "vEthernet (Default Switch)",
        "172.16.0.1",
        description="Hyper-V Virtual Ethernet Adapter",
        has_gateway=False,
    ) == ("virtual", True)

    # Active link-local and loopback tiers
    assert _classify_adapter("USB-C Direct", "169.254.10.20") == ("link_local", True)
    assert _classify_adapter("Loopback Pseudo-Interface 1", "127.0.0.1", is_loopback=True) == ("loopback", True)


def test_parse_macos_ifconfig_en0_utun_vlan_and_skip_down() -> None:
    sample = """
lo0: flags=8049<UP,LOOPBACK,RUNNING> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
utun3: flags=8051<UP,POINTOPOINT,RUNNING> mtu 1500
\tinet 198.18.0.1 --> 198.18.0.1 netmask 0xffff0000
en0: flags=8863<UP,BROADCAST,SMART,RUNNING> mtu 1500
\tinet 192.168.1.55 netmask 0xffffff00 broadcast 192.168.1.255
en0.100: flags=8863<UP,BROADCAST,SMART,RUNNING> mtu 1500
\tinet 10.10.0.22 netmask 0xffffff00 broadcast 10.10.0.255
en5: flags=8822<BROADCAST,SMART,SIMPLEX,MULTICAST> mtu 1500
\tinet 192.168.99.99 netmask 0xffffff00 broadcast 192.168.99.255
"""
    ifaces = sorted(parse_macos_ifconfig(sample), key=_iface_sort_key)
    ips = [i.ip for i in ifaces]
    assert "192.168.99.99" not in ips  # DOWN interface skipped
    assert ips == ["192.168.1.55", "10.10.0.22", "198.18.0.1"]
    assert ifaces[0].name == "Wi-Fi (en0)"
    assert ifaces[0].is_virtual is False
    assert ifaces[1].name == "en0.100"
    assert ifaces[1].is_virtual is False
    assert ifaces[2].is_virtual is True


def test_merge_interface_sources_preserves_richest_metadata_and_union() -> None:
    primary = [
        NetworkInterface("WLAN", "192.168.1.10", is_virtual=False, has_gateway=True, description="Wi-Fi 6E"),
    ]
    secondary = [
        NetworkInterface("本地网卡", "192.168.1.10", is_virtual=False),
        NetworkInterface("USB Tether", "192.168.42.129", is_virtual=False),
    ]
    merged = _merge_interface_sources(primary, secondary)
    by_ip = {i.ip: i for i in merged}
    assert set(by_ip) == {"192.168.1.10", "192.168.42.129"}
    assert by_ip["192.168.1.10"].name == "WLAN"
    assert by_ip["192.168.1.10"].has_gateway is True
    assert by_ip["192.168.42.129"].name == "USB Tether"


def test_get_network_interfaces_always_includes_usb_loopback_last_and_formats_bilingual(monkeypatch) -> None:
    monkeypatch.setattr(
        "vcam_desktop.net.discovery._probe_os_interfaces",
        lambda: [
            NetworkInterface("VMnet8", "198.51.100.1", is_virtual=True, category="virtual"),
            NetworkInterface("WLAN", "192.168.1.10", is_virtual=False, category="physical", has_gateway=True),
            NetworkInterface("DirectLink", "169.254.12.34", is_virtual=True, category="link_local"),
        ],
    )
    monkeypatch.setattr("vcam_desktop.net.discovery._fallback_socket_ips", lambda: [])

    ifaces = get_network_interfaces()
    assert [i.ip for i in ifaces] == ["192.168.1.10", "198.51.100.1", "169.254.12.34", "127.0.0.1"]
    assert ifaces[0].format_label("zh") == "WLAN (192.168.1.10)"
    assert ifaces[1].format_label("zh") == "[虚拟/VPN] VMnet8 (198.51.100.1)"
    assert ifaces[1].format_label("en") == "[Virtual/VPN] VMnet8 (198.51.100.1)"
    assert ifaces[2].format_label("zh") == "[链路本地] DirectLink (169.254.12.34)"
    assert ifaces[2].format_label("en") == "[Link-Local] DirectLink (169.254.12.34)"
    assert ifaces[3].format_label("zh") == "[USB/回环] 本机回环 (127.0.0.1)"
    assert ifaces[3].format_label("en") == "[USB/Local] Loopback (127.0.0.1)"


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 GetAdaptersAddresses test runs on Windows")
def test_windows_native_get_adapters_addresses_live_smoke() -> None:
    native = _probe_windows_native_adapters()
    assert len(native) >= 1
    ips = [i.ip for i in native]
    assert "127.0.0.1" in ips
    # Verify no replacement characters from broken codepage decoding
    assert all("\ufffd" not in i.name for i in native)

    full = get_network_interfaces()
    assert len(full) == len({i.ip for i in full})  # deduplicated
    assert full[-1].ip == "127.0.0.1"
    assert full[-1].category == "loopback"


def test_ipv6_tunnel_discovery_filters_link_local_and_keeps_tailscale_ula() -> None:
    from vcam_desktop.net.discovery import parse_linux_ip_addr

    sample = """
1: lo    inet 127.0.0.1/8 scope host lo
1: lo    inet6 ::1/128 scope host
2: eth0    inet 192.168.1.10/24 brd 192.168.1.255 scope global eth0
2: eth0    inet6 fe80::1234:abcd/64 scope link
2: eth0    inet6 2001:db8:1::10/64 scope global
3: tailscale0    inet 100.64.0.10/32 scope global tailscale0
3: tailscale0    inet6 fd7a:115c:a1e0::10/128 scope global
"""
    ifaces = sorted(parse_linux_ip_addr(sample, route_output="default via 192.168.1.1 dev eth0"), key=_iface_sort_key)
    ips = [i.ip for i in ifaces]
    assert "fe80::1234:abcd" not in ips
    assert "::1" not in ips
    assert "192.168.1.10" in ips
    assert "100.64.0.10" in ips
    assert "fd7a:115c:a1e0::10" in ips

    by_ip = {i.ip: i for i in ifaces}
    assert by_ip["fd7a:115c:a1e0::10"].family == "ipv6"
    assert by_ip["fd7a:115c:a1e0::10"].category == "virtual"
    # IPv4 physical must sort ahead of virtual IPv4 and virtual IPv6
    assert ips.index("192.168.1.10") < ips.index("100.64.0.10") < ips.index("fd7a:115c:a1e0::10")


def test_easytier_and_modern_tunnel_adapters_classified_as_virtual() -> None:
    from vcam_desktop.net.discovery import _classify_adapter

    for name, desc, ip in (
        ("et_99_demo", "et_99_demo Tunnel", "198.51.100.2"),
        ("et0", "EasyTier Virtual Adapter", "198.51.100.3"),
        ("SoftEther VPN", "VPN Client Adapter", "198.51.100.4"),
        ("ProxyTun", "Meta Tunnel", "198.18.0.1"),
        ("NebulaMesh", "Nebula Tunnel", "198.51.100.5"),
    ):
        cat, is_virt = _classify_adapter(name, ip, description=desc)
        assert cat == "virtual" and is_virt is True, f"Expected virtual for {name!r} / {desc!r}"

    cat_phys, virt_phys = _classify_adapter("WLAN", "192.0.2.10", description="Wi-Fi 6E Wireless LAN", has_gateway=True)
    assert cat_phys == "physical" and virt_phys is False


