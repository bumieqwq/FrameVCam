"""Structured JSON message helpers, capability schemas, and QR connection URI helpers."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse


@dataclass(slots=True)
class DeviceCapabilities:
    resolutions: list[tuple[int, int]] = field(
        default_factory=lambda: [(854, 480), (1280, 720), (1920, 1080)]
    )
    fps: list[int] = field(default_factory=lambda: [24, 30])
    bitrates_kbps: list[int] = field(default_factory=lambda: [2000, 4000, 6000, 10000, 16000, 20000])
    zoom_min: float = 1.0
    zoom_max: float = 4.0
    zoom_presets: list[float] = field(default_factory=lambda: [1.0, 2.0])
    has_flash: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "resolutions": [[w, h] for w, h in self.resolutions],
            "fps": list(self.fps),
            "bitrates_kbps": list(self.bitrates_kbps),
            "zoom_min": round(self.zoom_min, 2),
            "zoom_max": round(self.zoom_max, 2),
            "zoom_presets": [round(z, 2) for z in self.zoom_presets],
            "has_flash": self.has_flash,
        }

    @classmethod
    def from_dict(cls, obj: dict[str, Any]) -> DeviceCapabilities:
        raw_res = obj.get("resolutions") or []
        resolutions: list[tuple[int, int]] = []
        for item in raw_res:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                w, h = int(item[0]), int(item[1])
                if w >= 160 and h >= 120:
                    resolutions.append((w, h))
        if not resolutions:
            resolutions = [(854, 480), (1280, 720), (1920, 1080)]

        raw_fps = [int(x) for x in (obj.get("fps") or []) if int(x) > 0]
        if not raw_fps:
            raw_fps = [24, 30]

        raw_br = [int(x) for x in (obj.get("bitrates_kbps") or []) if int(x) > 0]
        if not raw_br:
            raw_br = [2000, 4000, 6000, 10000, 16000, 20000]

        z_min = float(obj.get("zoom_min", 1.0))
        z_max = max(z_min, float(obj.get("zoom_max", 4.0)))
        raw_zp = [float(x) for x in (obj.get("zoom_presets") or []) if float(x) > 0]
        if not raw_zp:
            raw_zp = [1.0] if z_max <= 1.2 else [1.0, min(2.0, z_max)]

        return cls(
            resolutions=resolutions,
            fps=raw_fps,
            bitrates_kbps=raw_br,
            zoom_min=z_min,
            zoom_max=z_max,
            zoom_presets=raw_zp,
            has_flash=bool(obj.get("has_flash", True)),
        )


@dataclass(slots=True)
class HelloMessage:
    device: str = "Android"
    width: int = 1280
    height: int = 720
    fps: int = 30
    bitrate_kbps: int = 6000
    codec: str = "h264"
    rotation: int = 0
    rotation_mode: str = "auto"  # "auto" | "manual"
    facing: str = "back"
    torch: bool = False
    zoom: float = 1.0
    capabilities: DeviceCapabilities | None = None

    def to_bytes(self) -> bytes:
        body: dict[str, Any] = {
            "device": self.device,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "bitrate_kbps": self.bitrate_kbps,
            "codec": self.codec,
            "rotation": self.rotation,
            "rotation_mode": self.rotation_mode,
            "facing": self.facing,
            "torch": self.torch,
            "zoom": round(self.zoom, 2),
        }
        if self.capabilities is not None:
            body["capabilities"] = self.capabilities.to_dict()
        return json.dumps(body, separators=(",", ":")).encode("utf-8")

    @classmethod
    def from_bytes(cls, data: bytes) -> HelloMessage:
        obj = json.loads(data.decode("utf-8"))
        caps_raw = obj.get("capabilities")
        caps = DeviceCapabilities.from_dict(caps_raw) if isinstance(caps_raw, dict) else None
        rot_mode = str(obj.get("rotation_mode", "auto"))
        if rot_mode not in ("auto", "manual"):
            rot_mode = "auto"
        return cls(
            device=str(obj.get("device", "Android")),
            width=int(obj.get("width", 1280)),
            height=int(obj.get("height", 720)),
            fps=int(obj.get("fps", 30)),
            bitrate_kbps=int(obj.get("bitrate_kbps", 6000)),
            codec=str(obj.get("codec", "h264")),
            rotation=int(obj.get("rotation", 0)) % 360,
            rotation_mode=rot_mode,
            facing=str(obj.get("facing", "back")),
            torch=bool(obj.get("torch", False)),
            zoom=float(obj.get("zoom", 1.0)),
            capabilities=caps,
        )


@dataclass(slots=True)
class StatusMessage:
    fps: float = 0.0
    target_fps: int = 0
    bitrate_kbps: int = 0
    facing: str = "back"
    torch: bool = False
    zoom: float = 1.0
    rotation_mode: str = "auto"
    rotation: int = 0
    width: int = 0
    height: int = 0
    rtt_ms: int = -1
    loss_pct: float = -1.0

    def to_bytes(self) -> bytes:
        return json.dumps(
            {
                "fps": round(self.fps, 1),
                "target_fps": self.target_fps,
                "bitrate_kbps": self.bitrate_kbps,
                "facing": self.facing,
                "torch": self.torch,
                "zoom": round(self.zoom, 2),
                "rotation_mode": self.rotation_mode,
                "rotation": self.rotation % 360,
                "width": self.width,
                "height": self.height,
                "rtt_ms": self.rtt_ms,
                "loss_pct": round(self.loss_pct, 1),
            },
            separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def from_bytes(cls, data: bytes) -> StatusMessage:
        obj = json.loads(data.decode("utf-8"))
        rot_mode = str(obj.get("rotation_mode", "auto"))
        if rot_mode not in ("auto", "manual"):
            rot_mode = "auto"
        return cls(
            fps=float(obj.get("fps", 0.0)),
            target_fps=int(obj.get("target_fps", 0)),
            bitrate_kbps=int(obj.get("bitrate_kbps", 0)),
            facing=str(obj.get("facing", "back")),
            torch=bool(obj.get("torch", False)),
            zoom=float(obj.get("zoom", 1.0)),
            rotation_mode=rot_mode,
            rotation=int(obj.get("rotation", 0)) % 360,
            width=int(obj.get("width", 0)),
            height=int(obj.get("height", 0)),
            rtt_ms=int(obj.get("rtt_ms", -1)),
            loss_pct=float(obj.get("loss_pct", -1.0)),
        )


@dataclass(slots=True)
class ControlCommand:
    cmd: str
    params: dict[str, Any]

    def to_bytes(self) -> bytes:
        body = {"cmd": self.cmd, **self.params}
        return json.dumps(body, separators=(",", ":")).encode("utf-8")

    @classmethod
    def switch_camera(cls) -> ControlCommand:
        return cls("switch_camera", {})

    @classmethod
    def set_torch(cls, enabled: bool) -> ControlCommand:
        return cls("set_torch", {"enabled": bool(enabled)})

    @classmethod
    def set_zoom(cls, ratio: float) -> ControlCommand:
        return cls("set_zoom", {"ratio": round(float(ratio), 2)})

    @classmethod
    def request_keyframe(cls) -> ControlCommand:
        return cls("request_keyframe", {})

    @classmethod
    def set_stream_config(
        cls,
        width: int,
        height: int,
        fps: int,
        bitrate_kbps: int,
    ) -> ControlCommand:
        return cls(
            "set_stream_config",
            {
                "width": int(width),
                "height": int(height),
                "fps": int(fps),
                "bitrate_kbps": int(bitrate_kbps),
            },
        )

    @classmethod
    def set_rotation_mode(cls, mode: str, rotation: int | None = None) -> ControlCommand:
        safe_mode = "manual" if mode == "manual" else "auto"
        params: dict[str, Any] = {"mode": safe_mode}
        if rotation is not None:
            params["rotation"] = int(rotation) % 360
        return cls("set_rotation_mode", params)


def build_connect_uri(host: str, port: int) -> str:
    return f"vcam://connect?host={host.strip()}&port={int(port)}"


def parse_connect_uri(raw: str) -> tuple[str, int] | None:
    text = raw.strip()
    if not text:
        return None
    if text.startswith("vcam://"):
        parsed = urlparse(text)
        qs = parse_qs(parsed.query)
        host = (qs.get("host") or [""])[0].strip()
        port_str = (qs.get("port") or [""])[0].strip()
        if host and port_str.isdigit():
            port = int(port_str)
            if 1 <= port <= 65535:
                return host, port
        return None
    if ":" in text:
        host, port_str = text.rsplit(":", 1)
        host = host.strip()
        if host and port_str.strip().isdigit():
            port = int(port_str.strip())
            if 1 <= port <= 65535:
                return host, port
    return None
