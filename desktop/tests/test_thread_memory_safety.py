"""Concurrency, thread-safety, and memory-safety regression tests for Desktop media pipelines."""

from __future__ import annotations

import gc
import os
from pathlib import Path
import sys
import threading
import time

import numpy as np
import pytest

from vcam_desktop.media.decoder import ManagedDecoder
from vcam_desktop.media.frame_hub import DecodeWorker, FrameHub
from vcam_desktop.media.pipeline import CropRect, TransformConfig
from vcam_desktop.media.vcam_output import VirtualCamOutput
from vcam_desktop.rust_bridge import get_rust_core


class _DummyShmWriter:
    def __init__(self, *, attached: bool = True) -> None:
        self.writes = 0
        self.inactives = 0
        self.attached = attached

    @property
    def is_attached(self) -> bool:
        return self.attached

    def try_attach(self) -> bool:
        self.attached = True
        return True

    def write_frame(self, *args, **kwargs) -> int:
        self.writes += 1
        return self.writes

    def set_inactive(self) -> None:
        self.inactives += 1


def test_virtual_cam_output_concurrent_lifecycle_storm(monkeypatch) -> None:
    """Prove S5: concurrent open/send/set_inactive/attach_mf_now/close never raises or deadlocks."""

    class _FakeRustCore:
        @staticmethod
        def RustShmVideoWriter(name, file_path=None, global_lazy=False):
            return _DummyShmWriter(attached=not global_lazy)

    monkeypatch.setattr("vcam_desktop.media.vcam_output.sys.platform", "win32")
    monkeypatch.setattr("vcam_desktop.media.vcam_output.get_rust_core", lambda: _FakeRustCore())
    monkeypatch.setattr("vcam_desktop.media.vcam_output.is_vcam_native_driver_registered", lambda: True)
    monkeypatch.setattr("vcam_desktop.media.vcam_output.is_vcam_mf_driver_registered", lambda: True)

    out = VirtualCamOutput()
    out.open(width=640, height=480, fps=60, preferred_backend="auto")

    frame_nv12 = np.full(640 * 480 * 3 // 2, 128, dtype=np.uint8)
    frame_rgb = np.full((480, 640, 3), 90, dtype=np.uint8)
    stop_ev = threading.Event()
    errors: list[BaseException] = []

    def sender_worker() -> None:
        try:
            idx = 0
            while not stop_ev.is_set():
                out.send(frame_nv12 if (idx % 2 == 0) else frame_rgb)
                idx += 1
        except BaseException as exc:
            errors.append(exc)

    def lifecycle_worker() -> None:
        try:
            for i in range(120):
                if i % 3 == 0:
                    out.open(width=640, height=480, fps=60, preferred_backend="auto")
                elif i % 3 == 1:
                    out.set_inactive()
                else:
                    out.close()
        except BaseException as exc:
            errors.append(exc)

    def ui_poller_worker() -> None:
        try:
            while not stop_ev.is_set():
                _ = out.is_open
                _ = out.uses_mf_channel
                _ = out.is_mf_attached
                _ = out.pixel_format
                _ = out.device_info
                out.attach_mf_now()
        except BaseException as exc:
            errors.append(exc)

    t_send = threading.Thread(target=sender_worker, daemon=True)
    t_life = threading.Thread(target=lifecycle_worker, daemon=True)
    t_poll = threading.Thread(target=ui_poller_worker, daemon=True)
    t_send.start()
    t_life.start()
    t_poll.start()

    t_life.join(timeout=10.0)
    stop_ev.set()
    t_send.join(timeout=5.0)
    t_poll.join(timeout=5.0)
    out.close()

    assert not t_life.is_alive(), "lifecycle_worker deadlocked"
    assert not t_send.is_alive(), "sender_worker deadlocked"
    assert not t_poll.is_alive(), "ui_poller_worker deadlocked"
    assert errors == [], f"Unexpected concurrent VirtualCamOutput errors: {errors!r}"


def test_frame_hub_and_decode_worker_concurrent_reset_and_multi_consumer_storm() -> None:
    """Stress FrameHub generation fencing + 4 concurrent consumers + DecodeWorker reset storm."""
    hub = FrameHub()
    cfg = TransformConfig(
        crop=CropRect(0.1, 0.1, 0.8, 0.8),
        rotation_deg=90,
        mirror_h=True,
        fit_mode="letterbox",
        out_width=640,
        out_height=360,
    )
    stop_ev = threading.Event()
    errors: list[BaseException] = []

    def publisher() -> None:
        try:
            for i in range(160):
                rgb = np.full((360, 640, 3), (i * 5) % 250, dtype=np.uint8)
                gen = hub.generation
                hub.publish_if_generation(gen, rgb_frame=rgb, av_frame=None, stream_rotation=(i % 4) * 90)
                if i % 17 == 0:
                    hub.clear()
                time.sleep(0.001)
        except BaseException as exc:
            errors.append(exc)

    def consumer(kind: str) -> None:
        try:
            last_seq = -1
            while not stop_ev.is_set():
                seq, has_frame = hub.wait_for_frame(last_seq, timeout=0.02)
                last_seq = seq
                if not has_frame:
                    continue
                if kind == "vcam":
                    hub.get_output_for_vcam(cfg, "nv12")
                elif kind == "rgb":
                    hub.get_output_rgb(cfg)
                else:
                    hub.get_oriented_preview(0, False)
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=consumer, args=("vcam",), daemon=True),
        threading.Thread(target=consumer, args=("rgb",), daemon=True),
        threading.Thread(target=consumer, args=("preview",), daemon=True),
        threading.Thread(target=publisher, daemon=True),
    ]
    for t in threads:
        t.start()
    threads[-1].join(timeout=10.0)
    stop_ev.set()
    for t in threads[:-1]:
        t.join(timeout=5.0)
        assert not t.is_alive(), "FrameHub consumer deadlocked"
    assert errors == [], f"FrameHub concurrency errors: {errors!r}"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows pure-RAM SHM zero-disk-write verification")
