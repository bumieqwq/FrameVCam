#pragma once

// Zero-dependency BT.601 NV12 broadcast SMPTE TV "NO SIGNAL" standby test card
// for FrameVCam (MF) — visually aligned with vcam-vcam-dshow standby_card.rs.

#include <algorithm>
#include <cstdint>
#include <cstring>
#include <vector>

namespace vcam_mf {

struct YuvColor {
    uint8_t y;
    uint8_t u;
    uint8_t v;
};

inline constexpr YuvColor kSmpteTopBars[7] = {
    { 180, 128, 128 }, // 75% Silver-White
    { 162,  44, 142 }, // 75% Yellow
    { 131, 156,  44 }, // 75% Cyan
    { 112,  72,  58 }, // 75% Green
    {  84, 184, 198 }, // 75% Magenta
    {  65, 100, 212 }, // 75% Red
    {  35, 212, 114 }, // 75% Blue
};

inline constexpr YuvColor kSmpteMidBars[7] = {
    {  35, 212, 114 }, // Blue
    {  16, 128, 128 }, // Black
    {  84, 184, 198 }, // Magenta
    {  16, 128, 128 }, // Black
    { 131, 156,  44 }, // Cyan
    {  16, 128, 128 }, // Black
    { 180, 128, 128 }, // Silver-White
};

inline constexpr YuvColor kColorBlack      = {  16, 128, 128 };
inline constexpr YuvColor kColorNavyI      = {  33, 155, 110 };
inline constexpr YuvColor kColorWhite100   = { 235, 128, 128 };
inline constexpr YuvColor kColorVioletQ    = {  32, 168, 144 };
inline constexpr YuvColor kColorPlugeMid   = {  26, 128, 128 };
inline constexpr YuvColor kColorPlugeHi    = {  42, 128, 128 };
inline constexpr YuvColor kColorPlaqueBg   = {  22, 136, 122 };
inline constexpr YuvColor kColorCyanAccent = { 166, 168,  74 };
inline constexpr YuvColor kColorTextWhite  = { 240, 128, 128 };

inline void GetGlyph5x7(char ch, uint8_t out[7]) noexcept {
    static constexpr uint8_t kBlank[7] = { 0, 0, 0, 0, 0, 0, 0 };
    const uint8_t* src = kBlank;
    switch (ch) {
        case 'A': { static constexpr uint8_t g[7] = { 0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11 }; src = g; break; }
        case 'C': { static constexpr uint8_t g[7] = { 0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E }; src = g; break; }
        case 'E': { static constexpr uint8_t g[7] = { 0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F }; src = g; break; }
        case 'F': { static constexpr uint8_t g[7] = { 0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10 }; src = g; break; }
        case 'G': { static constexpr uint8_t g[7] = { 0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0E }; src = g; break; }
        case 'I': { static constexpr uint8_t g[7] = { 0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E }; src = g; break; }
        case 'L': { static constexpr uint8_t g[7] = { 0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F }; src = g; break; }
        case 'M': { static constexpr uint8_t g[7] = { 0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11 }; src = g; break; }
        case 'N': { static constexpr uint8_t g[7] = { 0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11 }; src = g; break; }
        case 'O': { static constexpr uint8_t g[7] = { 0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E }; src = g; break; }
        case 'R': { static constexpr uint8_t g[7] = { 0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11 }; src = g; break; }
        case 'S': { static constexpr uint8_t g[7] = { 0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E }; src = g; break; }
        case 'V': { static constexpr uint8_t g[7] = { 0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04 }; src = g; break; }
        case '(': { static constexpr uint8_t g[7] = { 0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02 }; src = g; break; }
        case ')': { static constexpr uint8_t g[7] = { 0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08 }; src = g; break; }
        default: break;
    }
    std::memcpy(out, src, 7);
}

inline void FillRectNv12(
    uint8_t* nv12,
    uint32_t w,
    uint32_t h,
    uint32_t x0,
    uint32_t y0,
    uint32_t x1,
    uint32_t y1,
    YuvColor c
) noexcept {
    x0 = std::min(x0, w);
    x1 = std::min(x1, w);
    y0 = std::min(y0, h);
    y1 = std::min(y1, h);
    if (x0 >= x1 || y0 >= y1) return;

    const size_t yLen = static_cast<size_t>(w) * h;
    for (uint32_t y = y0; y < y1; ++y) {
        std::memset(nv12 + static_cast<size_t>(y) * w + x0, c.y, x1 - x0);
    }
    const uint32_t ux0 = x0 & ~1u;
    const uint32_t ux1 = std::min(x1 + 1u, w) & ~1u;
    const uint32_t uy0 = y0 / 2u;
    const uint32_t uy1 = std::min((y1 + 1u) / 2u, h / 2u);
    for (uint32_t uy = uy0; uy < uy1; ++uy) {
        uint8_t* row = nv12 + yLen + static_cast<size_t>(uy) * w;
        for (uint32_t x = ux0; x + 1u < ux1; x += 2u) {
            row[x] = c.u;
            row[x + 1u] = c.v;
        }
    }
}

inline void DrawTextCenteredNv12(
    uint8_t* nv12,
    uint32_t w,
    uint32_t h,
    const char* text,
    uint32_t centerY,
    uint32_t scale,
    YuvColor c
) noexcept {
    const size_t len = std::strlen(text);
    if (len == 0 || scale == 0) return;
    const uint32_t charAdv = 6u * scale;
    const uint32_t totalW = static_cast<uint32_t>(len) * charAdv - scale;
    const uint32_t totalH = 7u * scale;
    const uint32_t startX = (w > totalW) ? (w - totalW) / 2u : 0u;
    const uint32_t startY = (centerY > totalH / 2u) ? (centerY - totalH / 2u) : 0u;

    for (size_t i = 0; i < len; ++i) {
        uint8_t bits[7]{};
        GetGlyph5x7(text[i], bits);
        const uint32_t gx = startX + static_cast<uint32_t>(i) * charAdv;
        for (uint32_t ry = 0; ry < 7u; ++ry) {
            for (uint32_t rx = 0; rx < 5u; ++rx) {
                if ((bits[ry] & (1u << (4u - rx))) != 0u) {
                    FillRectNv12(
                        nv12, w, h,
                        gx + rx * scale,
                        startY + ry * scale,
                        gx + (rx + 1u) * scale,
                        startY + (ry + 1u) * scale,
                        c
                    );
                }
            }
        }
    }
}

inline void BuildSmpteStandbyCardNv12(
    std::vector<uint8_t>& out,
    uint32_t w,
    uint32_t h,
    const char* title = "FRAMEVCAM (MF)"
) {
    out.assign(static_cast<size_t>(w) * h * 3u / 2u, 0);
    if (w < 16u || h < 16u) return;

    uint8_t* nv12 = out.data();
    const uint32_t barH = ((h * 67u) / 100u) & ~1u;
    const uint32_t stripH = ((h * 75u) / 100u) & ~1u;

    // 1. Top 67%: 7 SMPTE 75% vertical color bars
    for (uint32_t i = 0; i < 7u; ++i) {
        const uint32_t x0 = ((i * w) / 7u) & ~1u;
        const uint32_t x1 = (i == 6u) ? w : ((((i + 1u) * w) / 7u) & ~1u);
        FillRectNv12(nv12, w, h, x0, 0, x1, barH, kSmpteTopBars[i]);
    }

    // 2. Middle 8%: SMPTE reverse castellations strip
    for (uint32_t i = 0; i < 7u; ++i) {
        const uint32_t x0 = ((i * w) / 7u) & ~1u;
        const uint32_t x1 = (i == 6u) ? w : ((((i + 1u) * w) / 7u) & ~1u);
        FillRectNv12(nv12, w, h, x0, barH, x1, stripH, kSmpteMidBars[i]);
    }

    // 3. Bottom 25%: SMPTE -I / 100% White / +Q / Black / PLUGE
    const uint32_t b0 = ((w * 18u) / 100u) & ~1u;
    const uint32_t b1 = ((w * 36u) / 100u) & ~1u;
    const uint32_t b2 = ((w * 54u) / 100u) & ~1u;
    const uint32_t b3 = ((w * 72u) / 100u) & ~1u;
    const uint32_t p1 = ((w * 77u) / 100u) & ~1u;
    const uint32_t p2 = ((w * 82u) / 100u) & ~1u;
    const uint32_t p3 = ((w * 87u) / 100u) & ~1u;
    FillRectNv12(nv12, w, h, 0, stripH, b0, h, kColorNavyI);
    FillRectNv12(nv12, w, h, b0, stripH, b1, h, kColorWhite100);
    FillRectNv12(nv12, w, h, b1, stripH, b2, h, kColorVioletQ);
    FillRectNv12(nv12, w, h, b2, stripH, b3, h, kColorBlack);
    FillRectNv12(nv12, w, h, b3, stripH, p1, h, kColorBlack);
    FillRectNv12(nv12, w, h, p1, stripH, p2, h, kColorPlugeMid);
    FillRectNv12(nv12, w, h, p2, stripH, p3, h, kColorPlugeHi);
    FillRectNv12(nv12, w, h, p3, stripH, w, h, kColorBlack);

    // 4. Centered dark-glass studio plaque ("FRAMEVCAM (MF)" / "NO SIGNAL")
    const uint32_t minDim = std::min(w, h);
    const uint32_t cardW = std::clamp((w * 58u) / 100u, std::min(160u, w), std::min(680u, w)) & ~1u;
    const uint32_t cardH = std::clamp((minDim * 24u) / 100u, std::min(56u, h), std::min(180u, h)) & ~1u;
    const uint32_t cx0 = ((w - cardW) / 2u) & ~1u;
    const uint32_t cy0 = std::min((barH > cardH ? (barH - cardH) / 2u : 0u) + (h - barH) / 4u, h - cardH) & ~1u;
    const uint32_t cx1 = std::min(cx0 + cardW, w);
    const uint32_t cy1 = std::min(cy0 + cardH, h);
    const uint32_t border = std::clamp(minDim / 240u, 2u, 6u) & ~1u;

    FillRectNv12(nv12, w, h, cx0, cy0, cx1, cy1, kColorCyanAccent);
    FillRectNv12(nv12, w, h, cx0 + border, cy0 + border,
        cx1 > border ? cx1 - border : cx0,
        cy1 > border ? cy1 - border : cy0,
        kColorPlaqueBg);

    const uint32_t titleLen = static_cast<uint32_t>(std::max<size_t>(1, std::strlen(title)));
    const uint32_t titleScale = std::clamp(cardW / (titleLen * 7u + 8u), 2u, 9u);
    const uint32_t subScale = std::max(1u, (titleScale * 2u) / 3u);
    const uint32_t midY = cy0 + cardH / 2u;
    DrawTextCenteredNv12(nv12, w, h, title, midY > titleScale * 4u ? midY - titleScale * 4u : midY, titleScale, kColorTextWhite);
    DrawTextCenteredNv12(nv12, w, h, "NO SIGNAL", midY + titleScale * 4u, subScale, kColorCyanAccent);
}

inline void OverlaySmpteHeartbeatPulseNv12(uint8_t* nv12, uint32_t w, uint32_t h, uint64_t tick) noexcept {
    if (w < 32u || h < 32u) return;
    const uint32_t barH = ((h * 67u) / 100u) & ~1u;
    const uint32_t stripH = ((h * 75u) / 100u) & ~1u;
    const uint32_t y0 = std::min(barH + 2u, stripH);
    const uint32_t y1 = (stripH > 2u && stripH - 2u > y0) ? (stripH - 2u) : y0;
    if (y1 <= y0) return;

    const uint32_t pulseW = std::max(24u, w / 10u) & ~1u;
    const uint32_t travel = w + pulseW;
    const uint32_t step = std::max(4u, w / 48u);
    const uint32_t pos = static_cast<uint32_t>((tick * step) % travel);
    const uint32_t x0 = (pos > pulseW ? pos - pulseW : 0u) & ~1u;
    const uint32_t x1 = std::min(pos, w) & ~1u;
    if (x1 > x0) {
        FillRectNv12(nv12, w, h, x0, y0, x1, y1, kColorCyanAccent);
    }
}

} // namespace vcam_mf
