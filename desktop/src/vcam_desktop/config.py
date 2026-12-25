"""Persistent desktop application configuration."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class AppConfig:
    port: int = 9000
    out_width: int = 1280
    out_height: int = 720
    out_fps: int = 30
    crop_x: float = 0.0
    crop_y: float = 0.0
    crop_w: float = 1.0
    crop_h: float = 1.0
    aspect_mode: str = "match_output"  # "match_input", "match_output", "free", "16:9", "9:16", "4:3", "1:1"
    fit_mode: str = "letterbox"  # "letterbox", "stretch"
    rotation_deg: int = 0
    mirror_h: bool = False
    vcam_mirror_h: bool = False
    eco_preview_fps: bool = False
    preferred_backend: str = "auto"  # "auto", "obs", "unitycapture"
    transport_mode: str = "auto"  # "auto", "udp", "tcp"
    codec_mode: str = "auto"  # "auto", "manual"
    preferred_codec: str = "h264"  # "h264", "hevc", "av1"
    decoder_engine: str = "rust_native"  # "rust_native" (default HW->SW), "rust_sw", "compat_pyav"
    nvdec_hw_scale: str = "auto"  # "auto" (NVDEC silicon crop+resize fast path) | "off"
    obs_stream_port: int = 19100
    obs_stream_mode: str = "cropped_mjpg"  # "cropped_mjpg" | "cropped_ts" | "raw_ts"
    last_host: str = ""
    language: str = "zh"  # "zh" | "en"
    extra: dict[str, object] = field(default_factory=dict)


def get_config_path() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "VCamDesktop" / "config.json"


def load_config(path: Path | None = None) -> AppConfig:
    cfg_path = path or get_config_path()
    if not cfg_path.exists():
        return AppConfig()
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg = AppConfig()
        for key, value in raw.items():
            if hasattr(cfg, key):
                setattr(cfg, key, value)
        return cfg
    except (OSError, ValueError, TypeError):
        return AppConfig()


def save_config(cfg: AppConfig, path: Path | None = None) -> None:
    cfg_path = path or get_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(asdict(cfg), indent=2), encoding="utf-8")
