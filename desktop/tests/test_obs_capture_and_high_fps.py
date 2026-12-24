"""Unit tests for v0.7.0: high-FPS per-resolution capabilities, ObsStreamServer (/cropped.mjpg, /raw.ts, /cropped.ts, /view), and opt-in CleanFeedWindow."""

from __future__ import annotations

import io
import os
import sys
import threading
import time
import urllib.request

import av
import numpy as np
from PySide6.QtWidgets import QApplication

from vcam_desktop.config import AppConfig
from vcam_desktop.media.frame_hub import FrameHub
from vcam_desktop.net.obs_stream_server import (
    ObsStreamServer,
    RawH264TsMuxer,
    _FastJpegEncoder,
    _LowLatencyRawQueue,
)
from vcam_desktop.protocol import DeviceCapabilities, HelloMessage
from vcam_desktop.ui.clean_feed_window import CleanFeedWindow
from vcam_desktop.ui.main_window import MainWindow

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _app() -> QApplication:
    inst = QApplication.instance()
    return inst if isinstance(inst, QApplication) else QApplication([])


def test_per_resolution_high_fps_capabilities_roundtrip_and_ui_sync():
    _app()
    caps = DeviceCapabilities(
        resolutions=[(1280, 720), (1920, 1080), (3840, 2160)],
        fps=[24, 30, 60, 120, 240],
        fps_by_resolution={
            "1280x720": [24, 30, 60, 120, 240],
            "1920x1080": [24, 30, 60, 120],
            "3840x2160": [24, 30, 60],
        },
        bitrates_kbps=[2000, 4000, 6000, 10000, 16000, 20000, 30000, 40000],
    )
    msg = HelloMessage(
        device="Flagship Pro",
        width=1280,
        height=720,
        fps=240,
        bitrate_kbps=20000,
        capabilities=caps,
    )
    parsed = HelloMessage.from_bytes(msg.to_bytes())
    assert parsed.capabilities is not None
    assert parsed.capabilities.fps_for_resolution(1280, 720) == [24, 30, 60, 120, 240]
    assert parsed.capabilities.fps_for_resolution(3840, 2160) == [24, 30, 60]

    win = MainWindow(config=AppConfig(port=0))
    win._on_hello(parsed)
    fps_items_720 = [win._remote_fps_combo.itemData(i) for i in range(win._remote_fps_combo.count())]
    assert 240 in fps_items_720 and 120 in fps_items_720

    # Switch resolution to 4K -> FPS options dynamically narrow to [24, 30, 60] and clamp current FPS to 60
    win._select_combo_value(win._remote_res_combo, (3840, 2160))
    fps_items_4k = [win._remote_fps_combo.itemData(i) for i in range(win._remote_fps_combo.count())]
    assert fps_items_4k == [24, 30, 60]
    assert win._remote_fps_combo.currentData() == 60

    # Verify Clean Feed window is opt-in (NOT auto-opened)
    assert win._clean_feed_win is None
    win.close()


def test_raw_h264_mpegts_muxer_produces_valid_188_byte_packets():
    muxer = RawH264TsMuxer()
    sps_pps = b"\x00\x00\x00\x01\x67\x42\x00\x1f\x00\x00\x00\x01\x68\xce\x3c\x80"
    idr = b"\x00\x00\x00\x01\x65" + b"\xAB" * 500
    ts = muxer.mux_access_unit(idr, is_keyframe=True, sps_pps=sps_pps)
    assert len(ts) > 0 and len(ts) % 188 == 0
    # Every 188-byte TS packet starts with 0x47 sync byte
    for off in range(0, len(ts), 188):
        assert ts[off] == 0x47


