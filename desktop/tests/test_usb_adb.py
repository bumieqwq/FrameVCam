"""Unit tests for ADB USB wired reverse-tunnel parsing and physical device auto-selection."""

from __future__ import annotations

from vcam_desktop.net.usb_adb import parse_adb_devices, select_preferred_device


SAMPLE_MULTI_DEVICE = """\
List of devices attached
emulator-5554          device product:sdk_gphone64_x86_64 model:sdk_gphone64_x86_64 device:emu64xa transport_id:1
DEVICE001               device product:demo_device model:DemoPhone device:demo_device transport_id:2
"""

SAMPLE_UNAUTH = """\
List of devices attached
DEVICE001               unauthorized transport_id:2
"""


def test_parse_adb_devices_and_prefer_physical() -> None:
    devices = parse_adb_devices(SAMPLE_MULTI_DEVICE)
    assert len(devices) == 2
    assert devices[0].serial == "emulator-5554"
    assert devices[0].is_emulator is True
    assert devices[1].serial == "DEVICE001"
    assert devices[1].model == "DemoPhone"
    assert devices[1].is_emulator is False

    chosen = select_preferred_device(devices)
    assert chosen is not None
    assert chosen.serial == "DEVICE001"

    explicit = select_preferred_device(devices, serial="emulator-5554")
    assert explicit is not None
    assert explicit.serial == "emulator-5554"


def test_select_preferred_device_ignores_unauthorized() -> None:
    devices = parse_adb_devices(SAMPLE_UNAUTH)
    assert len(devices) == 1
    assert devices[0].state == "unauthorized"
    assert select_preferred_device(devices) is None
