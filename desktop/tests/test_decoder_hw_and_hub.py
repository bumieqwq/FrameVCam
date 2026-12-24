"""Unit tests for Stage 1 HW decoder fallback, crop-before-rotate parity, FrameHub cache, and v1.x protocol."""

from __future__ import annotations

from fractions import Fraction
import struct
import threading
import time

import av
import numpy as np
from PIL import Image

from vcam_desktop.media.decoder import BaseH264Decoder, PyAvH264Decoder
from vcam_desktop.media.frame_hub import DecodeWorker, FrameHub
from vcam_desktop.media.pipeline import (
    CropRect,
    TransformConfig,
    apply_transform,
    convert_rgb_to_vcam_format,
    orient_frame,
)
from vcam_desktop.protocol.framing import (
    FrameParser,
    MsgType,
    pack_frame,
    pack_heartbeat_echo,
    parse_heartbeat_echo,
)


def _reference_apply_transform(frame_rgb: np.ndarray, cfg: TransformConfig) -> np.ndarray:
    """Legacy orient-then-crop implementation used as pixel-exact reference oracle."""
    oriented = orient_frame(frame_rgb, rotation_deg=cfg.rotation_deg, mirror_h=cfg.mirror_h)
    src_h, src_w = oriented.shape[:2]
    x0, y0, x1, y1 = cfg.crop.to_pixel_box(src_w, src_h)
    cropped = oriented[y0:y1, x0:x1]
    return np.ascontiguousarray(cropped)


def test_crop_before_rotate_exact_pixel_parity_all_orientations() -> None:
    rng = np.random.default_rng(42)
    src = rng.integers(0, 256, size=(120, 180, 3), dtype=np.uint8)
    crop = CropRect(x=0.13, y=0.22, w=0.55, h=0.47)

    for rot in (0, 90, 180, 270):
        for mirror in (False, True):
            ref = _reference_apply_transform(
                src,
                TransformConfig(crop=crop, rotation_deg=rot, mirror_h=mirror, out_width=64, out_height=64),
            )
            # Request exact cropped size so no resize interpolation difference occurs
            out_h, out_w = ref.shape[:2]
            actual = apply_transform(
                src,
                TransformConfig(
                    crop=crop,
                    rotation_deg=rot,
                    mirror_h=mirror,
                    out_width=out_w,
                    out_height=out_h,
                ),
            )
            assert actual.shape == ref.shape
            assert np.array_equal(actual, ref), f"Mismatch at rot={rot}, mirror={mirror}"


def test_convert_rgb_to_nv12_and_uyvy_shapes() -> None:
    rgb = np.full((120, 160, 3), (40, 120, 200), dtype=np.uint8)
    nv12 = convert_rgb_to_vcam_format(rgb, "nv12")
    assert nv12.dtype == np.uint8
    assert nv12.nbytes == 160 * 120 * 3 // 2

    uyvy = convert_rgb_to_vcam_format(rgb, "uyvy")
    assert uyvy.dtype == np.uint8
    assert uyvy.nbytes == 160 * 120 * 2


def test_pyav_decoder_hw_probe_and_real_decode() -> None:
    # Encode 5 frames of H.264 Annex-B
    enc = av.CodecContext.create("libx264", "w")
    enc.width, enc.height = 320, 240
    enc.pix_fmt = "yuv420p"
    enc.time_base = Fraction(1, 30)
    enc.gop_size = 15
    enc.options = {"preset": "ultrafast", "tune": "zerolatency", "x264-params": "repeat-headers=1:annexb=1:bframes=0"}
    enc.open()
    sps = bytes(enc.extradata or b"")

    encoded: list[bytes] = []
    for i in range(5):
        arr = np.full((240, 320, 3), (i * 40, 80, 160), dtype=np.uint8)
        vf = av.VideoFrame.from_ndarray(arr, format="rgb24").reformat(format="yuv420p")
        vf.pts = i
        for pkt in enc.encode(vf):
            if bytes(pkt):
                encoded.append(bytes(pkt))

    dec = PyAvH264Decoder(prefer_hw=True)
    dec.configure(sps, 320, 240)
    got = []
    for nalu in encoded:
        vf = dec.decode_video_frame(nalu)
        if vf is not None:
            got.append(vf)
    dec.close()

    assert len(got) >= 3
    assert got[-1].width == 320 and got[-1].height == 240


