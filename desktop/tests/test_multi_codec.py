"""Gate 2 unit tests: multi-codec probing, capability intersection, HEVC decode & TS 0x24 muxing, and fallback."""

from __future__ import annotations

from fractions import Fraction
import json

import av
import numpy as np

from vcam_desktop.media.codec_probe import (
    DesktopCodecCapability,
    build_codec_intersection,
    probe_desktop_codecs,
    select_auto_codec,
)
from vcam_desktop.media.decoder import PyAvH264Decoder
from vcam_desktop.net.obs_stream_server import RawH264TsMuxer
from vcam_desktop.protocol.messages import (
    CodecCapabilityInfo,
    ControlCommand,
    DeviceCapabilities,
    HelloMessage,
    StatusMessage,
)


def test_auto_codec_intersection_policy_across_hardware_profiles() -> None:
    phone_h264_hevc = [
        CodecCapabilityInfo("h264", hw_encode=True, max_width=3840, max_height=2160),
        CodecCapabilityInfo("hevc", hw_encode=True, max_width=3840, max_height=2160),
    ]
    win_hw_desktop = {
        "h264": DesktopCodecCapability("h264", True, True, "d3d11va", True),
        "hevc": DesktopCodecCapability("hevc", True, True, "d3d11va", True),
        "av1": DesktopCodecCapability("av1", True, False, "software", False),
    }
    old_mac_sw_hevc = {
        "h264": DesktopCodecCapability("h264", True, True, "videotoolbox", True),
        "hevc": DesktopCodecCapability("hevc", True, False, "software", True),
        "av1": DesktopCodecCapability("av1", True, False, "software", False),
    }

    # Both HW -> auto selects HEVC for 1080p/4K or wireless UDP
    assert (
        select_auto_codec(phone_h264_hevc, win_hw_desktop, width=1920, height=1080, fps=60, active_transport="udp")
        == "hevc"
    )
    # Old Intel Mac without HW HEVC -> stays on H.264 to protect CPU
    assert (
        select_auto_codec(phone_h264_hevc, old_mac_sw_hevc, width=1920, height=1080, fps=60, active_transport="udp")
        == "h264"
    )
    # Rejected HEVC during session -> falls back to H.264
    assert (
        select_auto_codec(
            phone_h264_hevc,
            win_hw_desktop,
            width=3840,
            height=2160,
            fps=60,
            rejected_codecs={"hevc"},
        )
        == "h264"
    )

    # UI intersection hides AV1 when phone has no HW AV1 encoder
    opts = build_codec_intersection(phone_h264_hevc, win_hw_desktop)
    names = [o.name for o in opts]
    assert names == ["h264", "hevc"]
    assert all(o.enabled for o in opts)
    hevc_opt = next(o for o in opts if o.name == "hevc")
    assert hevc_opt.recommended is True and "D3D11VA硬解" in hevc_opt.label

    # When phone DOES expose HW AV1, AV1 appears with /raw.ts warning
    phone_with_av1 = [*phone_h264_hevc, CodecCapabilityInfo("av1", hw_encode=True, max_width=3840, max_height=2160)]
    opts_av1 = build_codec_intersection(phone_with_av1, win_hw_desktop)
    av1_opt = next(o for o in opts_av1 if o.name == "av1")
    assert av1_opt.enabled is True and av1_opt.raw_ts_supported is False and "/raw.ts" in av1_opt.label


def test_desktop_codec_probe_and_protocol_serialization() -> None:
    caps = probe_desktop_codecs()
    assert "h264" in caps and caps["h264"].supported is True
    assert "hevc" in caps

    hello = HelloMessage(
        device="DemoPhone",
        width=1920,
        height=1080,
        fps=60,
        codec="hevc",
        codec_mode="manual",
        capabilities=DeviceCapabilities(
            codecs=[
                CodecCapabilityInfo("h264", True, 3840, 2160, True),
                CodecCapabilityInfo("hevc", True, 3840, 2160, True),
            ]
        ),
    )
    parsed = HelloMessage.from_bytes(hello.to_bytes())
    assert parsed.codec == "hevc"
    assert parsed.codec_mode == "manual"
    assert parsed.capabilities is not None
    assert [c.name for c in parsed.capabilities.codecs] == ["h264", "hevc"]

    st = StatusMessage(codec="hevc", codec_mode="manual", fps=60.0)
    st_parsed = StatusMessage.from_bytes(st.to_bytes())
    assert st_parsed.codec == "hevc" and st_parsed.codec_mode == "manual"

    cmd = ControlCommand.set_codec("manual", "h265")
    obj = json.loads(cmd.to_bytes().decode("utf-8"))
    assert obj == {"cmd": "set_codec", "mode": "manual", "codec": "hevc"}


