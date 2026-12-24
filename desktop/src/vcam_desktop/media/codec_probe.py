"""Desktop multi-codec decoder & hardware acceleration probing and dual-end capability intersection."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import logging
import sys

from vcam_desktop.media.decoder import _platform_hw_candidates
from vcam_desktop.protocol.messages import CodecCapabilityInfo

logger = logging.getLogger(__name__)

CODEC_DISPLAY_NAMES: dict[str, str] = {
    "h264": "H.264 (AVC)",
    "hevc": "H.265 (HEVC)",
    "av1": "AV1",
}


@dataclass(frozen=True, slots=True)
class DesktopCodecCapability:
    name: str
    supported: bool
    hw_decode: bool
    hw_backend: str = ""
    raw_ts_supported: bool = True


@dataclass(frozen=True, slots=True)
class NegotiatedCodecOption:
    name: str
    label: str
    enabled: bool
    recommended: bool
    hw_encode: bool
    hw_decode: bool
    decode_backend: str
    raw_ts_supported: bool
    reason: str = ""


def _probe_single_codec_hw(av, codec_name: str) -> tuple[bool, bool, str]:
    codecs = getattr(av, "codecs_available", set())
    if codec_name not in codecs:
        return False, False, ""

    hw_mod = getattr(getattr(av, "codec", None), "hwaccel", None)
    if hw_mod is not None and hasattr(hw_mod, "HWAccel"):
        available = set()
        if hasattr(hw_mod, "hwdevices_available"):
            try:
                available = {str(x).lower() for x in hw_mod.hwdevices_available()}
            except Exception:
                available = set()
        for dev in _platform_hw_candidates():
            if available and dev not in available:
                continue
            try:
                hw = hw_mod.HWAccel(device_type=dev, allow_software_fallback=False)
                ctx = av.CodecContext.create(codec_name, "r", hwaccel=hw)
                if getattr(ctx, "is_hwaccel", False):
                    return True, True, dev
            except Exception:
                continue

    if sys.platform == "darwin":
        vt_name = f"{codec_name}_videotoolbox"
        if vt_name in codecs:
            try:
                av.CodecContext.create(vt_name, "r")
                return True, True, "videotoolbox"
            except Exception:
                pass

    return True, False, "software"


@lru_cache(maxsize=1)
def probe_desktop_codecs() -> dict[str, DesktopCodecCapability]:
    """Probe local desktop decode & GPU HWAccel capabilities for H.264, HEVC, and AV1."""
    try:
        import av
    except ImportError:
        return {
            "h264": DesktopCodecCapability("h264", True, False, "ffmpeg-cli", True),
            "hevc": DesktopCodecCapability("hevc", False, False, "", True),
            "av1": DesktopCodecCapability("av1", False, False, "", False),
        }

    out: dict[str, DesktopCodecCapability] = {}
    for cname in ("h264", "hevc", "av1"):
        supported, hw_ok, backend = _probe_single_codec_hw(av, cname)
        out[cname] = DesktopCodecCapability(
            name=cname,
            supported=supported,
            hw_decode=hw_ok,
            hw_backend=backend,
            raw_ts_supported=(cname in ("h264", "hevc")),
        )
    return out


def select_auto_codec(
    remote_codecs: list[CodecCapabilityInfo] | None,
    desktop_caps: dict[str, DesktopCodecCapability],
    *,
    width: int = 1920,
    height: int = 1080,
    fps: int = 30,
    active_transport: str = "tcp",
    rejected_codecs: set[str] | None = None,
) -> str:
    """Choose the optimal codec automatically from Android HW encode x Desktop decode capabilities."""
    rejected = rejected_codecs or set()
    remote_map = {c.name: c for c in (remote_codecs or [])}

    # Prefer H.265 (HEVC) when BOTH phone HW encode AND desktop HW decode are confirmed
    # and the stream benefits from higher compression (wireless or >= 1080p or >= 60fps).
    hevc_r = remote_map.get("hevc")
    hevc_d = desktop_caps.get("hevc")
    if (
        "hevc" not in rejected
        and hevc_r is not None
        and hevc_r.hw_encode
        and hevc_d is not None
        and hevc_d.supported
        and hevc_d.hw_decode
        and width <= hevc_r.max_width
        and height <= hevc_r.max_height
        and (active_transport == "udp" or max(width, height) >= 1920 or fps >= 60)
    ):
        return "hevc"

    return "h264"


def build_codec_intersection(
    remote_codecs: list[CodecCapabilityInfo] | None,
    desktop_caps: dict[str, DesktopCodecCapability],
    *,
    rejected_codecs: set[str] | None = None,
) -> list[NegotiatedCodecOption]:
    """Build UI-ready codec options with explicit hardware capability badges and guard reasons."""
    rejected = rejected_codecs or set()
    remote_map = {c.name: c for c in (remote_codecs or [])}
    if "h264" not in remote_map:
        remote_map["h264"] = CodecCapabilityInfo(name="h264", hw_encode=True, max_width=3840, max_height=2160)

    auto_choice = select_auto_codec(
        list(remote_map.values()),
        desktop_caps,
        rejected_codecs=rejected,
    )

    options: list[NegotiatedCodecOption] = []
    for cname in ("h264", "hevc", "av1"):
        base_label = CODEC_DISPLAY_NAMES[cname]
        r = remote_map.get(cname)
        d = desktop_caps.get(cname)

        if cname in rejected:
            options.append(
                NegotiatedCodecOption(
                    name=cname,
                    label=f"{base_label} [本会话已熔断回退]",
                    enabled=False,
                    recommended=False,
                    hw_encode=bool(r and r.hw_encode),
                    hw_decode=bool(d and d.hw_decode),
                    decode_backend=d.hw_backend if d else "",
                    raw_ts_supported=bool(d and d.raw_ts_supported),
                    reason="运行时编码或解码失败，已自动回退至 H.264",
                )
            )
            continue

        if r is None or not r.hw_encode:
            if cname == "av1":
                # Keep UI clean: only display AV1 if phone actually exposes a hardware AV1 encoder
                continue
            options.append(
                NegotiatedCodecOption(
                    name=cname,
                    label=f"{base_label} [手机不支持硬编]",
                    enabled=False,
                    recommended=False,
                    hw_encode=False,
                    hw_decode=bool(d and d.hw_decode),
                    decode_backend=d.hw_backend if d else "",
                    raw_ts_supported=bool(d and d.raw_ts_supported),
                    reason="手机端未检测到该格式的硬件编码器",
                )
            )
            continue

        if d is None or not d.supported:
            options.append(
                NegotiatedCodecOption(
                    name=cname,
                    label=f"{base_label} [电脑不支持解码]",
                    enabled=False,
                    recommended=False,
                    hw_encode=True,
                    hw_decode=False,
                    decode_backend="",
                    raw_ts_supported=False,
                    reason="桌面端解码器未启用该格式支持",
                )
            )
            continue

        dec_tag = f"电脑{d.hw_backend.upper()}硬解" if d.hw_decode else "电脑软解"
        ts_note = "" if d.raw_ts_supported else " · 不支持/raw.ts"
        options.append(
            NegotiatedCodecOption(
                name=cname,
                label=f"{base_label} [手机硬编·{dec_tag}{ts_note}]",
                enabled=True,
                recommended=(cname == auto_choice),
                hw_encode=True,
                hw_decode=d.hw_decode,
                decode_backend=d.hw_backend,
                raw_ts_supported=d.raw_ts_supported,
                reason="",
            )
        )

    return options
