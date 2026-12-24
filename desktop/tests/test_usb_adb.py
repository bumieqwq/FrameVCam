"""Unit tests for ADB 5037 wire protocol, USB device classification, hotplug monitor, and ADB fetcher."""

from __future__ import annotations

import hashlib
import importlib.util
import io
from pathlib import Path
import socket
import sys
import threading
import time
import zipfile

import pytest

from vcam_desktop.net.adb_protocol import AdbProtocolError, AdbSocketClient, encode_adb_command
from vcam_desktop.net.usb_adb import (
    AdbDeviceMonitor,
    _FRIENDLY_NAME_CACHE,
    _parse_friendly_props,
    format_no_device_diagnostic,
    list_adb_devices,
    parse_adb_devices,
    select_preferred_device,
    setup_usb_reverse,
)

SAMPLE_MIXED_DEVICES = """\
List of devices attached
emulator-5554          device product:sdk_gphone64_x86_64 model:sdk_gphone64_x86_64 device:emu64xa transport_id:1
127.0.0.1:16384        device product:mumu_x86_64 model:MuMu_Player device:mumu transport_id:2
192.168.1.55:38921     device product:phone_wifi model:PhoneWifi device:wifi_dev transport_id:3
adb-USB0001-xyz._adb-tls-connect._tcp device product:phone_tls model:PhoneTLS transport_id:4
USB0001                device product:demo_prod model:ModelX1 device:demo_dev usb:1-2 transport_id:5
"""

SAMPLE_UNAUTH = """\
List of devices attached
USB0002                unauthorized transport_id:2
"""

SAMPLE_OFFLINE = """\
List of devices attached
USB0003                offline transport_id:3
"""