def test_obs_stream_server_mjpeg_view_and_raw_ts_loopback():
    frame = np.zeros((180, 320, 3), dtype=np.uint8)
    frame[:, :, 1] = 200  # green test frame

    srv = ObsStreamServer(get_cropped_frame=lambda: frame, get_target_fps=lambda: 30)
    port = srv.start(0)
    try:
        # 1. /view HTML wrapper for OBS Browser Source
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/view", timeout=2.0) as resp:
            html = resp.read()
            assert resp.status == 200
            assert b"/cropped.mjpg" in html

        # 2. /cropped.mjpg MJPEG stream
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/cropped.mjpg", timeout=2.0) as resp:
            chunk = resp.read(2048)
            assert b"--vcamframe" in chunk
            assert b"image/jpeg" in chunk
            assert b"\xff\xd8" in chunk  # JPEG SOI marker

        # 3. /raw.ts zero-reencode pass-through stream
        def feeder() -> None:
            sps = b"\x00\x00\x00\x01\x67\x42\x00\x1f"
            idr = b"\x00\x00\x00\x01\x65" + b"\xCD" * 400
            srv.push_raw_config(sps)
            for _ in range(10):
                srv.push_raw_frame(idr, is_keyframe=True)
                time.sleep(0.03)

        t = threading.Thread(target=feeder, daemon=True)
        t.start()
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/raw.ts", timeout=2.0) as resp:
            ts_data = resp.read(188 * 3)
            assert len(ts_data) == 188 * 3
            assert ts_data[0] == 0x47 and ts_data[188] == 0x47 and ts_data[376] == 0x47
        t.join(timeout=1.0)
    finally:
        srv.stop()


def test_clean_feed_window_render_and_close_signal():
    _app()
    closed = []
    win = CleanFeedWindow(width=640, height=360)
    win.window_closed.connect(lambda: closed.append(True))
    win.set_frame(np.full((360, 640, 3), 128, dtype=np.uint8))
    win.grab()
    win.close()
    assert closed == [True]


def _parse_ts_stream(data: bytes) -> list[dict]:
    """Parse 188-byte MPEG-TS packets and decode PID, PCR, RAI, and PES PTS."""
    assert len(data) > 0 and len(data) % 188 == 0
    out: list[dict] = []
    for off in range(0, len(data), 188):
        pkt = data[off : off + 188]
        assert pkt[0] == 0x47
        pusi = bool(pkt[1] & 0x40)
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        afc = (pkt[3] >> 4) & 0x03
        pos = 4
        pcr_base = None
        rai = False
        if afc in (2, 3):
            af_len = pkt[4]
            if af_len >= 1:
                flags = pkt[5]
                rai = bool(flags & 0x40)
                if (flags & 0x10) and af_len >= 7:
                    b0, b1, b2, b3, b4 = pkt[6], pkt[7], pkt[8], pkt[9], pkt[10]
                    pcr_base = (b0 << 25) | (b1 << 17) | (b2 << 9) | (b3 << 1) | ((b4 >> 7) & 0x01)
            pos = 5 + af_len
        pts = None
        if pusi and pid == 0x0100 and afc in (1, 3) and pos + 14 <= 188:
            if pkt[pos : pos + 3] == b"\x00\x00\x01" and (pkt[pos + 7] & 0x80):
                p = pkt[pos + 9 : pos + 14]
                pts = (
                    (((p[0] >> 1) & 0x07) << 30)
                    | (p[1] << 22)
                    | (((p[2] >> 1) & 0x7F) << 15)
                    | (p[3] << 7)
                    | ((p[4] >> 1) & 0x7F)
                )
        out.append({"pid": pid, "pusi": pusi, "pcr_base": pcr_base, "rai": rai, "pts": pts})
    return out


