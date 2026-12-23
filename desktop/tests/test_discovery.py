"""Unit tests for Windows/macOS network adapter discovery and virtual NIC classification."""

from __future__ import annotations

from vcam_desktop.net.discovery import (
    _iface_sort_key,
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


def test_parse_macos_ifconfig_en0_and_utun() -> None:
    sample = """
lo0: flags=8049<UP,LOOPBACK,RUNNING> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
utun3: flags=8051<UP,POINTOPOINT,RUNNING> mtu 1500
\tinet 198.18.0.1 --> 198.18.0.1 netmask 0xffff0000
en0: flags=8863<UP,BROADCAST,SMART,RUNNING> mtu 1500
\tinet 192.168.1.55 netmask 0xffffff00 broadcast 192.168.1.255
"""
    ifaces = sorted(parse_macos_ifconfig(sample), key=_iface_sort_key)
    assert len(ifaces) == 2
    assert ifaces[0].ip == "192.168.1.55"
    assert ifaces[0].is_virtual is False
    assert ifaces[1].ip == "198.18.0.1"
    assert ifaces[1].is_virtual is True
