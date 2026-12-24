#!/usr/bin/env python3
"""Reproducible end-to-end performance stress-test & benchmark suite for VCAM.

Compares:
  - Stage 1/2 (PyAV HW decode + libswscale/Pillow + Python framing/TS)
  - Stage 3A  (Rust R1 PyO3 SIMD pixel pipeline + Rust framing/UDP/FEC/TS)
  - Stage 3B  (Native Rust media kernel `vcam-media-native` + OS thread session)
  - Multi-Codec (H.264 vs HEVC bitrate savings and decode speed)
  - Weak-Network UDP (0% / 2% / 5% / 10% loss: raw UDP vs Rust RS-FEC recovery)

Usage:
  ./desktop/.venv/Scripts/python.exe scripts/benchmark_suite.py --output bench.json
"""

from __future__ import annotations

import argparse
import ctypes
import dataclasses
import gc
import json
import os
import platform
import random
import statistics
import sys
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

# Ensure desktop/src is importable when invoked from repo root
REPO_ROOT = Path(__file__).resolve().parent.parent
DESKTOP_SRC = REPO_ROOT / "desktop" / "src"
if str(DESKTOP_SRC) not in sys.path:
    sys.path.insert(0, str(DESKTOP_SRC))

import av
import numpy as np

from vcam_desktop.media.codec_probe import probe_desktop_codecs
from vcam_desktop.media.decoder import PyAvH264Decoder, _pyav_ffmpeg_lib_dirs
from vcam_desktop.media.pipeline import (
    CropRect,
    TransformConfig,
    apply_transform,
    fast_transform_avframe_to_vcam,
)
from vcam_desktop.net.obs_stream_server import RawH264TsMuxer
from vcam_desktop.protocol.framing import FrameParser, MsgType, encode_rotation_flags, pack_frame
from vcam_desktop import rust_bridge

try:
    import vcam_core
except ImportError:
    vcam_core = None


def get_rss_mb() -> float:
    """Return current process resident set size (RSS) in MiB without extra dependencies."""
    if sys.platform == "win32":
        class _ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        k32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_ProcessMemoryCounters),
            ctypes.c_ulong,
        ]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        hproc = k32.GetCurrentProcess()
        if psapi.GetProcessMemoryInfo(hproc, ctypes.byref(counters), counters.cb):
            return round(counters.WorkingSetSize / (1024 * 1024), 2)
        return 0.0
    import resource

    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    divisor = (1024 * 1024) if sys.platform == "darwin" else 1024
    return round(usage / divisor, 2)


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return s[idx]