def test_ts_muxer_pcr_rai_periodic_tables_and_monotonic_pts():
    """Both Rust and Python MPEG-TS muxers must emit PCR, RAI on keyframes, periodic PAT/PMT, and monotonic PTS."""
    sps_pps = b"\x00\x00\x00\x01\x67\x42\x00\x1f\x00\x00\x00\x01\x68\xce\x3c\x80"
    idr = b"\x00\x00\x00\x01\x65" + b"\xAB" * 240
    pframe = b"\x00\x00\x00\x01\x41" + b"\xCD" * 240

    for use_rust in (True, False):
        mux = RawH264TsMuxer(use_rust=use_rust)
        # 1. Keyframe at PTS = 18000 (200ms) -> PAT + PMT + Video with RAI & PCR
        ts0 = mux.mux_access_unit(idr, is_keyframe=True, sps_pps=sps_pps, pts90k=18000)
        pkts0 = _parse_ts_stream(ts0)
        pids0 = [p["pid"] for p in pkts0]
        assert 0x0000 in pids0 and 0x1000 in pids0 and 0x0100 in pids0
        vid0 = next(p for p in pkts0 if p["pid"] == 0x0100 and p["pusi"])
        assert vid0["rai"] is True
        assert vid0["pts"] == 18000
        assert vid0["pcr_base"] == 18000 - 1800  # 20ms PCR lead

        # 2. P-frame 16.6ms later (PTS=19500): no forced PCR/PAT yet
        ts1 = mux.mux_access_unit(pframe, is_keyframe=False, pts90k=19500)
        pkts1 = _parse_ts_stream(ts1)
        vid1 = next(p for p in pkts1 if p["pid"] == 0x0100 and p["pusi"])
        assert vid1["rai"] is False
        assert vid1["pts"] == 19500

        # 3. Duplicate/backwards PTS must still be strictly monotonic
        ts_dup = mux.mux_access_unit(pframe, is_keyframe=False, pts90k=19500)
        pkts_dup = _parse_ts_stream(ts_dup)
        vid_dup = next(p for p in pkts_dup if p["pid"] == 0x0100 and p["pusi"])
        assert vid_dup["pts"] is not None and vid_dup["pts"] > 19500

        # 4. P-frame 50ms later (PTS=24000, delta >= 35ms) must emit periodic PCR
        ts2 = mux.mux_access_unit(pframe, is_keyframe=False, pts90k=24000)
        pkts2 = _parse_ts_stream(ts2)
        vid2 = next(p for p in pkts2 if p["pid"] == 0x0100 and p["pusi"])
        assert vid2["pcr_base"] == 24000 - 1800
        assert vid2["rai"] is False

        # 5. P-frame > 200ms after first PAT/PMT (PTS=40000) must re-emit PAT & PMT
        ts3 = mux.mux_access_unit(pframe, is_keyframe=False, pts90k=40000)
        pkts3 = _parse_ts_stream(ts3)
        pids3 = [p["pid"] for p in pkts3]
        assert 0x0000 in pids3 and 0x1000 in pids3


def test_obs_server_allow_reuse_address_and_low_latency_raw_queue():
    srv = ObsStreamServer(
        get_cropped_frame=lambda: np.zeros((180, 320, 3), dtype=np.uint8),
        get_target_fps=lambda: 30,
    )
    srv.start(0)
    try:
        assert srv._httpd is not None
        assert srv._httpd.allow_reuse_address == (sys.platform != "win32")
    finally:
        srv.stop()

    q = _LowLatencyRawQueue(maxsize=4)
    # Push 1 keyframe + 6 P-frames -> queue stays <= 4 and keeps unbroken K0->P0->P1->P2 chain
    q.put((b"K0", True, b"", "h264", 1.0))
    for i in range(6):
        q.put((f"P{i}".encode(), False, b"", "h264", 1.0 + i * 0.01))
    items = []
    while True:
        item = q.get(timeout=0.01)
        if item is None:
            break
        items.append(item[0])
    assert items == [b"K0", b"P0", b"P1", b"P2"]

    # New keyframe drops stale older frames so consumer jumps directly to fresh GOP
    q.put((b"P_old1", False, b"", "h264", 2.0))
    q.put((b"P_old2", False, b"", "h264", 2.01))
    q.put((b"K_fresh", True, b"", "h264", 2.02))
    first = q.get(timeout=0.05)
    assert first is not None and first[0] == b"K_fresh"