def test_frame_hub_caches_shared_transforms_and_zero_rgb_nv12() -> None:
    hub = FrameHub()
    rgb = np.full((240, 320, 3), (30, 180, 90), dtype=np.uint8)
    vf = av.VideoFrame.from_ndarray(rgb, format="rgb24").reformat(format="yuv420p")
    seq = hub.publish(rgb_frame=None, av_frame=vf, stream_rotation=0)
    assert seq == 1

    cfg = TransformConfig(out_width=320, out_height=240)
    _, nv12_1 = hub.get_output_for_vcam(cfg, "nv12")
    _, nv12_2 = hub.get_output_for_vcam(cfg, "nv12")
    assert nv12_1 is not None and nv12_2 is nv12_1
    assert nv12_1.nbytes == 320 * 240 * 3 // 2

    _, out1 = hub.get_output_rgb(cfg)
    _, out2 = hub.get_output_rgb(cfg)
    assert out1 is not None and out2 is out1
    hits, misses = hub.cache_stats
    assert hits >= 2 and misses >= 1


class _SlowStubDecoder(BaseH264Decoder):
    def __init__(self) -> None:
        self.received: list[bytes] = []
        self.configured: list[bytes] = []
        self.gate = threading.Event()

    def configure(self, sps_pps: bytes, width: int = 0, height: int = 0) -> None:
        self.configured.append(sps_pps)

    def decode(self, nalu_bytes: bytes) -> np.ndarray | None:
        self.gate.wait(timeout=1.0)
        self.received.append(nalu_bytes)
        return np.zeros((16, 16, 3), dtype=np.uint8)

    def reset(self) -> None:
        pass

    def close(self) -> None:
        pass


def test_decode_worker_preserves_config_and_keyframes_under_backpressure() -> None:
    dec = _SlowStubDecoder()
    hub = FrameHub()
    decoded_count = 0
    done = threading.Event()

    def _on_dec(_seq: int) -> None:
        nonlocal decoded_count
        decoded_count += 1
        if b"IDR_FINAL" in dec.received:
            done.set()

    worker = DecodeWorker(dec, hub, on_frame_decoded=_on_dec, max_queue=2)
    worker.start()
    try:
        worker.submit_config(b"SPS_PPS")
        worker.submit_frame(b"P0", 0, False)
        time.sleep(0.03)  # Let worker pick up P0 and block on gate
        worker.submit_frame(b"P1", 0, False)
        worker.submit_frame(b"P2", 0, False)
        worker.submit_frame(b"P3_SHOULD_DROP", 0, False)
        worker.submit_frame(b"IDR_FINAL", 90, True)
        dec.gate.set()
        assert done.wait(timeout=2.0)
        assert dec.configured == [b"SPS_PPS"]
        assert b"IDR_FINAL" in dec.received
        assert worker.dropped_frames >= 2
    finally:
        worker.stop()


def test_cursor_frame_parser_large_stream_and_heartbeat_echo() -> None:
    # Verify cursor compaction across > 128KB of frames
    parser = FrameParser()
    payload = b"A" * 5000
    wire = b"".join(pack_frame(MsgType.VIDEO_FRAME, payload) for _ in range(40))
    got = []
    for off in range(0, len(wire), 4096):
        got.extend(parser.feed(memoryview(wire)[off : off + 4096]))
    assert len(got) == 40
    assert all(p.payload == payload for p in got)
    assert parser.dropped_bytes == 0

    # Verify v1.x extended 12-byte heartbeat echo is backwards-compatible with 8B timestamp
    ts_ms = 1766543210123
    client_ts = struct.pack("!Q", ts_ms)
    echo_wire = pack_heartbeat_echo(client_ts, rx_loss_pct=3.4, rx_fps=59.8)
    pkts = parser.feed(echo_wire)
    assert len(pkts) == 1
    parsed_ts, rx_loss, rx_fps = parse_heartbeat_echo(pkts[0].payload)
    assert parsed_ts == ts_ms
    assert rx_loss == 3.4
    assert rx_fps == 59.8

    # Legacy 8B payload still parses cleanly with None telemetry
    leg_ts, leg_loss, leg_fps = parse_heartbeat_echo(client_ts)
    assert leg_ts == ts_ms and leg_loss is None and leg_fps is None
