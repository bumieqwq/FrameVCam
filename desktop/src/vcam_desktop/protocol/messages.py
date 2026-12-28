"""Structured JSON message helpers, capability schemas, and QR connection URI helpers."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
import ipaddress
from typing import Any
from urllib.parse import parse_qs, quote, urlparse


@dataclass(slots=True)
class CodecCapabilityInfo:
    name: str = "h264"
    hw_encode: bool = True
    max_width: int = 3840
    max_height: int = 2160
    low_latency: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "hw_encode": bool(self.hw_encode),
            "max_w": int(self.max_width),
            "max_h": int(self.max_height),
            "low_latency": bool(self.low_latency),
        }

    @classmethod
    def from_dict(cls, obj: dict[str, Any]) -> CodecCapabilityInfo:
        raw_name = str(obj.get("name", "h264")).strip().lower()
        if raw_name in ("h265", "hevc"):
            name = "hevc"
        elif raw_name in ("av1", "av01"):
            name = "av1"
        else:
            name = "h264"
        return cls(
            name=name,
            hw_encode=bool(obj.get("hw_encode", True)),
            max_width=max(320, int(obj.get("max_w", obj.get("max_width", 3840)))),
            max_height=max(240, int(obj.get("max_h", obj.get("max_height", 2160)))),
            low_latency=bool(obj.get("low_latency", True)),
        )


@dataclass(slots=True)
class DeviceCapabilities:
    resolutions: list[tuple[int, int]] = field(
        default_factory=lambda: [(848, 480), (1280, 720), (1920, 1080)]
    )
    fps: list[int] = field(default_factory=lambda: [24, 30])
    fps_by_resolution: dict[str, list[int]] = field(default_factory=dict)
    bitrates_kbps: list[int] = field(
        default_factory=lambda: [2000, 4000, 6000, 10000, 16000, 20000, 30000, 40000]
    )
    zoom_min: float = 1.0
    zoom_max: float = 4.0
    zoom_presets: list[float] = field(default_factory=lambda: [1.0, 2.0])
    has_flash: bool = True
    codecs: list[CodecCapabilityInfo] = field(
        default_factory=lambda: [CodecCapabilityInfo(name="h264", hw_encode=True)]
    )

    def fps_for_resolution(self, width: int, height: int) -> list[int]:
        key = f"{width}x{height}"
        specific = self.fps_by_resolution.get(key)
        if specific:
            return list(specific)
        return list(self.fps)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "resolutions": [[w, h] for w, h in self.resolutions],
            "fps": list(self.fps),
            "bitrates_kbps": list(self.bitrates_kbps),
            "zoom_min": round(self.zoom_min, 2),
            "zoom_max": round(self.zoom_max, 2),
            "zoom_presets": [round(z, 2) for z in self.zoom_presets],
            "has_flash": self.has_flash,
        }
        if self.fps_by_resolution:
            out["fps_by_resolution"] = {k: list(v) for k, v in self.fps_by_resolution.items()}
        if self.codecs:
            out["codecs"] = [c.to_dict() for c in self.codecs]
        return out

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
            resolutions = [(848, 480), (1280, 720), (1920, 1080)]

        raw_fps = sorted({int(x) for x in (obj.get("fps") or []) if int(x) > 0})
        if not raw_fps:
            raw_fps = [24, 30]

        fps_by_res: dict[str, list[int]] = {}
        raw_map = obj.get("fps_by_resolution")
        if isinstance(raw_map, dict):
            for key, vals in raw_map.items():
                if isinstance(vals, list):
                    cleaned = sorted({int(v) for v in vals if int(v) > 0})
                    if cleaned:
                        fps_by_res[str(key)] = cleaned

        raw_br = sorted({int(x) for x in (obj.get("bitrates_kbps") or []) if int(x) > 0})
        if not raw_br:
            raw_br = [2000, 4000, 6000, 10000, 16000, 20000, 30000, 40000]

        z_min = float(obj.get("zoom_min", 1.0))
        z_max = max(z_min, float(obj.get("zoom_max", 4.0)))
        raw_zp = [float(x) for x in (obj.get("zoom_presets") or []) if float(x) > 0]
        if not raw_zp:
            raw_zp = [1.0] if z_max <= 1.2 else [1.0, min(2.0, z_max)]

        raw_codecs = obj.get("codecs")
        codecs: list[CodecCapabilityInfo] = []
        if isinstance(raw_codecs, list):
            seen_names: set[str] = set()
            for item in raw_codecs:
                if isinstance(item, dict):
                    info = CodecCapabilityInfo.from_dict(item)
                    if info.name not in seen_names:
                        seen_names.add(info.name)
                        codecs.append(info)
        if not codecs:
            codecs = [CodecCapabilityInfo(name="h264", hw_encode=True)]

        return cls(
            resolutions=resolutions,
            fps=raw_fps,
            fps_by_resolution=fps_by_res,
            bitrates_kbps=raw_br,
            zoom_min=z_min,
            zoom_max=z_max,
            zoom_presets=raw_zp,
            has_flash=bool(obj.get("has_flash", True)),
            codecs=codecs,
        )


@dataclass(slots=True)
class HelloMessage:
    device: str = "Android"
    width: int = 1280
    height: int = 720
    fps: int = 30
    bitrate_kbps: int = 6000
    codec: str = "h264"
    codec_mode: str = "auto"  # "auto" | "manual"
    rotation: int = 0
    rotation_mode: str = "auto"  # "auto" | "manual"
    facing: str = "back"
    torch: bool = False
    zoom: float = 1.0
    capabilities: DeviceCapabilities | None = None
    transport_mode: str = "auto"  # "auto" | "udp" | "tcp"
    active_transport: str = "tcp"  # "udp" | "tcp"
    bitrate_mode: str = "auto"  # "auto" | "manual"
    active_bitrate_kbps: int = 0
    camera_state: str = "active"  # "active" | "preempted"

    def to_bytes(self) -> bytes:
        body: dict[str, Any] = {
            "device": self.device,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "bitrate_kbps": self.bitrate_kbps,
            "codec": self.codec,
            "codec_mode": self.codec_mode,
            "rotation": self.rotation,
            "rotation_mode": self.rotation_mode,
            "facing": self.facing,
            "torch": self.torch,
            "zoom": round(self.zoom, 2),
            "transport_mode": self.transport_mode,
            "active_transport": self.active_transport,
            "bitrate_mode": self.bitrate_mode,
            "active_bitrate_kbps": self.active_bitrate_kbps or self.bitrate_kbps,
            "camera_state": self.camera_state,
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
        t_mode = str(obj.get("transport_mode", "auto"))
        if t_mode not in ("auto", "udp", "tcp"):
            t_mode = "auto"
        a_trans = "udp" if str(obj.get("active_transport", "tcp")) == "udp" else "tcp"
        b_mode = "manual" if str(obj.get("bitrate_mode", "auto")) == "manual" else "auto"
        br = int(obj.get("bitrate_kbps", 6000))
        a_br = int(obj.get("active_bitrate_kbps", br)) or br
        c_state = "preempted" if str(obj.get("camera_state", "active")) == "preempted" else "active"
        c_mode = "manual" if str(obj.get("codec_mode", "auto")) == "manual" else "auto"
        raw_codec = str(obj.get("codec", "h264")).strip().lower()
        codec_norm = "hevc" if raw_codec in ("hevc", "h265") else ("av1" if raw_codec in ("av1", "av01") else "h264")
        return cls(
            device=str(obj.get("device", "Android")),
            width=int(obj.get("width", 1280)),
            height=int(obj.get("height", 720)),
            fps=int(obj.get("fps", 30)),
            bitrate_kbps=br,
            codec=codec_norm,
            codec_mode=c_mode,
            rotation=int(obj.get("rotation", 0)) % 360,
            rotation_mode=rot_mode,
            facing=str(obj.get("facing", "back")),
            torch=bool(obj.get("torch", False)),
            zoom=float(obj.get("zoom", 1.0)),
            capabilities=caps,
            transport_mode=t_mode,
            active_transport=a_trans,
            bitrate_mode=b_mode,
            active_bitrate_kbps=a_br,
            camera_state=c_state,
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
    camera_state: str = "active"  # "active" | "preempted"
    transport_mode: str = "auto"  # "auto" | "udp" | "tcp"
    active_transport: str = "tcp"  # "udp" | "tcp"
    bitrate_mode: str = "auto"  # "auto" | "manual"
    active_bitrate_kbps: int = 0
    codec: str = "h264"
    codec_mode: str = "auto"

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
                "camera_state": self.camera_state,
                "transport_mode": self.transport_mode,
                "active_transport": self.active_transport,
                "bitrate_mode": self.bitrate_mode,
                "active_bitrate_kbps": self.active_bitrate_kbps or self.bitrate_kbps,
                "codec": self.codec,
                "codec_mode": self.codec_mode,
            },
            separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def from_bytes(cls, data: bytes) -> StatusMessage:
        obj = json.loads(data.decode("utf-8"))
        rot_mode = str(obj.get("rotation_mode", "auto"))
        if rot_mode not in ("auto", "manual"):
            rot_mode = "auto"
        t_mode = str(obj.get("transport_mode", "auto"))
        if t_mode not in ("auto", "udp", "tcp"):
            t_mode = "auto"
        a_trans = "udp" if str(obj.get("active_transport", "tcp")) == "udp" else "tcp"
        b_mode = "manual" if str(obj.get("bitrate_mode", "auto")) == "manual" else "auto"
        br = int(obj.get("bitrate_kbps", 0))
        a_br = int(obj.get("active_bitrate_kbps", br)) or br
        c_state = "preempted" if str(obj.get("camera_state", "active")) == "preempted" else "active"
        raw_codec = str(obj.get("codec", "h264")).strip().lower()
        codec_norm = "hevc" if raw_codec in ("hevc", "h265") else ("av1" if raw_codec in ("av1", "av01") else "h264")
        c_mode = "manual" if str(obj.get("codec_mode", "auto")) == "manual" else "auto"
        return cls(
            fps=float(obj.get("fps", 0.0)),
            target_fps=int(obj.get("target_fps", 0)),
            bitrate_kbps=br,
            facing=str(obj.get("facing", "back")),
            torch=bool(obj.get("torch", False)),
            zoom=float(obj.get("zoom", 1.0)),
            rotation_mode=rot_mode,
            rotation=int(obj.get("rotation", 0)) % 360,
            width=int(obj.get("width", 0)),
            height=int(obj.get("height", 0)),
            rtt_ms=int(obj.get("rtt_ms", -1)),
            loss_pct=float(obj.get("loss_pct", -1.0)),
            camera_state=c_state,
            transport_mode=t_mode,
            active_transport=a_trans,
            bitrate_mode=b_mode,
            active_bitrate_kbps=a_br,
            codec=codec_norm,
            codec_mode=c_mode,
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

    @classmethod
    def set_transport_mode(cls, mode: str) -> ControlCommand:
        safe_mode = mode if mode in ("auto", "udp", "tcp") else "auto"
        return cls("set_transport_mode", {"mode": safe_mode})

    @classmethod
    def set_bitrate_mode(cls, mode: str, bitrate_kbps: int = 6000) -> ControlCommand:
        safe_mode = "manual" if mode == "manual" else "auto"
        return cls(
            "set_bitrate_mode",
            {"mode": safe_mode, "bitrate_kbps": max(500, int(bitrate_kbps))},
        )

    @classmethod
    def udp_ready(cls, udp_port: int, session_id: int, udp_token: int = 0) -> ControlCommand:
        params: dict[str, object] = {"udp_port": int(udp_port), "session_id": int(session_id) & 0xFFFF}
        if udp_token:
            params["udp_token"] = int(udp_token) & 0xFFFFFFFF
        return cls("udp_ready", params)

    @classmethod
    def set_codec(cls, mode: str, codec: str = "h264") -> ControlCommand:
        safe_mode = "manual" if mode == "manual" else "auto"
        low = codec.strip().lower()
        safe_codec = "hevc" if low in ("hevc", "h265") else ("av1" if low in ("av1", "av01") else "h264")
        return cls("set_codec", {"mode": safe_mode, "codec": safe_codec})

    @classmethod
    def reacquire_camera(cls) -> ControlCommand:
        return cls("reacquire_camera", {})

    @classmethod
    def set_encryption_mode(cls, encrypted: bool) -> ControlCommand:
        return cls("set_encryption_mode", {"encrypted": bool(encrypted)})


@dataclass(slots=True, frozen=True)
class ConnectUri:
    """Parsed VCAM connection target supporting IPv4, IPv6, hostnames, and v2 security params."""

    host: str
    port: int
    version: int = 1
    fingerprint: str = ""
    token: str = ""
    encrypted: bool = True


def is_ipv6_literal(host: str) -> bool:
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if ":" not in cleaned:
        return False
    try:
        ipaddress.IPv6Address(cleaned)
        return True
    except ipaddress.AddressValueError:
        return False


def strip_ipv6_brackets(host: str) -> str:
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        return cleaned[1:-1].strip()
    return cleaned


def format_host_port(host: str, port: int) -> str:
    cleaned = strip_ipv6_brackets(host)
    if ":" in cleaned:
        return f"[{cleaned}]:{int(port)}"
    return f"{cleaned}:{int(port)}"


def build_connect_uri(
    host: str,
    port: int,
    *,
    version: int = 1,
    fingerprint: str = "",
    token: str = "",
    encrypted: bool = True,
) -> str:
    cleaned_host = strip_ipv6_brackets(host)
    encoded_host = quote(cleaned_host, safe=".:-")
    p = int(port)
    if version >= 2 or fingerprint or token or not encrypted:
        parts = [f"v={max(2, int(version))}", f"host={encoded_host}", f"port={p}"]
        if not encrypted:
            parts.append("enc=0")
        else:
            if fingerprint.strip():
                parts.append(f"fp={quote(fingerprint.strip(), safe='-_')}")
            if token.strip():
                parts.append(f"tok={quote(token.strip(), safe='-_')}")
        return "vcam://connect?" + "&".join(parts)
    return f"vcam://connect?host={cleaned_host}&port={p}"


def parse_connect_uri_v2(raw: str) -> ConnectUri | None:
    text = raw.strip()
    if not text:
        return None
    if text.startswith("vcam://"):
        parsed = urlparse(text)
        qs = parse_qs(parsed.query)
        host = strip_ipv6_brackets((qs.get("host") or [""])[0])
        port_str = (qs.get("port") or [""])[0].strip()
        if not host or not port_str.isdigit():
            return None
        port = int(port_str)
        if not (1 <= port <= 65535):
            return None
        ver_str = (qs.get("v") or ["1"])[0].strip()
        version = int(ver_str) if ver_str.isdigit() else 1
        fp = (qs.get("fp") or [""])[0].strip()
        tok = (qs.get("tok") or [""])[0].strip()
        enc_raw = (qs.get("enc") or ["1"])[0].strip().lower()
        encrypted = enc_raw not in ("0", "false", "off", "no")
        if fp or tok or not encrypted:
            version = max(version, 2)
        return ConnectUri(host=host, port=port, version=version, fingerprint=fp, token=tok, encrypted=encrypted)

    # Bracketed IPv6 literal: [fd7a:115c:a1e0::1]:9000
    if text.startswith("["):
        close_idx = text.find("]")
        if close_idx <= 1:
            return None
        host = text[1:close_idx].strip()
        rest = text[close_idx + 1 :].strip()
        if not rest.startswith(":"):
            return None
        port_str = rest[1:].strip()
        if host and port_str.isdigit():
            port = int(port_str)
            if 1 <= port <= 65535:
                return ConnectUri(host=host, port=port, version=1)
        return None

    # Reject bare unbracketed IPv6 without port (contains >= 2 colons)
    if text.count(":") == 1:
        host, port_str = text.split(":", 1)
        host = host.strip()
        if host and port_str.strip().isdigit():
            port = int(port_str.strip())
            if 1 <= port <= 65535:
                return ConnectUri(host=host, port=port, version=1)
    return None


def parse_connect_uri(raw: str) -> tuple[str, int] | None:
    parsed = parse_connect_uri_v2(raw)
    if parsed is None:
        return None
    return parsed.host, parsed.port
