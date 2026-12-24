"""Networking helpers, ADB USB tunnel manager, and VCAM hybrid TCP/UDP server."""

from vcam_desktop.net.adb_protocol import AdbProtocolError, AdbSocketClient, encode_adb_command
from vcam_desktop.net.discovery import NetworkInterface, get_lan_ips, get_network_interfaces
from vcam_desktop.net.server import ClientCallbacks, VcamTcpServer
from vcam_desktop.net.usb_adb import (
    AdbDevice,
    AdbDeviceMonitor,
    find_adb_binary,
    format_no_device_diagnostic,
    list_adb_devices,
    parse_adb_devices,
    select_preferred_device,
    setup_usb_reverse,
)

__all__ = [
    "AdbDevice",
    "AdbDeviceMonitor",
    "AdbProtocolError",
    "AdbSocketClient",
    "ClientCallbacks",
    "NetworkInterface",
    "VcamTcpServer",
    "encode_adb_command",
    "find_adb_binary",
    "format_no_device_diagnostic",
    "get_lan_ips",
    "get_network_interfaces",
    "list_adb_devices",
    "parse_adb_devices",
    "select_preferred_device",
    "setup_usb_reverse",
]
