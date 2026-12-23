"""Structured JSON message helpers and QR connection URI helpers."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse


@dataclass(slots=True)
class HelloMessage:
    device: str = "Android"
    width: int = 1280
    height: int = 720
    fps: int = 30
    codec: str = "h264"
    rotation: int = 0

    def to_bytes(self) -> bytes:
        return json.dumps(
            {
                "device": self.device,
                "width": self.width,
                "height": self.height,
                "fps": self.fps,
                "codec": self.codec,
                "rotation": self.rotation,
            },
            separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def from_bytes(cls, data: bytes) -> HelloMessage:
        obj = json.loads(data.decode("utf-8"))
        return cls(
            device=str(obj.get("device", "Android")),
            width=int(obj.get("width", 1280)),
            height=int(obj.get("height", 720)),
            fps=int(obj.get("fps", 30)),
            codec=str(obj.get("codec", "h264")),
            rotation=int(obj.get("rotation", 0)),
        )


@dataclass(slots=True)
class StatusMessage:
    fps: float = 0.0
    bitrate_kbps: int = 0
    facing: str = "back"
    torch: bool = False

    def to_bytes(self) -> bytes:
        return json.dumps(
            {
                "fps": round(self.fps, 1),
                "bitrate_kbps": self.bitrate_kbps,
                "facing": self.facing,
                "torch": self.torch,
            },
            separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def from_bytes(cls, data: bytes) -> StatusMessage:
        obj = json.loads(data.decode("utf-8"))
        return cls(
            fps=float(obj.get("fps", 0.0)),
            bitrate_kbps=int(obj.get("bitrate_kbps", 0)),
            facing=str(obj.get("facing", "back")),
            torch=bool(obj.get("torch", False)),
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
        return cls("set_zoom", {"ratio": float(ratio)})

    @classmethod
    def request_keyframe(cls) -> ControlCommand:
        return cls("request_keyframe", {})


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