def test_hevc_end_to_end_decode_and_mpegts_0x24_muxing() -> None:
    # Verify MPEG-TS muxer writes stream_type 0x24 for HEVC and 0x1B for H.264
    ts_hevc = RawH264TsMuxer(codec="hevc")
    assert ts_hevc.stream_type == 0x24
    vps_sps_pps = b"\x00\x00\x00\x01\x40\x01\x0c\x01\x00\x00\x00\x01\x42\x01\x01\x00\x00\x00\x01\x44\x01\xc1"
    idr_hevc = b"\x00\x00\x00\x01\x26\x01" + b"\xCD" * 400
    pkt_bytes = ts_hevc.mux_access_unit(idr_hevc, is_keyframe=True, sps_pps=vps_sps_pps)
    assert len(pkt_bytes) > 0 and len(pkt_bytes) % 188 == 0
    for i in range(0, len(pkt_bytes), 188):
        assert pkt_bytes[i] == 0x47
    # PMT is the second 188B packet and must contain stream_type 0x24
    pmt_pkt = pkt_bytes[188:376]
    assert b"\x24\xe1\x00" in pmt_pkt

    # Real HEVC encode -> PyAvH264Decoder(codec_name="hevc") decode roundtrip
    if "libx265" not in av.codecs_available:
        return
    enc = av.CodecContext.create("libx265", "w")
    enc.width, enc.height = 320, 240
    enc.pix_fmt = "yuv420p"
    enc.time_base = Fraction(1, 30)
    enc.gop_size = 15
    enc.options = {"preset": "ultrafast", "tune": "zerolatency", "x265-params": "log-level=none:repeat-headers=1:bframes=0"}
    enc.open()
    cfg = bytes(enc.extradata or b"")

    encoded: list[bytes] = []
    for i in range(5):
        arr = np.full((240, 320, 3), (30 + i * 35, 100, 180), dtype=np.uint8)
        vf = av.VideoFrame.from_ndarray(arr, format="rgb24").reformat(format="yuv420p")
        vf.pts = i
        for p in enc.encode(vf):
            if bytes(p):
                encoded.append(bytes(p))

    dec = PyAvH264Decoder(prefer_hw=True, codec_name="hevc")
    dec.configure(cfg, 320, 240)
    decoded = [f for nalu in encoded if (f := dec.decode_video_frame(nalu)) is not None]
    dec.close()
    assert len(decoded) >= 3
    assert decoded[-1].width == 320 and decoded[-1].height == 240


def test_hot_switch_stale_packets_never_downgrade_hw_decoder() -> None:
    """Issue #1 regression: stale H.264 packets arriving after switching to HEVC must NOT poison HW decode."""
    if "libx265" not in av.codecs_available:
        return
    enc = av.CodecContext.create("libx265", "w")
    enc.width, enc.height = 320, 240
    enc.pix_fmt = "yuv420p"
    enc.time_base = Fraction(1, 30)
    enc.gop_size = 15
    enc.options = {"preset": "ultrafast", "tune": "zerolatency", "x265-params": "log-level=none:repeat-headers=1:bframes=0"}
    enc.open()
    cfg = bytes(enc.extradata or b"")
    hevc_pkts: list[bytes] = []
    for i in range(6):
        arr = np.full((240, 320, 3), (40 + i * 25, 110, 170), dtype=np.uint8)
        vf = av.VideoFrame.from_ndarray(arr, format="rgb24").reformat(format="yuv420p")
        vf.pts = i
        for p in enc.encode(vf):
            if bytes(p):
                hevc_pkts.append(bytes(p))

    dec = PyAvH264Decoder(prefer_hw=True, codec_name="h264")
    had_hw = dec.is_hwaccel
    dec.set_codec("hevc")
    was_hw_hevc = dec.is_hwaccel

    # Feed 5 stale H.264 SPS/IDR/P packets before HEVC config arrives
    stale_h264_sps = b"\x00\x00\x00\x01\x67\x42\xc0\x1e\xaa\xbb"
    stale_h264_idr = b"\x00\x00\x00\x01\x65\x88\x84\x21\x11\x22"
    stale_h264_p = b"\x00\x00\x00\x01\x41\x9a\x22\x10\x33\x44"
    dec.configure(stale_h264_sps)
    for stale in (stale_h264_idr, stale_h264_p, stale_h264_p, stale_h264_idr, stale_h264_p):
        assert dec.decode_video_frame(stale) is None

    # Must STILL be hardware-accelerated (no false fallback to sw(hevc))!
    if was_hw_hevc:
        assert dec.is_hwaccel is True, f"False HW->SW downgrade triggered: {dec.active_backend}"
    dec.configure(cfg, 320, 240)
    decoded = [f for nalu in hevc_pkts if (f := dec.decode_video_frame(nalu)) is not None]
    assert len(decoded) >= 4
    if was_hw_hevc:
        assert dec.is_hwaccel is True
    dec.close()
    _ = had_hw
