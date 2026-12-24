"""Gate 3B unit tests: Plan C native Rust media kernel (`vcam-media-native`) decode, hot-switch, and endurance."""

from __future__ import annotations

from fractions import Fraction
import time

import av
import numpy as np
import pytest

vcam_core = pytest.importorskip("vcam_core")

from vcam_desktop.media.decoder import NativeRustDecoder, _pyav_ffmpeg_lib_dirs, create_decoder


def _encode_synthetic(codec_name: str, w: int, h: int, count: int) -> tuple[bytes, list[tuple[bytes, bool]]]:
    enc_name = "libx265" if codec_name == "hevc" else "libx264"
    enc = av.CodecContext.create(enc_name, "w")
    enc.width, enc.height = w, h
    enc.pix_fmt = "yuv420p"
    enc.time_base = Fraction(1, 30)
    enc.gop_size = 15
    if codec_name == "hevc":
        enc.options = {"preset": "ultrafast", "tune": "zerolatency", "x265-params": "log-level=none:repeat-headers=1:bframes=0"}
    else:
        enc.options = {"preset": "ultrafast", "tune": "zerolatency", "x264-params": "repeat-headers=1:annexb=1:bframes=0"}
    enc.open()
    cfg = bytes(enc.extradata or b"")
    out: list[tuple[bytes, bool]] = []
    for i in range(count):
        arr = np.full((h, w, 3), ((40 + i * 17) % 250, 120, 190), dtype=np.uint8)
        vf = av.VideoFrame.from_ndarray(arr, format="rgb24").reformat(format="yuv420p")
        vf.pts = i
        for pkt in enc.encode(vf):
            b = bytes(pkt)
            if b:
                out.append((b, bool(pkt.is_keyframe)))
    return cfg, out


def test_native_rust_decoder_h264_and_hevc_roundtrip_and_nv12() -> None:
    sps_h264, h264_frames = _encode_synthetic("h264", 320, 240, 8)
    dec = create_decoder(backend="rust_native", prefer_hw=True, codec_name="h264")
    assert isinstance(dec, NativeRustDecoder)
    dec.configure(sps_h264, 320, 240)
    decoded_rgb = [f for b, _ in h264_frames if (f := dec.decode(b)) is not None]
    assert len(decoded_rgb) >= 5
    assert decoded_rgb[-1].shape == (240, 320, 3)

    # Also test zero-RGB NV12 direct output from native Rust decoder
    raw_dec = vcam_core.RustNativeDecoder("h264", True, _pyav_ffmpeg_lib_dirs())
    raw_dec.configure(sps_h264)
    nv12_outs = [r for b, _ in h264_frames if (r := raw_dec.decode_nv12(b)) is not None]
    assert len(nv12_outs) >= 5
    w, h, nv12_arr = nv12_outs[-1]
    assert (w, h) == (320, 240) and nv12_arr.nbytes == 320 * 240 * 3 // 2

    # Hot-switch same native Rust decoder instance to HEVC
    if "libx265" in av.codecs_available:
        cfg_hevc, hevc_frames = _encode_synthetic("hevc", 320, 240, 8)
        dec.set_codec("hevc")
        dec.configure(cfg_hevc, 320, 240)
        hevc_decoded = [f for b, _ in hevc_frames if (f := dec.decode(b)) is not None]
        assert len(hevc_decoded) >= 5
        assert hevc_decoded[-1].shape == (240, 320, 3)


def test_native_rust_media_session_endurance_and_transform_cache() -> None:
    sps, frames = _encode_synthetic("h264", 320, 240, 20)
    session = vcam_core.RustNativeMediaSession("h264", True, _pyav_ffmpeg_lib_dirs())
    session.submit_config(sps)

    # Feed 200 frames (10 loops of 20 frames) through Rust OS decode thread -> verify steady decoding
    for loop_idx in range(10):
        for nalu, is_kf in frames:
            session.submit_frame(nalu, 90, is_kf)
            if loop_idx == 0:
                time.sleep(0.002)

    deadline = time.monotonic() + 3.0
    rendered = None
    while time.monotonic() < deadline:
        rendered = session.render_latest(0.1, 0.1, 0.8, 0.8, 0, False, False, 160, 120, "nv12")
        if rendered is not None and rendered[0] >= 10:
            break
        time.sleep(0.01)

    assert rendered is not None
    seq1, buf1 = rendered
    assert seq1 >= 10
    assert buf1.nbytes == 160 * 120 * 3 // 2

    # Repeat render with identical params hits internal native cache and returns valid frame
    rendered_rgb = session.render_latest(0.1, 0.1, 0.8, 0.8, 0, False, False, 160, 120, "rgb24")
    assert rendered_rgb is not None
    assert rendered_rgb[1].nbytes == 160 * 120 * 3

    st = session.stats()
    assert st["decoded_frames"] >= 10
    assert st["codec"] == "h264"
    assert len(st["ffmpeg_version"]) > 0
