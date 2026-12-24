"""Unit tests for debug file logging, native faulthandler setup, and 1Hz JSONL telemetry."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import numpy as np

from vcam_desktop.debug_telemetry import (
    TelemetryRecorder,
    get_process_rss_mb,
    percentile,
    setup_debug_logging,
)
from vcam_desktop.media.frame_hub import FrameHub
from vcam_desktop.media.pipeline import CropRect, TransformConfig


def test_debug_logging_and_telemetry_recorder(tmp_path: Path) -> None:
    log_path, crash_path = setup_debug_logging(debug=True, log_dir=tmp_path)
    assert log_path is not None and log_path.is_file()
    assert crash_path is not None and crash_path.is_file()

    logging.getLogger("vcam_test").debug("hello debug trace")
    for h in logging.getLogger().handlers:
        h.flush()
    assert "hello debug trace" in log_path.read_text(encoding="utf-8")

    rec = TelemetryRecorder(log_dir=tmp_path)
    rec.record({"codec": "hevc", "rx_fps": 60.0, "rx_bitrate_mbps": 9.5})
    rec.record({"codec": "hevc", "rx_fps": 59.8, "rx_bitrate_mbps": 9.4})
    rec.close()

    assert rec.record_count == 2
    lines = rec.path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    row = json.loads(lines[-1])
    assert row["codec"] == "hevc"
    assert row["rx_fps"] == 59.8
    assert row["rss_mb"] >= 0.0
    assert get_process_rss_mb() > 0.0
    assert percentile([1.0, 5.0, 2.0, 9.0, 3.0], 50) == 3.0


def test_frame_hub_perf_snapshot_records_transform_timings() -> None:
    hub = FrameHub()
    rgb = np.zeros((240, 320, 3), dtype=np.uint8)
    hub.publish(rgb_frame=rgb, av_frame=None, stream_rotation=0)
    cfg = TransformConfig(
        crop=CropRect(0.0, 0.0, 1.0, 1.0),
        out_width=160,
        out_height=120,
    )
    _, out1 = hub.get_output_rgb(cfg)
    _, out2 = hub.get_output_rgb(cfg)  # cache hit
    assert out1 is not None and out2 is not None
    snap = hub.perf_snapshot()
    assert snap["transform_p50_ms"] >= 0.0
    assert snap["cache_hit_pct"] == 50.0
