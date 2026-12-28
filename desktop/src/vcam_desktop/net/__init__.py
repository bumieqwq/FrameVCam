"""Networking helpers, ADB USB tunnel manager, and VCAM hybrid TCP/UDP server."""

from vcam_desktop.net.adb_protocol import AdbProtocolError, AdbSocketClient, encode_adb_command
from vcam_desktop.net.discovery import NetworkInterface, get_lan_ips, get_network_interfaces
from vcam_desktop.net.firewall import (
    FirewallDiagnostic,
    WindowsNetProfile,
    allow_port_windows_uac,
    build_windows_netsh_allow_command,
    diagnose_firewall,
    evaluate_windows_firewall_state,
    parse_windows_firewall_rules,
    parse_windows_net_profiles,
)
from vcam_desktop.net.security import (
    PairedDevice,
    PendingApproval,
    PlainSocketChannel,
    RustTlsSocketChannel,
    SecurityManager,
    SocketChannel,
    b64url_decode,
    b64url_encode,
    drive_client_tls_handshake,
    generate_ephemeral_client_identity,
    is_loopback_ip,
)
from vcam_desktop.net.server import ClientCallbacks, VcamTcpServer
from vcam_desktop.net.udp_media import normalize_peer_ip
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
    "FirewallDiagnostic",
    "NetworkInterface",
    "VcamTcpServer",
    "WindowsNetProfile",
    "allow_port_windows_uac",
    "build_windows_netsh_allow_command",
    "diagnose_firewall",
    "encode_adb_command",
    "evaluate_windows_firewall_state",
    "find_adb_binary",
    "format_no_device_diagnostic",
    "get_lan_ips",
    "get_network_interfaces",
    "list_adb_devices",
    "normalize_peer_ip",
    "parse_adb_devices",
    "parse_windows_firewall_rules",
    "parse_windows_net_profiles",
    "select_preferred_device",
    "setup_usb_reverse",
]
