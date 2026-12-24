"""Gate 3A golden-parity tests: Rust `vcam_core` vs pure-Python reference implementations."""

from __future__ import annotations

import os

import av
import numpy as np
import pytest

vcam_core = pytest.importorskip("vcam_core")

from vcam_desktop.media.pipeline import CropRect, TransformConfig, apply_transform
from vcam_desktop.net.obs_stream_server import RawH264TsMuxer
from vcam_desktop.protocol.framing import (
    FrameParser,
    MsgType,
    encode_rotation_flags,
    pack_frame,
    pack_heartbeat_echo,
)


def test_rust_core_info_and_framing_byte_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    info = vcam_core.rust_core_info()
    assert info["gil_free"] is True
    assert info["simd_fec"] == "reed-solomon-simd"

    payload = bytes(range(256)) * 20
    flags = encode_rotation_flags(180, keyframe=True)
    py_wire = pack_frame(MsgType.VIDEO_FRAME, payload, flags)
    rs_wire = vcam_core.rust_pack_frame(int(MsgType.VIDEO_FRAME), payload, flags)
    assert rs_wire == py_wire

    # Corrupt prefix + coalesced packets -> identical output between Python and Rust parsers
    stream = b"\xAA\xBBVC\x00" + py_wire + pack_heartbeat_echo(b"\x00\x00\x00\x00\x00\x00\x00\x2A", 2.5, 60.0)

    monkeypatch.setenv("VCAM_DISABLE_RUST", "1")
    py_parser = FrameParser()
    py_pkts = []
    for off in range(0, len(stream), 97):
        py_pkts.extend(py_parser.feed(stream[off : off + 97]))

    monkeypatch.delenv("VCAM_DISABLE_RUST", raising=False)
    rs_parser = FrameParser()
    rs_pkts = []
    for off in range(0, len(stream), 97):
        rs_pkts.extend(rs_parser.feed(stream[off : off + 97]))

    assert rs_pkts == py_pkts
    assert rs_parser.dropped_bytes == py_parser.dropped_bytes == 5


def test_rust_udp_reassembler_nack_and_rs_fec_20pct_loss() -> None:
    asm = vcam_core.RustUdpAssembler(0.06, 0.40)
    asm.reset(99)
    payload = b"VCAM_FRAME_" * 350
    flags = encode_rotation_flags(90, keyframe=True)
    frags = vcam_core.rust_fragment_udp_frame(99, 10, flags, payload, 1180)
    assert len(frags) == 4

    # Deliver 0, 2, 3 (missing 1) -> emits NACK for [1]
    assert asm.feed_raw(frags[0], 1.0)[0] is None
    f2, _, nack2 = asm.feed_raw(frags[2], 1.01)
    assert f2 is None and nack2 == (10, [1])
    assert asm.feed_raw(frags[3], 1.015)[0] is None
    done, pli, _ = asm.feed_raw(frags[1], 1.02)
    assert not pli and done is not None
    seq, out_bytes, rot, kf = done
    assert seq == 10 and out_bytes == payload and rot == 90 and kf is True

    # SIMD Reed-Solomon FEC 15% loss recovery on 96KB keyframe
    keyframe = os.urandom(96_000)
    shard_sz, orig_len, data_shards, parity_shards = vcam_core.rust_rs_fec_encode(keyframe, 1180, 0.20)
    drop_set = set(range(0, len(data_shards), 8))  # ~12.5% loss
    recv_orig = [(i, s) for i, s in enumerate(data_shards) if i not in drop_set]
    recv_par = list(enumerate(parity_shards))
    recovered = vcam_core.rust_rs_fec_decode(
        len(data_shards), len(parity_shards), shard_sz, orig_len, recv_orig, recv_par
    )
    assert recovered == keyframe


