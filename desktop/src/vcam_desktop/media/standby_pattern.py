"""Studio SMPTE-inspired animated standby test pattern for camera preemption keep-alive."""

from __future__ import annotations

import time
from functools import lru_cache

import numpy as np
from PIL import Image, ImageDraw, ImageFont

_BAR_COLORS: tuple[tuple[int, int, int], ...] = (
    (192, 192, 192),  # Light Gray
    (192, 192, 0),    # Yellow
    (0, 192, 192),    # Cyan
    (0, 192, 0),      # Green
    (192, 0, 192),    # Magenta
    (192, 0, 0),      # Red
    (0, 0, 192),      # Blue
)


@lru_cache(maxsize=8)
def _build_base_card(width: int, height: int) -> np.ndarray:
    w = max(160, int(width))
    h = max(120, int(height))

    canvas = np.zeros((h, w, 3), dtype=np.uint8)

    # Top 68% subtle studio color bars (dimmed to look clean behind overlay card)
    bar_h = int(h * 0.68)
    n_bars = len(_BAR_COLORS)
    for idx, rgb in enumerate(_BAR_COLORS):
        x0 = (idx * w) // n_bars
        x1 = ((idx + 1) * w) // n_bars
        dimmed = tuple(int(c * 0.42) for c in rgb)
        canvas[:bar_h, x0:x1] = dimmed

    # Middle 8% accent strip
    strip_h = int(h * 0.76)
    canvas[bar_h:strip_h, :] = (18, 28, 46)

    # Bottom 24% deep charcoal studio floor
    canvas[strip_h:, :] = (11, 17, 32)

    img = Image.fromarray(canvas)
    draw = ImageDraw.Draw(img)

    # Center info panel
    card_w = min(int(w * 0.78), 540)
    card_h = min(int(h * 0.34), 170)
    cx0 = (w - card_w) // 2
    cy0 = (h - card_h) // 2
    cx1 = cx0 + card_w
    cy1 = cy0 + card_h

    draw.rounded_rectangle([cx0, cy0, cx1, cy1], radius=14, fill=(15, 23, 42), outline=(56, 189, 248), width=2)

    try:
        title_font = ImageFont.truetype("arial.ttf", max(14, min(24, w // 36)))
        sub_font = ImageFont.truetype("arial.ttf", max(11, min(16, w // 56)))
    except OSError:
        title_font = ImageFont.load_default()
        sub_font = ImageFont.load_default()

    title = "FRAMEVCAM STANDBY  |  CAMERA IN USE"
    sub = "Tap phone preview to reacquire camera  (Connection Alive)"

    tb = draw.textbbox((0, 0), title, font=title_font)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    draw.text((w // 2 - tw // 2, cy0 + card_h // 2 - th - 10), title, fill=(248, 250, 252), font=title_font)

    sb = draw.textbbox((0, 0), sub, font=sub_font)
    sw = sb[2] - sb[0]
    draw.text((w // 2 - sw // 2, cy0 + card_h // 2 + 8), sub, fill=(148, 163, 184), font=sub_font)

    return np.ascontiguousarray(np.asarray(img, dtype=np.uint8))


def render_standby_frame(width: int, height: int, phase_sec: float | None = None) -> np.ndarray:
    """Returns a contiguous RGB24 (height, width, 3) animated studio standby frame."""
    t = time.monotonic() if phase_sec is None else phase_sec
    base = _build_base_card(width, height).copy()
    h, w = base.shape[:2]

    # Subtle animated cyan scan pulse along the divider strip so downstream apps confirm live stream
    strip_y0 = int(h * 0.68) + 2
    strip_y1 = min(h, int(h * 0.76) - 2)
    if strip_y1 > strip_y0:
        pulse_w = max(24, w // 8)
        pos = int(((t * 0.45) % 1.0) * (w + pulse_w)) - pulse_w
        x0 = max(0, pos)
        x1 = min(w, pos + pulse_w)
        if x1 > x0:
            base[strip_y0:strip_y1, x0:x1] = (56, 189, 248)

    return base
