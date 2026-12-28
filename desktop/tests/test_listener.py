"""Comprehensive listener unit tests for VcamTcpServer, UdpMediaServer, and MainWindow UI lifecycle."""

from __future__ import annotations

import os
import socket
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from vcam_desktop.net.discovery import NetworkInterface, get_network_interfaces
from vcam_desktop.net.server import ClientCallbacks, VcamTcpServer
from vcam_desktop.net.udp_media import UdpMediaServer, pack_udp_probe, parse_udp_datagram
from vcam_desktop.protocol import FrameParser, HelloMessage, MsgType, pack_frame


def _pick_free_tcp_udp_port(host: str = "0.0.0.0") -> int:
    """Return a port bindable on BOTH TCP and UDP (avoids Windows Hyper-V excluded UDP ranges)."""
    import random

    candidates = [0] * 16 + [random.randint(20000, 44000) for _ in range(64)]
    for cand in candidates:
        tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                tcp.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                udp.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            udp.bind((host, cand))
            port = udp.getsockname()[1]
            tcp.bind((host, port))
            return port
        except OSError:
            continue
        finally:
            tcp.close()
            udp.close()
    raise RuntimeError(f"Could not find a port free on both TCP and UDP for {host}")


def _connect_and_handshake(host: str, port: int, device_name: str) -> tuple[socket.socket, list]:
    """Open TCP connection, send HELLO + HEARTBEAT, and collect initial server packets."""
    cli = socket.create_connection((host, port), timeout=2.0)
    cli.settimeout(1.5)
    hello = HelloMessage(
        device=device_name,
        width=1280,
        height=720,
        fps=30,
        bitrate_kbps=4000,
        rotation=0,
    )
    cli.sendall(pack_frame(MsgType.HELLO, hello.to_bytes()))
    cli.sendall(pack_frame(MsgType.HEARTBEAT, b"12345678"))

    parser = FrameParser()
    packets = []
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline and len(packets) < 2:
        try:
            chunk = cli.recv(4096)
        except TimeoutError:
            break
        if not chunk:
            break
        packets.extend(parser.feed(chunk))
    return cli, packets


def test_wildcard_listener_accepts_loopback_and_real_lan_ip_tcp_and_udp() -> None:
    hellos: list[HelloMessage] = []
    connected_ev = threading.Event()

    def on_hello(msg: HelloMessage) -> None:
        hellos.append(msg)
        connected_ev.set()

    server = VcamTcpServer(
        host="0.0.0.0",
        port=_pick_free_tcp_udp_port("0.0.0.0"),
        callbacks=ClientCallbacks(on_hello=on_hello),
        enable_udp=True,
    )
    port = server.start()
    try:
        assert server.is_running
        assert server.bound_host == "0.0.0.0"
        assert server.bound_port == port
        assert server.udp_port == port

        # Pick loopback + up to 1 real physical LAN IPv4 (if host has one)
        targets = ["127.0.0.1"]
        for iface in get_network_interfaces():
            if iface.category == "physical" and iface.ip not in targets:
                targets.append(iface.ip)
                break

        for idx, target_ip in enumerate(targets):
            connected_ev.clear()
            cli, pkts = _connect_and_handshake(target_ip, port, f"TestPhone-{idx}")
            try:
                assert connected_ev.wait(timeout=2.0), f"Server did not receive HELLO via {target_ip}"
                msg_types = [p.msg_type for p in pkts]
                assert MsgType.CONTROL in msg_types  # udp_ready sent immediately on connect
                assert MsgType.HEARTBEAT in msg_types  # heartbeat echo

                # Extract udp_session_id from udp_ready control packet & test UDP probe via same IP
                import json

                udp_ctrl = next(json.loads(p.payload.decode("utf-8")) for p in pkts if p.msg_type == MsgType.CONTROL)
                sid = int(udp_ctrl["session_id"])
                udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                udp_sock.settimeout(1.5)
                try:
                    udp_sock.sendto(pack_udp_probe(sid, 0xABCD), (target_ip, server.udp_port))
                    ack, _ = udp_sock.recvfrom(256)
                    parsed = parse_udp_datagram(ack)
                    assert parsed is not None and parsed.is_probe and parsed.session_id == sid
                finally:
                    udp_sock.close()
            finally:
                cli.close()
                time.sleep(0.05)

        assert [h.device for h in hellos] == [f"TestPhone-{i}" for i in range(len(targets))]
    finally:
        server.stop()