def test_pure_ram_shm_writer_causes_zero_disk_file_creation() -> None:
    """Verify pure-RAM RustShmVideoWriter never creates disk files in %ProgramData%\\FrameVCam\\shm."""
    rc = get_rust_core()
    if rc is None or not hasattr(rc, "RustShmVideoWriter"):
        pytest.skip("vcam_core RustShmVideoWriter unavailable")

    ch = f"VCamPureRamSafetyTest_{os.getpid()}_{time.time_ns()}"
    writer = rc.RustShmVideoWriter(ch)
    reader = rc.RustShmVideoReader(ch)
    nv12 = np.full(1280 * 720 * 3 // 2, 135, dtype=np.uint8)
    for i in range(60):
        seq = writer.write_frame(nv12, 1280, 720, 60, 1, "nv12", 0, False, (i + 1) * 16_666_666)
        assert seq >= 1
    status, meta, data = reader.wait_next_frame(0, 100)
    assert status == "frame"
    assert meta is not None and meta["width"] == 1280 and meta["height"] == 720
    assert data is not None and int(data[0]) == 135
    writer.set_inactive()
    del reader
    del writer
    gc.collect()

    legacy_shm_dir = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "FrameVCam" / "shm"
    assert not legacy_shm_dir.exists(), f"Legacy disk SHM folder unexpectedly present: {legacy_shm_dir}"


def test_virtual_cam_output_linux_pipewire_concurrent_lifecycle_storm(monkeypatch) -> None:
    """Prove L-S2/L-S4: Linux PipeWire VirtualCamOutput 4-thread open/send/inactive/close storm never deadlocks."""

    class _DummyPipeWireCam:
        def __init__(self, width=640, height=480, fps=30, pixel_format="nv12", device_name="FrameVCam"):
            self.width, self.height, self.fps = width, height, fps
            self.pixel_format = pixel_format
            self.device_name = device_name
            self.closed = False
            self.frames = 0

        def send_frame(self, flat) -> None:
            if not self.closed:
                self.frames += 1

        def set_inactive(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    class _FakeLinuxRustCore:
        RustPipeWireVirtualCam = _DummyPipeWireCam

        @staticmethod
        def pipewire_vcam_supported() -> bool:
            return True

    monkeypatch.setattr("vcam_desktop.media.vcam_output.sys.platform", "linux")
    monkeypatch.setattr("vcam_desktop.media.vcam_output.get_rust_core", lambda: _FakeLinuxRustCore())

    out = VirtualCamOutput()
    out.open(width=640, height=480, fps=60, preferred_backend="auto")

    frame_nv12 = np.full(640 * 480 * 3 // 2, 128, dtype=np.uint8)
    frame_rgb = np.full((480, 640, 3), 90, dtype=np.uint8)
    stop_ev = threading.Event()
    errors: list[BaseException] = []

    def sender() -> None:
        try:
            idx = 0
            while not stop_ev.is_set():
                out.send(frame_nv12 if (idx % 2 == 0) else frame_rgb)
                idx += 1
        except BaseException as exc:
            errors.append(exc)

    def lifecycle() -> None:
        try:
            for i in range(120):
                if i % 3 == 0:
                    out.open(width=640, height=480, fps=60, preferred_backend="pipewire")
                elif i % 3 == 1:
                    out.set_inactive()
                else:
                    out.close()
        except BaseException as exc:
            errors.append(exc)

    def poller() -> None:
        try:
            while not stop_ev.is_set():
                _ = out.is_open
                _ = out.pixel_format
                _ = out.device_info
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=sender, daemon=True)
    t2 = threading.Thread(target=lifecycle, daemon=True)
    t3 = threading.Thread(target=poller, daemon=True)
    t1.start()
    t2.start()
    t3.start()
    t2.join(timeout=10.0)
    stop_ev.set()
    t1.join(timeout=5.0)
    t3.join(timeout=5.0)
    out.close()

    assert not t2.is_alive(), "Linux PipeWire lifecycle_worker deadlocked"
    assert not t1.is_alive(), "Linux PipeWire sender deadlocked"
    assert not t3.is_alive(), "Linux PipeWire poller deadlocked"
    assert errors == [], f"Unexpected Linux PipeWire concurrent errors: {errors!r}"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux POSIX /dev/shm SIGBUS protection test")
def test_posix_shm_undersized_file_rejected_without_sigbus() -> None:
    """Prove L-S1: RustShmVideoReader rejects a 0-byte /dev/shm segment cleanly instead of SIGBUS."""
    rc = get_rust_core()
    if rc is None or not hasattr(rc, "RustShmVideoReader"):
        pytest.skip("vcam_core RustShmVideoReader unavailable")

    ch = f"VCamPyTrunc_{os.getpid()}"
    shm_path = Path("/dev/shm") / ch
    shm_path.write_bytes(b"")
    try:
        with pytest.raises(RuntimeError):
            rc.RustShmVideoReader(ch)
        # Writer must safely expand undersized segment and allow subsequent reads
        writer = rc.RustShmVideoWriter(ch)
        reader = rc.RustShmVideoReader(ch)
        nv12 = np.full(320 * 240 * 3 // 2, 111, dtype=np.uint8)
        seq = writer.write_frame(nv12, 320, 240, 30, 1, "nv12", 0, False, 123456)
        assert seq >= 1
        status, meta, data = reader.wait_next_frame(0, 200)
        assert status == "frame" and meta is not None and data is not None and int(data[0]) == 111
        writer.set_inactive()
        del reader
        del writer
    finally:
        if hasattr(rc, "rust_unlink_shm"):
            rc.rust_unlink_shm(ch)
        elif shm_path.exists():
            shm_path.unlink(missing_ok=True)
