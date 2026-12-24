"""Regression tests for disconnect empty-state clearing, generation fences, and UDP session invalidation."""

from __future__ import annotations

import os
import socket
import threading
import time

import numpy as np
from PySide6.QtWidgets import QApplication

from vcam_desktop.config import AppConfig
from vcam_desktop.media import CropRect, DecodeWorker, FrameHub, TransformConfig
from vcam_desktop.net.udp_media import UdpMediaServer, fragment_udp_frame, pack_udp_probe
from vcam_desktop.protocol import HelloMessage
from vcam_desktop.protocol.framing import encode_rotation_flags
from vcam_desktop.ui.clean_feed_window import CleanFeedWindow
from vcam_desktop.ui.main_window import MainWindow

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _app() -> QApplication:
    inst = QApplication.instance()
    return inst if isinstance(inst, QApplication) else QApplication([])


def test_frame_hub_generation_fence_rejects_stale_publish() -> None:
    hub = FrameHub()
    g0 = hub.generation
    frame = np.full((180, 320, 3), 120, dtype=np.uint8)

    assert hub.publish_if_generation(g0, rgb_frame=frame, av_frame=None, stream_rotation=0) is not None
    assert hub.latest_meta()[1] == (320, 180)

    g1 = hub.clear()
    assert g1 > g0
    assert hub.latest_meta()[1] is None

    # Stale publish from previous generation must be dropped atomically
    assert hub.publish_if_generation(g0, rgb_frame=frame, av_frame=None, stream_rotation=0) is None
    assert hub.latest_meta()[1] is None
    cfg = TransformConfig(crop=CropRect(), out_width=320, out_height=180)
    assert hub.get_output_rgb(cfg)[1] is None

    # Publish with current generation succeeds
    assert hub.publish_if_generation(g1, rgb_frame=frame, av_frame=None, stream_rotation=0) is not None
    assert hub.latest_meta()[1] == (320, 180)


def test_decode_worker_submit_reset_drops_in_flight_slow_decode() -> None:
    """A frame already inside decode_video_frame when disconnect/reset fires must never re-populate FrameHub."""
    entered = threading.Event()
    release = threading.Event()

    class _SlowDummyDecoder:
        def configure(self, _data: bytes) -> None:
            return None

        def reset(self) -> None:
            return None

        def decode_video_frame(self, _payload: bytes):
            entered.set()
            release.wait(timeout=3.0)
            return np.full((180, 320, 3), 200, dtype=np.uint8)

    hub = FrameHub()
    decoded_seqs: list[int] = []
    worker = DecodeWorker(_SlowDummyDecoder(), hub, on_frame_decoded=decoded_seqs.append)
    worker.start()
    try:
        worker.submit_frame(b"\x00\x00\x00\x01\x65fake", rotation_deg=0, is_keyframe=True)
        assert entered.wait(timeout=2.0), "Slow decoder did not start decoding"

        # Disconnect happens mid-decode -> advances FrameHub generation and clears hub
        worker.submit_reset()
        assert hub.latest_meta()[1] is None

        # Slow decoder now finishes and returns a stale frame -> generation fence must drop it!
        release.set()
        time.sleep(0.12)

        assert hub.latest_meta()[1] is None
        assert decoded_seqs == []
    finally:
        release.set()
        worker.stop()


def test_udp_media_server_clear_session_drops_trailing_packets_and_probes() -> None:
    received: list[tuple[bytes, int, bool]] = []
    srv = UdpMediaServer(
        on_video_frame=lambda payload, rot, kf: received.append((payload, rot, kf)),
    )
    port = srv.start("127.0.0.1", 0)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(0.25)
    try:
        srv.set_session(1234)
        flags = encode_rotation_flags(0, keyframe=True)
        for pkt in fragment_udp_frame(1234, frame_seq=1, flags=flags, payload=b"hello"):
            sock.sendto(pkt, ("127.0.0.1", port))
        deadline = time.monotonic() + 1.0
        while not received and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(received) == 1

        # Invalidate session on TCP disconnect
        srv.clear_session()
        received.clear()

        # Trailing media packet for old session must be dropped
        for pkt in fragment_udp_frame(1234, frame_seq=2, flags=flags, payload=b"stale"):
            sock.sendto(pkt, ("127.0.0.1", port))
        time.sleep(0.08)
        assert received == []

        # Trailing probe must NOT be echoed while inactive
        probe = pack_udp_probe(1234, 77)
        sock.sendto(probe, ("127.0.0.1", port))
        got_echo = False
        try:
            sock.recvfrom(64)
            got_echo = True
        except socket.timeout:
            got_echo = False
        assert got_echo is False
    finally:
        sock.close()
        srv.stop()


def test_main_window_disconnect_and_stop_clear_canvas_and_clean_feed() -> None:
    """Ending phone input or stopping server must immediately return canvas & CleanFeed to empty state."""
    _app()
    win = MainWindow(config=AppConfig(port=0))
    try:
        # Open opt-in CleanFeed window explicitly for testing
        win._clean_feed_win = CleanFeedWindow(width=320, height=180)
        win._clean_feed_win.show()

        # Simulate active connected phone pushing a frame
        win._on_hello(HelloMessage(device="TestPhone", width=320, height=180, fps=30, bitrate_kbps=6000))
        frame = np.full((180, 320, 3), 180, dtype=np.uint8)
        win._frame_hub.publish(rgb_frame=frame, av_frame=None, stream_rotation=0)
        win._on_ui_tick()

        assert win._canvas.has_frame is True
        assert win._clean_feed_win._qimage is not None

        # 1. Phone disconnects -> canvas, FrameHub, and CleanFeed must all clear immediately
        win._on_client_disconnected("127.0.0.1:50000")
        assert win._frame_hub.latest_meta()[1] is None
        assert win._canvas.has_frame is False
        assert win._clean_feed_win._qimage is None
        assert win._last_rendered_seq == -1
        assert "来源: -" in win._status_right.text() and "FPS: 0.0" in win._status_right.text()

        # Subsequent UI tick must NOT resurrect any frozen frame
        win._on_ui_tick()
        assert win._canvas.has_frame is False
        assert win._clean_feed_win._qimage is None

        # Late video frame callback with no connected peer must be ignored
        win._on_video_frame(b"\x00\x00\x00\x01\x65stale", 0, True)
        time.sleep(0.05)
        assert win._frame_hub.latest_meta()[1] is None

        # 2. Repopulate and test explicit input clear (_toggle_server stop path)
        win._on_hello(HelloMessage(device="TestPhone", width=320, height=180, fps=30, bitrate_kbps=6000))
        win._frame_hub.publish(rgb_frame=frame, av_frame=None, stream_rotation=0)
        win._on_ui_tick()
        assert win._canvas.has_frame is True

        win._clear_active_input_display()
        assert win._frame_hub.latest_meta()[1] is None
        assert win._canvas.has_frame is False
        assert win._clean_feed_win._qimage is None
    finally:
        win.close()