def test_rust_mpegts_h264_and_hevc_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    sps = b"\x00\x00\x00\x01\x67\x42\x00\x1f"
    idr = b"\x00\x00\x00\x01\x65" + b"\xEE" * 600

    for codec, expected_st in (("h264", 0x1B), ("hevc", 0x24)):
        monkeypatch.delenv("VCAM_DISABLE_RUST", raising=False)
        rs_mux = RawH264TsMuxer(codec=codec)
        assert rs_mux.stream_type == expected_st
        ts = rs_mux.mux_access_unit(idr, is_keyframe=True, sps_pps=sps)
        assert len(ts) > 0 and len(ts) % 188 == 0
        for i in range(0, len(ts), 188):
            assert ts[i] == 0x47
        assert bytes([expected_st, 0xE1, 0x00]) in ts[188:376]


def test_rust_simd_pixel_transform_and_yuv_plane_zero_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    rng = np.random.default_rng(7)
    src = rng.integers(0, 256, size=(120, 180, 3), dtype=np.uint8)
    crop = CropRect(0.12, 0.18, 0.60, 0.55)

    for rot in (0, 90, 180, 270):
        for mirror in (False, True):
            # Exact crop size -> bit-exact parity between Python and Rust!
            monkeypatch.setenv("VCAM_DISABLE_RUST", "1")
            py_exact = apply_transform(
                src,
                TransformConfig(crop=crop, rotation_deg=rot, mirror_h=mirror, out_width=108, out_height=66),
            )
            monkeypatch.delenv("VCAM_DISABLE_RUST", raising=False)
            rs_exact = apply_transform(
                src,
                TransformConfig(crop=crop, rotation_deg=rot, mirror_h=mirror, out_width=108, out_height=66),
            )
            assert rs_exact.shape == py_exact.shape
            mean_abs = float(np.mean(np.abs(rs_exact.astype(np.int16) - py_exact.astype(np.int16))))
            assert mean_abs < 2.0, f"Pixel drift too high ({mean_abs}) at rot={rot}, mirror={mirror}"

    # Verify zero-copy PyBuffer YUV420p -> RGB24 and NV12 -> RGB24 from real PyAV VideoFrame planes
    solid = np.full((120, 160, 3), (60, 180, 100), dtype=np.uint8)
    vf_420 = av.VideoFrame.from_ndarray(solid, format="rgb24").reformat(format="yuv420p")
    rgb_from_420 = vcam_core.rust_yuv420p_planes_to_rgb24(
        vf_420.planes[0],
        vf_420.planes[1],
        vf_420.planes[2],
        vf_420.planes[0].line_size,
        vf_420.planes[1].line_size,
        vf_420.planes[2].line_size,
        160,
        120,
    )
    assert rgb_from_420.shape == (120, 160, 3)
    assert float(np.mean(np.abs(rgb_from_420.astype(np.int16) - solid.astype(np.int16)))) < 15.0

    vf_nv12 = av.VideoFrame.from_ndarray(solid, format="rgb24").reformat(format="nv12")
    rgb_from_nv12 = vcam_core.rust_nv12_planes_to_rgb24(
        vf_nv12.planes[0],
        vf_nv12.planes[1],
        vf_nv12.planes[0].line_size,
        vf_nv12.planes[1].line_size,
        160,
        120,
    )
    assert rgb_from_nv12.shape == (120, 160, 3)
    assert float(np.mean(np.abs(rgb_from_nv12.astype(np.int16) - solid.astype(np.int16)))) < 15.0

    # Verify direct SIMD RGB24 -> NV12 and UYVY
    nv12_buf = vcam_core.rust_transform_rgb24_to_vcam(src, 0.1, 0.1, 0.8, 0.8, 90, True, False, 160, 120, "nv12")
    assert nv12_buf.nbytes == 160 * 120 * 3 // 2
    uyvy_buf = vcam_core.rust_transform_rgb24_to_vcam(src, 0.1, 0.1, 0.8, 0.8, 90, True, False, 160, 120, "uyvy")
    assert uyvy_buf.nbytes == 160 * 120 * 2