def test_obs_raw_ts_triggers_pli_callback_and_cached_idr_fallback():
    pli_calls: list[float] = []
    frame = np.zeros((180, 320, 3), dtype=np.uint8)
    srv = ObsStreamServer(
        get_cropped_frame=lambda: frame,
        get_target_fps=lambda: 60,
        on_raw_subscriber_connected=lambda: pli_calls.append(time.monotonic()),
    )
    port = srv.start(0)
    try:
        sps = b"\x00\x00\x00\x01\x67\x42\x00\x1f\x00\x00\x00\x01\x68\xce\x3c\x80"
        idr = b"\x00\x00\x00\x01\x65" + b"\xAB" * 300
        srv.push_raw_config(sps)
        srv.push_raw_frame(idr, is_keyframe=True)  # primes cached IDR before client connects

        # Client connects without any new live keyframe -> should fire PLI immediately and fall back to cached IDR
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/raw.ts", timeout=2.0) as resp:
            ts_data = resp.read(188 * 3)
            assert len(ts_data) == 188 * 3
            pkts = _parse_ts_stream(ts_data)
            assert any(p["pcr_base"] is not None for p in pkts)
        assert len(pli_calls) >= 1
    finally:
        srv.stop()


def test_obs_cropped_ts_low_latency_decodable_and_dynamic_resolution():
    """Verify /cropped.ts produces valid low-latency PCR/PTS MPEG-TS decodable by PyAV even across res changes."""
    hub = FrameHub()
    state = {"w": 320, "h": 180}

    def get_nv12_with_seq():
        seq, _, _ = hub.latest_meta()
        w, h = state["w"], state["h"]
        y = np.full(w * h, (seq * 11) % 200 + 20, dtype=np.uint8)
        uv = np.full(w * h // 2, 128, dtype=np.uint8)
        return seq, (w, h), np.concatenate([y, uv])

    srv = ObsStreamServer(
        get_cropped_frame=lambda: np.zeros((180, 320, 3), dtype=np.uint8),
        get_target_fps=lambda: 60,
        get_cropped_nv12_with_seq=get_nv12_with_seq,
        wait_for_frame=hub.wait_for_frame,
    )
    port = srv.start(0)
    stop_feed = threading.Event()

    def feeder() -> None:
        i = 0
        while not stop_feed.is_set():
            if i == 12:
                state["w"], state["h"] = 480, 270
            rgb = np.full((state["h"], state["w"], 3), (i * 15) % 240, dtype=np.uint8)
            hub.publish(rgb_frame=rgb, av_frame=None, stream_rotation=0)
            i += 1
            time.sleep(0.016)

    t = threading.Thread(target=feeder, daemon=True)
    t.start()
    try:
        chunks: list[bytes] = []
        total = 0
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/cropped.ts", timeout=4.0) as resp:
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and total < 188 * 80:
                buf = resp.read(188 * 16)
                if not buf:
                    break
                chunks.append(buf)
                total += len(buf)

        raw_ts = b"".join(chunks)
        raw_ts = raw_ts[: (len(raw_ts) // 188) * 188]
        assert len(raw_ts) >= 188 * 6
        pkts = _parse_ts_stream(raw_ts)
        pcr_vals = [p["pcr_base"] for p in pkts if p["pcr_base"] is not None]
        pts_vals = [p["pts"] for p in pkts if p["pts"] is not None]
        assert len(pcr_vals) >= 1
        assert len(pts_vals) >= 3
        # Strictly monotonic PTS
        assert all(pts_vals[i] < pts_vals[i + 1] for i in range(len(pts_vals) - 1))

        # PyAV must cleanly demux & decode frames from the TS payload
        container = av.open(io.BytesIO(raw_ts), format="mpegts")
        decoded = 0
        for frame in container.decode(video=0):
            assert frame.width in (320, 480)
            decoded += 1
            if decoded >= 3:
                break
        container.close()
        assert decoded >= 3
    finally:
        stop_feed.set()
        t.join(timeout=1.0)
        srv.stop()


def test_obs_cropped_mjpg_event_driven_shared_cache():
    """Concurrent /cropped.mjpg clients must share JPEG encoding per (seq, w, h) frame."""
    hub = FrameHub()
    frame_box = {"seq": 1, "img": np.full((180, 320, 3), 140, dtype=np.uint8)}

    def get_frame_with_seq():
        return frame_box["seq"], frame_box["img"]

    srv = ObsStreamServer(
        get_cropped_frame=lambda: frame_box["img"],
        get_target_fps=lambda: 60,
        get_cropped_frame_with_seq=get_frame_with_seq,
        wait_for_frame=hub.wait_for_frame,
    )
    enc = _FastJpegEncoder(quality=82)
    port = srv.start(0)
    try:
        # First encode caches seq=1; second call for same seq=1 hits cache with zero extra encodes
        j1 = srv._get_or_encode_jpeg(1, frame_box["img"], enc)
        j2 = srv._get_or_encode_jpeg(1, frame_box["img"], enc)
        assert j1 == j2 and j1.startswith(b"\xff\xd8")
        assert srv._mjpeg_encode_count == 1

        # Next seq=2 triggers exactly one new encode
        j3 = srv._get_or_encode_jpeg(2, frame_box["img"], enc)
        assert j3.startswith(b"\xff\xd8")
        assert srv._mjpeg_encode_count == 2

        # Live loopback check
        hub.publish(rgb_frame=frame_box["img"], av_frame=None, stream_rotation=0)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/cropped.mjpg", timeout=2.0) as resp:
            data = resp.read(2048)
            assert b"--vcamframe" in data and b"\xff\xd8" in data
    finally:
        srv.stop()


def test_gate_a_libx264_software_fallback_no_skip_frame_collapse():
    """Gate A (P0 regression): libx264 must set framerate so P-frames encode real motion (not 56B skip frames)."""
    from vcam_desktop.media.test_source import generate_high_motion_frame
    import vcam_desktop.net.obs_stream_server as obs_mod

    w, h, fps = 640, 360, 60
    ctx, enc_name, pix_fmt, _extra = obs_mod._open_low_latency_h264_encoder(
        av, w, h, fps, force_software=True
    )
    assert enc_name == "libx264"
    assert ctx.framerate.numerator == fps and ctx.framerate.denominator == 1

    p_sizes: list[int] = []
    decoded_means: list[float] = []
    dec = av.CodecContext.create("h264", "r")
    rng = np.random.default_rng(7)
    noise = rng.integers(0, 72, size=(120, 160, 3), dtype=np.uint8)

    for idx in range(36):
        rgb = generate_high_motion_frame(w, h, idx, noise_tile=noise)
        # Stamp distinct TV-range brightness per frame so any frozen skip-frame is immediately caught
        rgb[:64, :64, :] = 24 + ((idx * 19) % 200)
        vf = av.VideoFrame.from_ndarray(rgb, format="rgb24").reformat(format=pix_fmt)
        vf.pts = idx * 1500
        vf.time_base = av.video.frame.Fraction(1, 90000) if hasattr(av.video.frame, "Fraction") else ctx.time_base
        for pkt in ctx.encode(vf):
            raw = bytes(pkt)
            if not pkt.is_keyframe:
                p_sizes.append(len(raw))
            for df in dec.decode(av.Packet(raw)):
                arr = df.to_ndarray(format="rgb24")
                decoded_means.append(float(arr[:64, :64, 0].mean()))

    assert len(p_sizes) >= 20
    avg_p = sum(p_sizes) / len(p_sizes)
    # Before fix, libx264 emitted 56-byte skip P-frames; with framerate fixed, high-motion P-frames are multi-KB
    assert avg_p > 1000.0, f"libx264 P-frame collapsed! avg={avg_p:.1f} bytes"
    # Verify decoded frames actually change every frame (not frozen on IDR)
    diffs = [abs(decoded_means[i + 1] - decoded_means[i]) for i in range(len(decoded_means) - 1)]
    moving = sum(1 for d in diffs if d > 2.0)
    assert moving >= len(diffs) * 0.8, f"Expected continuous frame motion, only {moving}/{len(diffs)} frames updated"


def test_gate_a_mjpg_singleflight_eliminates_concurrent_stampede():
    """Gate A (P2 regression): 4 concurrent MJPEG clients waking on the same seq must trigger only 1 encode."""
    frame = np.full((360, 640, 3), 130, dtype=np.uint8)
    srv = ObsStreamServer(get_cropped_frame=lambda: frame, get_target_fps=lambda: 60)
    srv._running = True

    slow_calls = 0
    orig_enc = _FastJpegEncoder(quality=82)

    class _SlowSpyEncoder(_FastJpegEncoder):
        def encode(self, frame_rgb: np.ndarray) -> bytes:
            nonlocal slow_calls
            slow_calls += 1
            time.sleep(0.03)
            return orig_enc.encode(frame_rgb)

    barrier = threading.Barrier(4)
    outputs: list[bytes] = []

    def worker() -> None:
        enc = _SlowSpyEncoder(quality=82)
        barrier.wait(timeout=2.0)
        jpg = srv._get_or_encode_jpeg(42, frame, enc)
        outputs.append(jpg)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=3.0)

    assert len(outputs) == 4
    assert all(out == outputs[0] and out.startswith(b"\xff\xd8") for out in outputs)
    assert slow_calls == 1, f"Cache stampede detected: {slow_calls} encodes instead of 1"
    assert srv._mjpeg_encode_count == 1


def test_gate_a_mjpg_direct_nv12_encode_and_4k_sndbuf():
    """Gate A: Direct NV12 JPEG encoding matches RGB24 cleanly and >1080p uses 512KB SO_SNDBUF."""
    from PIL import Image
    import vcam_desktop.net.obs_stream_server as obs_mod

    assert obs_mod._recommended_sndbuf_bytes(1920, 1080) == 131072
    assert obs_mod._recommended_sndbuf_bytes(2560, 1440) == 524288
    assert obs_mod._recommended_sndbuf_bytes(3840, 2160) == 524288

    w, h = 320, 180
    rgb = np.zeros((h, w, 3), dtype=np.uint8)
    rgb[:, : w // 2] = (210, 40, 40)
    rgb[:, w // 2 :] = (40, 200, 50)
    vf = av.VideoFrame.from_ndarray(rgb, format="rgb24").reformat(format="nv12")
    y_p = np.frombuffer(vf.planes[0], dtype=np.uint8).reshape((h, vf.planes[0].line_size))[:, :w]
    uv_p = np.frombuffer(vf.planes[1], dtype=np.uint8).reshape((h // 2, vf.planes[1].line_size))[:, :w]
    nv12_flat = np.ascontiguousarray(np.concatenate([y_p.reshape(-1), uv_p.reshape(-1)]))

    enc = _FastJpegEncoder(quality=82)
    jpg = enc.encode_nv12(nv12_flat, w, h)
    assert jpg is not None and jpg.startswith(b"\xff\xd8")
    dec_rgb = np.asarray(Image.open(io.BytesIO(jpg)), dtype=np.uint8)
    assert dec_rgb.shape == (h, w, 3)
    # Left half red, right half green
    assert dec_rgb[:, : w // 2, 0].mean() > 160 and dec_rgb[:, : w // 2, 1].mean() < 80
    assert dec_rgb[:, w // 2 :, 1].mean() > 150 and dec_rgb[:, w // 2 :, 0].mean() < 80