def test_listener_rejects_port_conflict_on_tcp_and_udp_and_rebinds_cleanly() -> None:
    srv1 = VcamTcpServer(host="0.0.0.0", port=_pick_free_tcp_udp_port("0.0.0.0"), enable_udp=True)
    port = srv1.start()
    try:
        # 1. Second TCP server on same port MUST raise OSError (guards Windows SO_EXCLUSIVEADDRUSE)
        srv2 = VcamTcpServer(host="0.0.0.0", port=port, enable_udp=True)
        with pytest.raises(OSError):
            srv2.start()
        assert not srv2.is_running

        # 2. Second UDP server on same port MUST also raise OSError
        udp2 = UdpMediaServer()
        with pytest.raises(OSError):
            udp2.start("0.0.0.0", port)
        assert not udp2.is_running
    finally:
        srv1.stop()

    # 3. After stop(), immediate rebind on the exact same port must succeed cleanly
    srv3 = VcamTcpServer(host="0.0.0.0", port=port, enable_udp=True)
    try:
        rebound = srv3.start()
        assert rebound == port
        assert srv3.udp_port == port
    finally:
        srv3.stop()


def test_specific_host_bind_and_udp_conflict_graceful_tcp_only_fallback() -> None:
    # Pre-occupy a port that is free on both TCP and UDP exclusively on UDP
    busy_udp_port = _pick_free_tcp_udp_port("127.0.0.1")
    blocker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    blocker.bind(("127.0.0.1", busy_udp_port))

    srv = VcamTcpServer(host="127.0.0.1", port=busy_udp_port, enable_udp=True)
    try:
        bound = srv.start()
        assert bound == busy_udp_port
        assert srv.bound_host == "127.0.0.1"
        assert srv.is_running
        # UDP failed cleanly without crashing TCP listener
        assert srv.udp_port == 0
    finally:
        srv.stop()
        blocker.close()


def test_listener_client_takeover_fencing_and_heartbeat_timeout_cleanup() -> None:
    disconnected: list[str] = []
    hello_names: list[str] = []
    second_hello_ev = threading.Event()
    disc_ev = threading.Event()

    def on_hello(msg: HelloMessage) -> None:
        hello_names.append(msg.device)
        if msg.device == "Phone-B":
            second_hello_ev.set()

    def on_disc(peer: str) -> None:
        disconnected.append(peer)
        disc_ev.set()

    srv = VcamTcpServer(
        host="127.0.0.1",
        port=_pick_free_tcp_udp_port("127.0.0.1"),
        callbacks=ClientCallbacks(on_hello=on_hello, on_disconnected=on_disc),
        heartbeat_timeout_sec=1.2,
        enable_udp=True,
    )
    port = srv.start()
    try:
        cli_a, _ = _connect_and_handshake("127.0.0.1", port, "Phone-A")
        time.sleep(0.08)
        # Second client connects while Phone-A is still open -> Phone-A evicted, Phone-B stays active
        cli_b, _ = _connect_and_handshake("127.0.0.1", port, "Phone-B")
        try:
            assert second_hello_ev.wait(timeout=2.0)
            assert srv.connected_peer != ""
            # Stale Phone-A eviction must NOT fire on_disconnected for active Phone-B
            time.sleep(0.15)
            assert len(disconnected) == 0

            # Now stop sending heartbeats on Phone-B -> heartbeat timeout fires on_disconnected
            assert disc_ev.wait(timeout=3.5), "Expected heartbeat timeout disconnect for idle client"
            assert len(disconnected) == 1
            assert srv.connected_peer == ""
        finally:
            cli_a.close()
            cli_b.close()
    finally:
        srv.stop()