class _MockAdbServer:
    """Minimal in-process ADB daemon speaking the 4-hex-byte wire protocol on an ephemeral port."""

    def __init__(self, device_listing: str) -> None:
        self.device_listing = device_listing
        self.reverse_calls: list[tuple[str, str]] = []
        self.track_snapshots: list[str] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port = int(self._sock.getsockname()[1])
        self._running = True
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._running = False
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.5)

    def _read_exact(self, conn: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                return b""
            buf.extend(chunk)
        return bytes(buf)

    def _read_cmd(self, conn: socket.socket) -> str | None:
        hdr = self._read_exact(conn, 4)
        if len(hdr) < 4:
            return None
        ln = int(hdr.decode("ascii"), 16)
        body = self._read_exact(conn, ln)
        return body.decode("utf-8")

    @staticmethod
    def _send_lp(conn: socket.socket, text: str) -> None:
        raw = text.encode("utf-8")
        conn.sendall(f"{len(raw):04x}".encode("ascii") + raw)

    def _serve(self) -> None:
        while self._running:
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        selected_serial = ""
        try:
            conn.settimeout(2.0)
            while self._running:
                cmd = self._read_cmd(conn)
                if cmd is None:
                    break
                if cmd == "host:version":
                    conn.sendall(b"OKAY")
                    self._send_lp(conn, "0029")
                    break
                if cmd == "host:devices-l":
                    conn.sendall(b"OKAY")
                    self._send_lp(conn, self.device_listing)
                    break
                if cmd == "host:track-devices-l":
                    conn.sendall(b"OKAY")
                    for snap in self.track_snapshots:
                        self._send_lp(conn, snap)
                        time.sleep(0.05)
                    while self._running:
                        time.sleep(0.05)
                    break
                if cmd.startswith("host:transport:"):
                    selected_serial = cmd.split("host:transport:", 1)[1]
                    conn.sendall(b"OKAY")
                    continue
                if cmd.startswith("reverse:forward:"):
                    spec = cmd.split("reverse:forward:", 1)[1]
                    self.reverse_calls.append((selected_serial, spec))
                    conn.sendall(b"OKAYOKAY")
                    break
                if cmd.startswith("reverse:killforward:"):
                    spec = cmd.split("reverse:killforward:", 1)[1]
                    self.reverse_calls.append((selected_serial, f"remove:{spec}"))
                    conn.sendall(b"OKAYOKAY")
                    break
                if cmd.startswith("shell:getprop"):
                    conn.sendall(b"OKAY")
                    conn.sendall(b"Galaxy Demo Ultra\n\nDemoBrand\nModelX1\n")
                    break
                conn.sendall(b"FAIL")
                self._send_lp(conn, f"unknown cmd: {cmd}")
                break
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


def test_parse_and_classify_usb_vs_wifi_vs_emulator() -> None:
    devices = parse_adb_devices(SAMPLE_MIXED_DEVICES)
    assert len(devices) == 5

    by_serial = {d.serial: d for d in devices}
    assert by_serial["emulator-5554"].transport_kind == "emulator"
    assert by_serial["127.0.0.1:16384"].transport_kind == "emulator"
    assert by_serial["192.168.1.55:38921"].transport_kind == "wifi_adb"
    assert by_serial["adb-USB0001-xyz._adb-tls-connect._tcp"].transport_kind == "wifi_adb"
    assert by_serial["USB0001"].transport_kind == "usb"
    assert by_serial["USB0001"].is_usb_physical is True

    # Must strictly prefer physical USB phone even when emulators & Wi-Fi ADB appear earlier
    chosen = select_preferred_device(devices)
    assert chosen is not None
    assert chosen.serial == "USB0001"

    explicit = select_preferred_device(devices, serial="emulator-5554")
    assert explicit is not None
    assert explicit.serial == "emulator-5554"


def test_diagnostics_for_unauthorized_and_offline() -> None:
    unauth = parse_adb_devices(SAMPLE_UNAUTH)
    assert select_preferred_device(unauth) is None
    assert "未授权" in format_no_device_diagnostic(unauth)

    offline = parse_adb_devices(SAMPLE_OFFLINE)
    assert select_preferred_device(offline) is None
    assert "offline" in format_no_device_diagnostic(offline)


def test_parse_friendly_props_priority() -> None:
    assert _parse_friendly_props("Demo Pro Max\n\nAcme\nAC-900\n") == "Demo Pro Max"
    assert _parse_friendly_props("\nMarketing Name\nAcme\nAC-900\n") == "Marketing Name"
    assert _parse_friendly_props("\n\nAcme\nAC-900\n") == "Acme AC-900"
    assert _parse_friendly_props("\n\nAcme\nAcme X1\n") == "Acme X1"


def test_adb_socket_client_and_setup_usb_reverse_mock_5037() -> None:
    _FRIENDLY_NAME_CACHE.pop("USB0001", None)
    srv = _MockAdbServer(
        "emulator-5554          device product:sdk_gphone model:sdk_gphone transport_id:1\n"
        "USB0001                device product:demo_prod model:ModelX1 usb:1-2 transport_id:2\n"
    )
    try:
        assert encode_adb_command("host:version") == b"000chost:version"
        client = AdbSocketClient(port=srv.port)
        assert client.is_server_running() is True
        assert client.server_version() == 41

        ok, devices, err = list_adb_devices(port=srv.port, enrich_names=True)
        assert ok is True and err == ""
        assert len(devices) == 2
        usb_dev = next(d for d in devices if d.serial == "USB0001")
        assert usb_dev.friendly_name == "Galaxy Demo Ultra"
        assert "Galaxy Demo Ultra" in usb_dev.display_name

        rev_ok, msg, target = setup_usb_reverse(9000, adb_port=srv.port)
        assert rev_ok is True
        assert target is not None and target.serial == "USB0001"
        assert "Galaxy Demo Ultra" in msg
        assert ("USB0001", "tcp:9000;tcp:9000") in srv.reverse_calls

        rem_ok, _, _ = setup_usb_reverse(9000, serial="USB0001", remove=True, adb_port=srv.port)
        assert rem_ok is True
        assert ("USB0001", "remove:tcp:9000") in srv.reverse_calls
    finally:
        srv.close()


def test_adb_device_monitor_hotplug_and_auto_reverse_restore() -> None:
    _FRIENDLY_NAME_CACHE.pop("USB0009", None)
    srv = _MockAdbServer("")
    srv.track_snapshots = [
        "USB0009                device model:ModelZ usb:1-4 transport_id:9\n",
        "",  # Simulated brief USB cable unplug
        "USB0009                device model:ModelZ usb:1-4 transport_id:10\n",  # Replug!
    ]
    seen_counts: list[int] = []
    restored: list[tuple[str, int]] = []
    done = threading.Event()

    def _on_changed(devs):
        seen_counts.append(len(devs))

    def _on_restored(dev, port):
        restored.append((dev.serial, port))
        done.set()

    mon = AdbDeviceMonitor(
        on_devices_changed=_on_changed,
        on_reverse_restored=_on_restored,
        adb_port=srv.port,
    )
    mon.set_auto_reverse("USB0009", 9123)
    try:
        mon.start()
        assert done.wait(timeout=3.0), f"Expected auto-reverse restore; seen={seen_counts}, calls={srv.reverse_calls}"
        assert ("USB0009", 9123) in restored
        assert ("USB0009", "tcp:9123;tcp:9123") in srv.reverse_calls
    finally:
        mon.stop()
        srv.close()


def test_fetch_adb_sha256_and_minimal_extract(tmp_path: Path) -> None:
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "fetch_adb.py"
    spec_mod = importlib.util.spec_from_file_location("fetch_adb", script_path)
    assert spec_mod and spec_mod.loader
    mod = importlib.util.module_from_spec(spec_mod)
    sys.modules[spec_mod.name] = mod
    spec_mod.loader.exec_module(mod)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("platform-tools/adb.exe", b"MZ_FAKE_ADB")
        zf.writestr("platform-tools/AdbWinApi.dll", b"MZ_FAKE_API")
        zf.writestr("platform-tools/AdbWinUsbApi.dll", b"MZ_FAKE_USB")
        zf.writestr("platform-tools/NOTICE.txt", b"Apache-2.0 NOTICE")
        zf.writestr("platform-tools/fastboot.exe", b"SHOULD_NOT_EXTRACT")
    zip_bytes = buf.getvalue()
    good_sha = hashlib.sha256(zip_bytes).hexdigest()

    mod.verify_sha256(zip_bytes, good_sha)
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        mod.verify_sha256(zip_bytes, "0" * 64)

    extracted = mod.extract_minimal_adb(zip_bytes, mod.SPECS["windows"], tmp_path)
    names = {p.name for p in extracted}
    assert names == {"adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll", "NOTICE.txt"}
    assert not (tmp_path / "fastboot.exe").exists()
