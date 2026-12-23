"""End-to-end loopback test: Synthetic H.264 TCP Streamer -> VcamTcpServer -> PyAvH264Decoder."""

from __future__ import annotations

import threading
import time

import numpy as np

from vcam_desktop.media.decoder import PyAvH264Decoder
from vcam_desktop.media.test_source import SyntheticH264Streamer
from vcam_desktop.net.server import ClientCallbacks, VcamTcpServer
from vcam_desktop.protocol import ControlCommand, HelloMessage


def test_end_to_end_tcp_h264_streaming_and_decoding() -> None:
    decoder = PyAvH264Decoder(prefer_hw=False)
    decoded_frames: list[np.ndarray] = []
    hello_received: list[HelloMessage] = []
    got_enough = threading.Event()

    def on_hello(msg: HelloMessage) -> None:
        hello_received.append(msg)

    def on_config(data: bytes) -> None:
        decoder.configure(data)

    def on_frame(data: bytes, rotation_deg: int, is_keyframe: bool) -> None:
        rgb = decoder.decode(data)
        if rgb is not None:
            decoded_frames.append(rgb)
            if len(decoded_frames) >= 5:
                got_enough.set()

    server = VcamTcpServer(
        host="127.0.0.1",
        port=0,  # ephemeral port
        callbacks=ClientCallbacks(
            on_hello=on_hello,
            on_video_config=on_config,
            on_video_frame=on_frame,
        ),
    )
    port = server.start()
    streamer = SyntheticH264Streamer(host="127.0.0.1", port=port, width=320, height=180, fps=20)
    try:
        streamer.start()
        assert got_enough.wait(timeout=8.0), "Timed out waiting for decoded H.264 frames over TCP"
        assert len(hello_received) == 1
        assert hello_received[0].codec == "h264"
        assert decoded_frames[0].shape == (180, 320, 3)
        assert decoded_frames[0].dtype == np.uint8
        # Verify frames actually animate (not blank black)
        assert int(decoded_frames[-1].mean()) > 5

        # Now test live hot-reconfig over the SAME TCP connection (320x180 -> 640x360)
        got_reconfigured = threading.Event()
        reconfigured_shapes: list[tuple[int, int]] = []

        orig_on_hello = on_hello
        def on_hello_2(msg: HelloMessage) -> None:
            orig_on_hello(msg)
            if (msg.width, msg.height) == (640, 360):
                decoder.reset()

        def on_frame_2(data: bytes, rotation_deg: int, is_keyframe: bool) -> None:
            rgb = decoder.decode(data)
            if rgb is not None and rgb.shape == (360, 640, 3):
                reconfigured_shapes.append((rgb.shape[1], rgb.shape[0]))
                got_reconfigured.set()

        server._callbacks.on_hello = on_hello_2
        server._callbacks.on_video_frame = on_frame_2
        assert server.send_control(ControlCommand.set_stream_config(640, 360, 30, 4000))
        assert got_reconfigured.wait(timeout=8.0), "Timed out waiting for hot-reconfigured 640x360 frame"
        assert (640, 360) in reconfigured_shapes
    finally:
        streamer.stop()
        server.stop()
        decoder.close()
        time.sleep(0.05)