def make_textured_frames(width: int, height: int, count: int) -> list[np.ndarray]:
    """Generate realistic high-entropy pseudo-camera RGB24 frames (gradient + fine texture + moving block)."""
    rng = np.random.default_rng(42)
    # Build tiled base texture so frame generation stays fast even at 4K
    tile_h, tile_w = 240, 320
    noise_tile = rng.integers(0, 48, size=(tile_h, tile_w, 3), dtype=np.uint8)
    reps_y = (height + tile_h - 1) // tile_h
    reps_x = (width + tile_w - 1) // tile_w
    texture = np.tile(noise_tile, (reps_y, reps_x, 1))[:height, :width, :]

    x_grad = np.linspace(20, 200, width, dtype=np.uint8)[None, :, None]
    y_grad = np.linspace(20, 180, height, dtype=np.uint8)[:, None, None]
    base = np.empty((height, width, 3), dtype=np.uint8)
    base[:, :, 0] = np.clip(x_grad[:, :, 0].astype(np.uint16) + texture[:, :, 0], 0, 255)
    base[:, :, 1] = np.clip(y_grad[:, :, 0].astype(np.uint16) + texture[:, :, 1], 0, 255)
    base[:, :, 2] = np.clip(90 + texture[:, :, 2], 0, 255)

    frames: list[np.ndarray] = []
    box_w = max(32, width // 6)
    box_h = max(32, height // 6)
    for i in range(count):
        f = base.copy()
        ox = int((i * 29) % max(1, width - box_w))
        oy = int((i * 19) % max(1, height - box_h))
        f[oy : oy + box_h, ox : ox + box_w, 0] = (40 + i * 11) % 250
        f[oy : oy + box_h, ox : ox + box_w, 1] = (200 - i * 7) % 250
        f[oy : oy + box_h, ox : ox + box_w, 2] = (100 + i * 13) % 250
        frames.append(f)
    return frames


def encode_stream(
    frames: list[np.ndarray],
    codec: str,
    fps: int,
    crf: int = 24,
) -> tuple[bytes, list[tuple[bytes, bool]]]:
    """Encode realistic frames with matched visual quality (CRF) for H.264 or HEVC."""
    h, w, _ = frames[0].shape
    enc_name = "libx265" if codec == "hevc" else "libx264"
    enc = av.CodecContext.create(enc_name, "w")
    enc.width = w
    enc.height = h
    enc.pix_fmt = "yuv420p"
    enc.time_base = Fraction(1, fps)
    enc.gop_size = fps
    if codec == "hevc":
        enc.options = {
            "preset": "ultrafast",
            "tune": "zerolatency",
            "crf": str(crf),
            "x265-params": "log-level=none:repeat-headers=1:bframes=0",
        }
    else:
        enc.options = {
            "preset": "ultrafast",
            "tune": "zerolatency",
            "crf": str(crf),
            "x264-params": "repeat-headers=1:annexb=1:bframes=0",
        }
    enc.open()
    cfg = bytes(enc.extradata or b"")
    packets: list[tuple[bytes, bool]] = []
    for idx, rgb in enumerate(frames):
        vf = av.VideoFrame.from_ndarray(rgb, format="rgb24").reformat(format="yuv420p")
        vf.pts = idx
        for pkt in enc.encode(vf):
            raw = bytes(pkt)
            if raw:
                packets.append((raw, bool(pkt.is_keyframe)))
    for pkt in enc.encode(None):
        raw = bytes(pkt)
        if raw:
            packets.append((raw, bool(pkt.is_keyframe)))
    return cfg, packets


def bench_scenario(
    name: str,
    width: int,
    height: int,
    target_fps: int,
    codec: str,
    cfg: bytes,
    packets: list[tuple[bytes, bool]],
    lib_dirs: list[str],
) -> dict[str, Any]:
    total_bytes = sum(len(p) for p, _ in packets)
    avg_bytes = total_bytes / max(1, len(packets))
    mbps = (avg_bytes * target_fps * 8.0) / 1_000_000.0

    crop_cfg = TransformConfig(
        crop=CropRect(0.10, 0.10, 0.75, 0.75),
        rotation_deg=90,
        mirror_h=True,
        fit_mode="letterbox",
        out_width=1280,
        out_height=720,
    )
    direct_nv12_cfg = TransformConfig(
        crop=CropRect(0.0, 0.0, 1.0, 1.0),
        rotation_deg=0,
        mirror_h=False,
        fit_mode="stretch",
        out_width=1280,
        out_height=720,
    )

    result: dict[str, Any] = {
        "scenario": name,
        "resolution": f"{width}x{height}",
        "target_fps": target_fps,
        "codec": codec,
        "frames": len(packets),
        "avg_frame_bytes": round(avg_bytes, 1),
        "bitrate_mbps": round(mbps, 2),
    }

    # --- 1. Stage 1/2: PyAV HW Decoder + Pure Python Transform (VCAM_DISABLE_RUST=1) ---
    os.environ["VCAM_DISABLE_RUST"] = "1"

    pyav_dec = PyAvH264Decoder(prefer_hw=True, codec_name=codec)
    pyav_dec.configure(cfg, width, height)
    pyav_dec_times: list[float] = []
    py_xform_times: list[float] = []
    py_fast_nv12_times: list[float] = []
    sample_rgb: np.ndarray | None = None

    cpu_t0 = time.process_time()
    wall_t0 = time.perf_counter()
    for nalu, _ in packets:
        t0 = time.perf_counter()
        vf = pyav_dec.decode_video_frame(nalu)
        t1 = time.perf_counter()
        if vf is not None:
            pyav_dec_times.append((t1 - t0) * 1000.0)
            tf0 = time.perf_counter()
            _ = fast_transform_avframe_to_vcam(vf, direct_nv12_cfg, "nv12")
            py_fast_nv12_times.append((time.perf_counter() - tf0) * 1000.0)
            rgb = vf.to_ndarray(format="rgb24")
            if sample_rgb is None:
                sample_rgb = rgb
            tx0 = time.perf_counter()
            _ = apply_transform(rgb, crop_cfg)
            py_xform_times.append((time.perf_counter() - tx0) * 1000.0)
    py_wall = max(1e-6, time.perf_counter() - wall_t0)
    py_cpu_pct = round(100.0 * (time.process_time() - cpu_t0) / py_wall, 1)

    # Pure Python framing & MPEG-TS mux
    stream_blob = b"".join(pack_frame(MsgType.VIDEO_FRAME, p, encode_rotation_flags(90, kf)) for p, kf in packets)
    fp_py = FrameParser()
    t0 = time.perf_counter()
    for off in range(0, len(stream_blob), 16384):
        fp_py.feed(stream_blob[off : off + 16384])
    py_parse_mbps = (len(stream_blob) / (1024 * 1024)) / max(1e-6, time.perf_counter() - t0)

    ts_py = RawH264TsMuxer(codec=codec)
    t0 = time.perf_counter()
    for p, kf in packets:
        ts_py.mux_access_unit(p, is_keyframe=kf, sps_pps=cfg)
    py_ts_ms = (time.perf_counter() - t0) * 1000.0 / max(1, len(packets))

    result["stage1_2_python_pyav"] = {
        "backend": pyav_dec.active_backend,
        "decode_p50_ms": round(percentile(pyav_dec_times, 50), 3),
        "decode_p95_ms": round(percentile(pyav_dec_times, 95), 3),
        "decode_p99_ms": round(percentile(pyav_dec_times, 99), 3),
        "transform_rgb_p50_ms": round(percentile(py_xform_times, 50), 3),
        "transform_rgb_p99_ms": round(percentile(py_xform_times, 99), 3),
        "fast_yuv_nv12_p50_ms": round(percentile(py_fast_nv12_times, 50), 3),
        "parser_mb_s": round(py_parse_mbps, 1),
        "ts_mux_mean_ms": round(py_ts_ms, 4),
        "cpu_pct_1core_equiv": py_cpu_pct,
    }

    # --- 2. Stage 3A: Rust R1 SIMD Pixel + Framing + TS ---
    os.environ.pop("VCAM_DISABLE_RUST", None)

    if vcam_core is not None and sample_rgb is not None:
        rust_rgb_times: list[float] = []
        rust_nv12_times: list[float] = []
        # Warm up 2 runs
        for _ in range(2):
            vcam_core.rust_transform_rgb24(sample_rgb, 0.10, 0.10, 0.75, 0.75, 90, True, False, 1280, 720)
        iters = min(30, len(packets))
        for _ in range(iters):
            t0 = time.perf_counter()
            vcam_core.rust_transform_rgb24(sample_rgb, 0.10, 0.10, 0.75, 0.75, 90, True, False, 1280, 720)
            rust_rgb_times.append((time.perf_counter() - t0) * 1000.0)
            t1 = time.perf_counter()
            vcam_core.rust_transform_rgb24_to_vcam(sample_rgb, 0.10, 0.10, 0.75, 0.75, 90, True, False, 1280, 720, "nv12")
            rust_nv12_times.append((time.perf_counter() - t1) * 1000.0)

        fp_rs = vcam_core.RustFrameParser()
        t0 = time.perf_counter()
        for off in range(0, len(stream_blob), 16384):
            fp_rs.feed(stream_blob[off : off + 16384])
        rs_parse_mbps = (len(stream_blob) / (1024 * 1024)) / max(1e-6, time.perf_counter() - t0)

        ts_rs = vcam_core.RustTsMuxer(codec)
        t0 = time.perf_counter()
        for p, kf in packets:
            ts_rs.mux_access_unit(p, kf, cfg, None)
        rs_ts_ms = (time.perf_counter() - t0) * 1000.0 / max(1, len(packets))

        result["stage3a_rust_r1"] = {
            "transform_rgb_p50_ms": round(percentile(rust_rgb_times, 50), 3),
            "transform_rgb_p99_ms": round(percentile(rust_rgb_times, 99), 3),
            "transform_nv12_p50_ms": round(percentile(rust_nv12_times, 50), 3),
            "transform_nv12_p99_ms": round(percentile(rust_nv12_times, 99), 3),
            "parser_mb_s": round(rs_parse_mbps, 1),
            "ts_mux_mean_ms": round(rs_ts_ms, 4),
        }

        # --- 3. Stage 3B: Native Rust Media Engine (vcam-media-native direct CUVID/SW + SIMD) ---
        ndec_nv12 = vcam_core.RustNativeDecoder(codec, True, lib_dirs)
        ndec_nv12.configure(cfg)
        nv12_dec_times: list[float] = []
        cpu_t0 = time.process_time()
        wall_t0 = time.perf_counter()
        for nalu, _ in packets:
            t0 = time.perf_counter()
            out = ndec_nv12.decode_nv12(nalu)
            t1 = time.perf_counter()
            if out is not None:
                nv12_dec_times.append((t1 - t0) * 1000.0)
        nv12_wall = max(1e-6, time.perf_counter() - wall_t0)
        nv12_cpu_pct = round(100.0 * (time.process_time() - cpu_t0) / nv12_wall, 1)
        nv12_fps = round(len(nv12_dec_times) / nv12_wall, 1)

        ndec_rgb = vcam_core.RustNativeDecoder(codec, True, lib_dirs)
        ndec_rgb.configure(cfg)
        rgb_dec_times: list[float] = []
        e2e_times: list[float] = []
        cpu_t0 = time.process_time()
        wall_t0 = time.perf_counter()
        for nalu, _ in packets:
            t0 = time.perf_counter()
            rgb = ndec_rgb.decode_rgb24(nalu)
            t1 = time.perf_counter()
            if rgb is not None:
                rgb_dec_times.append((t1 - t0) * 1000.0)
                _ = vcam_core.rust_transform_rgb24_to_vcam(rgb, 0.10, 0.10, 0.75, 0.75, 90, True, False, 1280, 720, "nv12")
                e2e_times.append((time.perf_counter() - t0) * 1000.0)
        e2e_wall = max(1e-6, time.perf_counter() - wall_t0)
        e2e_cpu_pct = round(100.0 * (time.process_time() - cpu_t0) / e2e_wall, 1)
        e2e_fps = round(len(e2e_times) / e2e_wall, 1)

        result["stage3b_native_rust"] = {
            "backend": ndec_nv12.active_backend,
            "is_hwaccel": ndec_nv12.is_hwaccel,
            "decode_nv12_p50_ms": round(percentile(nv12_dec_times, 50), 3),
            "decode_nv12_p95_ms": round(percentile(nv12_dec_times, 95), 3),
            "decode_nv12_p99_ms": round(percentile(nv12_dec_times, 99), 3),
            "decode_nv12_max_fps": nv12_fps,
            "decode_nv12_cpu_pct": nv12_cpu_pct,
            "decode_rgb24_p50_ms": round(percentile(rgb_dec_times, 50), 3),
            "e2e_decode_crop_rot_nv12_p50_ms": round(percentile(e2e_times, 50), 3),
            "e2e_decode_crop_rot_nv12_p99_ms": round(percentile(e2e_times, 99), 3),
            "e2e_max_fps": e2e_fps,
            "e2e_cpu_pct": e2e_cpu_pct,
        }

    return result


def bench_udp_weak_network() -> list[dict[str, Any]]:
    """Simulate 0%, 2%, 5%, 10% random UDP packet loss over 200 64KB frames: raw UDP vs RS-FEC 15%."""
    if vcam_core is None:
        return []

    rng = random.Random(2026)
    payload = bytes((i * 31 + 17) & 0xFF for i in range(64 * 1024))
    flags = encode_rotation_flags(0, True)
    frame_count = 200
    rows: list[dict[str, Any]] = []

    for loss_pct in (0, 2, 5, 10):
        # Raw UDP (no FEC)
        asm_raw = vcam_core.RustUdpAssembler(0.06, 0.4)
        asm_raw.reset(100)
        raw_ok = 0
        for seq in range(1, frame_count + 1):
            frags = vcam_core.rust_fragment_udp_frame(100, seq, flags, payload, 1180)
            delivered = False
            for pkt in frags:
                if loss_pct > 0 and rng.random() * 100.0 < loss_pct:
                    continue
                res, _, _ = asm_raw.feed_raw(pkt, seq * 0.016)
                if res is not None:
                    delivered = True
            if delivered:
                raw_ok += 1

        # RS-FEC (15% parity shards via reed-solomon-simd)
        fec_ok = 0
        fec_enc_ms: list[float] = []
        fec_rx_ms: list[float] = []
        for seq in range(1, frame_count + 1):
            t0 = time.perf_counter()
            shard_sz, orig_len, data_shards, parity_shards = vcam_core.rust_rs_fec_encode(payload, 1180, 0.15)
            fec_enc_ms.append((time.perf_counter() - t0) * 1000.0)
            rx_orig = [
                (i, bytes(s))
                for i, s in enumerate(data_shards)
                if not (loss_pct > 0 and rng.random() * 100.0 < loss_pct)
            ]
            rx_par = [
                (i, bytes(s))
                for i, s in enumerate(parity_shards)
                if not (loss_pct > 0 and rng.random() * 100.0 < loss_pct)
            ]
            t1 = time.perf_counter()
            if len(rx_orig) == len(data_shards):
                recovered = b"".join(b for _, b in rx_orig)[:orig_len]
                fec_rx_ms.append((time.perf_counter() - t1) * 1000.0)
                if recovered == payload:
                    fec_ok += 1
            elif len(rx_orig) + len(rx_par) >= len(data_shards):
                try:
                    recovered = bytes(
                        vcam_core.rust_rs_fec_decode(
                            len(data_shards),
                            len(parity_shards),
                            shard_sz,
                            orig_len,
                            rx_orig,
                            rx_par,
                        )
                    )
                    fec_rx_ms.append((time.perf_counter() - t1) * 1000.0)
                    if recovered == payload:
                        fec_ok += 1
                except ValueError:
                    pass

        rows.append(
            {
                "loss_pct": loss_pct,
                "frames": frame_count,
                "frame_bytes": len(payload),
                "raw_udp_delivery_pct": round(100.0 * raw_ok / frame_count, 1),
                "rs_fec_15pct_delivery_pct": round(100.0 * fec_ok / frame_count, 1),
                "rs_fec_encode_p50_ms": round(percentile(fec_enc_ms, 50), 3),
                "rs_fec_reassemble_recover_p50_ms": round(percentile(fec_rx_ms, 50), 3),
            }
        )
    return rows


def bench_endurance_memory(cfg: bytes, packets: list[tuple[bytes, bool]], lib_dirs: list[str]) -> dict[str, Any]:
    """Run paced 1080p120 sustained endurance (240 frames) + instant burst backpressure test and track RSS MB."""
    if vcam_core is None:
        return {}
    gc.collect()
    session = vcam_core.RustNativeMediaSession("h264", True, lib_dirs)
    session.submit_config(cfg)
    # Warm up decoder & surface pool before recording steady-state RSS baseline
    for nalu, kf in packets[:10]:
        session.submit_frame(nalu, 90, kf)
        time.sleep(0.006)
    _ = session.render_latest(0.1, 0.1, 0.75, 0.75, 0, True, False, 1280, 720, "nv12")
    gc.collect()
    rss_start = get_rss_mb()

    # Phase 1: Paced 1080p120 stream (240 frames @ ~8.3ms pacing) -> verifies zero drops & flat RSS
    paced_total = 0
    rss_mid = rss_start
    wall_t0 = time.perf_counter()
    next_deadline = wall_t0
    for rep in range(4):
        for nalu, kf in packets:
            session.submit_frame(nalu, 90, kf)
            paced_total += 1
            _ = session.render_latest(0.1, 0.1, 0.75, 0.75, 0, True, False, 1280, 720, "nv12")
            next_deadline += 1.0 / 120.0
            sleep_for = next_deadline - time.perf_counter()
            if sleep_for > 0:
                time.sleep(sleep_for)
        if rep == 1:
            rss_mid = get_rss_mb()

    time.sleep(0.05)
    paced_wall = max(1e-6, time.perf_counter() - wall_t0)
    st_paced = session.stats()
    rss_after_paced = get_rss_mb()

    # Phase 2: Unpaced 180-frame burst -> verifies bounded queue evicts stale P-frames instead of growing RAM
    for rep in range(3):
        for nalu, kf in packets:
            session.submit_frame(nalu, 90, kf)
    time.sleep(0.10)
    st_burst = session.stats()
    rss_after_burst = get_rss_mb()

    del session
    gc.collect()
    rss_end = get_rss_mb()

    return {
        "paced_submitted": paced_total + 10,
        "paced_decoded": st_paced["decoded_frames"],
        "paced_dropped": st_paced["dropped_frames"],
        "paced_wall_sec": round(paced_wall, 3),
        "paced_effective_fps": round((st_paced["decoded_frames"] - 10) / paced_wall, 1),
        "burst_dropped_evictions": st_burst["dropped_frames"] - st_paced["dropped_frames"],
        "backend": st_paced["active_backend"],
        "rss_steady_start_mb": rss_start,
        "rss_steady_mid_mb": rss_mid,
        "rss_steady_end_mb": rss_after_paced,
        "rss_after_burst_mb": rss_after_burst,
        "rss_after_drop_mb": rss_end,
        "rss_steady_delta_mb": round(rss_after_paced - rss_start, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="VCam multi-stage performance stress-test suite")
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON output path")
    args = parser.parse_args()

    lib_dirs = _pyav_ffmpeg_lib_dirs()
    probe = probe_desktop_codecs()

    scenarios_spec = [
        ("720p30", 1280, 720, 30, 60),
        ("1080p60", 1920, 1080, 60, 60),
        ("1080p120", 1920, 1080, 120, 90),
        ("4k30", 3840, 2160, 30, 30),
        ("4k60", 3840, 2160, 60, 40),
    ]

    report: dict[str, Any] = {
        "environment": {
            "platform": platform.platform(),
            "cpu": platform.processor(),
            "cores": os.cpu_count(),
            "python": platform.python_version(),
            "pyav": av.__version__,
            "avcodec": ".".join(str(x) for x in av.library_versions.get("libavcodec", ())),
            "rust_core": vcam_core.rust_core_info() if vcam_core is not None else None,
            "probed_codecs": {k: dataclasses.asdict(v) for k, v in probe.items()},
        },
        "scenarios": [],
        "codec_bitrate_comparison": [],
        "udp_weak_network": [],
        "endurance_1080p": {},
    }

    h264_1080p_cache: tuple[bytes, list[tuple[bytes, bool]]] | None = None

    for label, w, h, fps, count in scenarios_spec:
        print(f"[bench] Preparing textured frames for {label} ({w}x{h} x {count})...", flush=True)
        raw_frames = make_textured_frames(w, h, count)
        bitrate_by_codec: dict[str, float] = {}
        for codec in ("h264", "hevc"):
            print(f"[bench] Encoding & benchmarking {label} [{codec}]...", flush=True)
            cfg, pkts = encode_stream(raw_frames, codec, fps, crf=24)
            if label == "1080p60" and codec == "h264":
                h264_1080p_cache = (cfg, pkts)
            sc = bench_scenario(label, w, h, fps, codec, cfg, pkts, lib_dirs)
            report["scenarios"].append(sc)
            bitrate_by_codec[codec] = sc["bitrate_mbps"]

        h264_mbps = bitrate_by_codec.get("h264", 0.0)
        hevc_mbps = bitrate_by_codec.get("hevc", 0.0)
        savings_pct = round(100.0 * (1.0 - hevc_mbps / h264_mbps), 1) if h264_mbps > 0 else 0.0
        report["codec_bitrate_comparison"].append(
            {
                "scenario": label,
                "h264_mbps": h264_mbps,
                "hevc_mbps": hevc_mbps,
                "hevc_bitrate_savings_pct": savings_pct,
            }
        )
        del raw_frames
        gc.collect()

    print("[bench] Running UDP weak-network (0%/2%/5%/10% loss) raw vs RS-FEC stress test...", flush=True)
    report["udp_weak_network"] = bench_udp_weak_network()

    if h264_1080p_cache is not None:
        print("[bench] Running 300-frame 1080p endurance & memory stability test...", flush=True)
        report["endurance_1080p"] = bench_endurance_memory(*h264_1080p_cache, lib_dirs)

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"[bench] Saved full JSON report to {args.output}", flush=True)

    # Concise console summary
    print("\n=== VCAM BENCHMARK SUMMARY ===")
    for sc in report["scenarios"]:
        s1 = sc["stage1_2_python_pyav"]
        s3a = sc.get("stage3a_rust_r1", {})
        s3b = sc.get("stage3b_native_rust", {})
        print(
            f"{sc['scenario']:8s} {sc['codec']:4s} ({sc['bitrate_mbps']:5.2f} Mbps) | "
            f"PyAV dec={s1['decode_p50_ms']:5.2f}ms py_xform={s1['transform_rgb_p50_ms']:5.2f}ms | "
            f"RustR1 xform={s3a.get('transform_rgb_p50_ms', 0):5.2f}ms | "
            f"NativeRust nv12_dec={s3b.get('decode_nv12_p50_ms', 0):5.2f}ms ({s3b.get('decode_nv12_max_fps', 0):6.1f} fps) "
            f"e2e={s3b.get('e2e_decode_crop_rot_nv12_p50_ms', 0):5.2f}ms ({s3b.get('e2e_max_fps', 0):5.1f} fps)"
        )
    print("\n=== UDP WEAK-NETWORK RECOVERY ===")
    for r in report["udp_weak_network"]:
        print(
            f"Loss {r['loss_pct']:2d}% | Raw UDP: {r['raw_udp_delivery_pct']:5.1f}% | "
            f"Rust RS-FEC(15%): {r['rs_fec_15pct_delivery_pct']:5.1f}% "
            f"(enc={r['rs_fec_encode_p50_ms']:.3f}ms, rx/rec={r['rs_fec_reassemble_recover_p50_ms']:.3f}ms)"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