def test_mainwindow_listener_lifecycle_live_nic_refresh_and_usb_127_qr_sync(monkeypatch) -> None:
    from PySide6.QtWidgets import QApplication, QMessageBox

    from vcam_desktop.net.usb_adb import AdbDevice
    from vcam_desktop.ui.main_window import MainWindow
    from vcam_desktop.ui.qr_dialog import QrConnectDialog
    from vcam_desktop.ui.theme import apply_studio_theme

    app = QApplication.instance() or QApplication([])
    apply_studio_theme(app)

    # Simulate hotplugging a new Wi-Fi/bridge NIC between startup and clicking dropdown
    phase = {"step": 1}

    def fake_get_ifaces():
        if phase["step"] == 1:
            return [
                NetworkInterface("WLAN", "192.168.1.10", False, "physical", has_gateway=True),
                NetworkInterface("本机回环", "127.0.0.1", True, "loopback"),
            ]
        return [
            NetworkInterface("WLAN", "192.168.1.10", False, "physical", has_gateway=True),
            NetworkInterface("vEthernet (External Switch)", "10.0.10.50", False, "physical", has_gateway=True),
            NetworkInterface("本机回环", "127.0.0.1", True, "loopback"),
        ]

    monkeypatch.setattr("vcam_desktop.ui.main_window.get_network_interfaces", fake_get_ifaces)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)

    win = MainWindow()
    try:
        assert win._ip_combo.count() == 2

        # 1. Hotplug new adapter -> opening popup refreshes combo automatically
        phase["step"] = 2
        win._ip_combo.about_to_show_popup.emit()
        ips_in_combo = [win._ip_combo.itemData(i) for i in range(win._ip_combo.count())]
        assert ips_in_combo == ["192.168.1.10", "10.0.10.50", "127.0.0.1"]

        # 2. Start & stop listener on ephemeral port via UI toggle
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("0.0.0.0", 0))
        free_port = probe.getsockname()[1]
        probe.close()

        win._port_spin.setValue(free_port)
        win._toggle_server()
        assert win._server.is_running
        assert win._server.bound_port == free_port
        assert not win._port_spin.isEnabled()

        # Switching NIC while listening updates status bar address without stopping listener
        win._select_ip("10.0.10.50")
        assert "10.0.10.50" in win._status_left.text()
        assert win._server.is_running

        # 3. USB wired setup auto-selects 127.0.0.1 so QR scan points straight to 127.0.0.1
        monkeypatch.setattr(win._adb_monitor, "start", lambda: None)
        fake_dev = AdbDevice(serial="ABC123", state="device", model="TestPhone")
        win._on_usb_setup_done(True, "USB OK", fake_dev, free_port)
        assert win._selected_ip() == "127.0.0.1"

        dlg = QrConnectDialog(
            host=win._selected_ip(),
            port=free_port,
            parent=win,
            interfaces=win._interfaces,
            lang=win._lang,
        )
        assert dlg.selected_host == "127.0.0.1"
        assert "127.0.0.1" in dlg._addr_label.text()
        dlg.close()

        # Stop listener & verify port conflict error path handles busy port cleanly
        win._toggle_server()
        assert not win._server.is_running

        busy = VcamTcpServer(host="0.0.0.0", port=0, enable_udp=False)
        busy_port = busy.start()
        try:
            win._port_spin.setValue(busy_port)
            win._toggle_server()
            assert not win._server.is_running
        finally:
            busy.stop()
    finally:
        win.close()
        app.processEvents()


def test_dual_stack_wildcard_listener_accepts_ipv4_and_ipv6_loopback() -> None:
    hellos: list[HelloMessage] = []
    hello_ev = threading.Event()

    def on_hello(msg: HelloMessage) -> None:
        hellos.append(msg)
        hello_ev.set()

    srv = VcamTcpServer(
        host="::",
        port=_pick_free_tcp_udp_port("0.0.0.0"),
        callbacks=ClientCallbacks(on_hello=on_hello),
        enable_udp=True,
    )
    port = srv.start()
    try:
        # IPv4 client MUST always succeed against dual-stack listener
        hello_ev.clear()
        cli4, _ = _connect_and_handshake("127.0.0.1", port, "Phone-IPv4")
        try:
            assert hello_ev.wait(timeout=2.0)
        finally:
            cli4.close()

        # If OS supports dual-stack IPv6, ::1 client MUST also succeed on the same port
        if srv.is_dual_stack:
            hello_ev.clear()
            cli6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            cli6.settimeout(2.0)
            try:
                cli6.connect(("::1", port))
                cli6.sendall(
                    pack_frame(
                        MsgType.HELLO,
                        HelloMessage(device="Phone-IPv6", width=1280, height=720, fps=30).to_bytes(),
                    )
                )
                assert hello_ev.wait(timeout=2.0)
            finally:
                cli6.close()
            assert [h.device for h in hellos] == ["Phone-IPv4", "Phone-IPv6"]
        else:
            assert [h.device for h in hellos] == ["Phone-IPv4"]
    finally:
        srv.stop()


def test_dual_stack_rejects_ipv4_wildcard_port_conflict() -> None:
    busy = VcamTcpServer(host="0.0.0.0", port=0, enable_udp=False)
    busy_port = busy.start()
    try:
        dual = VcamTcpServer(host="::", port=busy_port, enable_udp=False)
        with pytest.raises(OSError):
            dual.start()
        assert not dual.is_running
    finally:
        busy.stop()


