//! Zero-dependency BT.601 NV12 broadcast SMPTE TV "NO SIGNAL" standby test card
//! for `vcam-vcam-dshow` (64-bit & 32-bit WOW64).

/// BT.601 studio color tuple `(Y, U, V)`.
#[derive(Clone, Copy)]
struct YuvColor {
    y: u8,
    u: u8,
    v: u8,
}

const SMPTE_TOP_BARS: [YuvColor; 7] = [
    YuvColor { y: 180, u: 128, v: 128 }, // 75% Silver-White
    YuvColor { y: 162, u: 44, v: 142 },  // 75% Yellow
    YuvColor { y: 131, u: 156, v: 44 },  // 75% Cyan
    YuvColor { y: 112, u: 72, v: 58 },   // 75% Green
    YuvColor { y: 84, u: 184, v: 198 },  // 75% Magenta
    YuvColor { y: 65, u: 100, v: 212 },  // 75% Red
    YuvColor { y: 35, u: 212, v: 114 },  // 75% Blue
];

const SMPTE_MID_BARS: [YuvColor; 7] = [
    YuvColor { y: 35, u: 212, v: 114 },  // Blue
    YuvColor { y: 16, u: 128, v: 128 },  // Black
    YuvColor { y: 84, u: 184, v: 198 },  // Magenta
    YuvColor { y: 16, u: 128, v: 128 },  // Black
    YuvColor { y: 131, u: 156, v: 44 },  // Cyan
    YuvColor { y: 16, u: 128, v: 128 },  // Black
    YuvColor { y: 180, u: 128, v: 128 }, // Silver-White
];

const COLOR_BLACK: YuvColor = YuvColor { y: 16, u: 128, v: 128 };
const COLOR_NAVY_I: YuvColor = YuvColor { y: 33, u: 155, v: 110 };
const COLOR_WHITE_100: YuvColor = YuvColor { y: 235, u: 128, v: 128 };
const COLOR_VIOLET_Q: YuvColor = YuvColor { y: 32, u: 168, v: 144 };
const COLOR_PLUGE_MID: YuvColor = YuvColor { y: 26, u: 128, v: 128 };
const COLOR_PLUGE_HI: YuvColor = YuvColor { y: 42, u: 128, v: 128 };
const COLOR_PLAQUE_BG: YuvColor = YuvColor { y: 22, u: 136, v: 122 };
const COLOR_CYAN_ACCENT: YuvColor = YuvColor { y: 166, u: 168, v: 74 };
const COLOR_TEXT_WHITE: YuvColor = YuvColor { y: 240, u: 128, v: 128 };

fn glyph_5x7(ch: u8) -> [u8; 7] {
    match ch {
        b'A' => [0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11],
        b'C' => [0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E],
        b'E' => [0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F],
        b'F' => [0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10],
        b'G' => [0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0E],
        b'I' => [0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E],
        b'L' => [0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F],
        b'M' => [0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11],
        b'N' => [0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11],
        b'O' => [0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E],
        b'R' => [0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11],
        b'S' => [0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E],
        b'V' => [0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04],
        b'(' => [0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02],
        b')' => [0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08],
        _ => [0x00; 7],
    }
}

fn fill_rect_nv12(
    nv12: &mut [u8],
    w: usize,
    h: usize,
    x0: usize,
    y0: usize,
    x1: usize,
    y1: usize,
    c: YuvColor,
) {
    let x0 = x0.min(w);
    let x1 = x1.min(w);
    let y0 = y0.min(h);
    let y1 = y1.min(h);
    if x0 >= x1 || y0 >= y1 {
        return;
    }
    let y_len = w * h;
    for y in y0..y1 {
        let row = y * w;
        nv12[row + x0..row + x1].fill(c.y);
    }
    let ux0 = x0 & !1;
    let ux1 = (x1 + 1).min(w) & !1;
    let uy0 = y0 / 2;
    let uy1 = ((y1 + 1) / 2).min(h / 2);
    for uy in uy0..uy1 {
        let row = y_len + uy * w;
        let mut x = ux0;
        while x + 1 < ux1 {
            nv12[row + x] = c.u;
            nv12[row + x + 1] = c.v;
            x += 2;
        }
    }
}

fn draw_text_centered_nv12(
    nv12: &mut [u8],
    w: usize,
    h: usize,
    text: &[u8],
    center_y: usize,
    scale: usize,
    color: YuvColor,
) {
    if text.is_empty() || scale == 0 {
        return;
    }
    let char_adv = 6 * scale;
    let total_w = text.len() * char_adv - scale;
    let total_h = 7 * scale;
    let start_x = w.saturating_sub(total_w) / 2;
    let start_y = center_y.saturating_sub(total_h / 2);

    for (i, &ch) in text.iter().enumerate() {
        let bits = glyph_5x7(ch);
        let gx = start_x + i * char_adv;
        for (ry, &row_bits) in bits.iter().enumerate() {
            for rx in 0..5 {
                if (row_bits & (1 << (4 - rx))) != 0 {
                    fill_rect_nv12(
                        nv12,
                        w,
                        h,
                        gx + rx * scale,
                        start_y + ry * scale,
                        gx + (rx + 1) * scale,
                        start_y + (ry + 1) * scale,
                        color,
                    );
                }
            }
        }
    }
}

pub fn build_smpte_standby_nv12(w: usize, h: usize, title: &[u8]) -> Vec<u8> {
    let mut nv12 = vec![0u8; w * h * 3 / 2];
    if w < 16 || h < 16 {
        return nv12;
    }

    let bar_h = ((h * 67) / 100) & !1;
    let strip_h = ((h * 75) / 100) & !1;

    // 1. Top 67%: 7 broadcast SMPTE 75% color bars
    for (i, &c) in SMPTE_TOP_BARS.iter().enumerate() {
        let x0 = ((i * w) / 7) & !1;
        let x1 = if i == 6 { w } else { (((i + 1) * w) / 7) & !1 };
        fill_rect_nv12(&mut nv12, w, h, x0, 0, x1, bar_h, c);
    }

    // 2. Middle 8%: classic SMPTE reverse castellations strip
    for (i, &c) in SMPTE_MID_BARS.iter().enumerate() {
        let x0 = ((i * w) / 7) & !1;
        let x1 = if i == 6 { w } else { (((i + 1) * w) / 7) & !1 };
        fill_rect_nv12(&mut nv12, w, h, x0, bar_h, x1, strip_h, c);
    }

    // 3. Bottom 25%: classic SMPTE calibration deck (-I, 100% White, +Q, Black, PLUGE, Black)
    let b0 = ((w * 18) / 100) & !1;
    let b1 = ((w * 36) / 100) & !1;
    let b2 = ((w * 54) / 100) & !1;
    let b3 = ((w * 72) / 100) & !1;
    let p1 = ((w * 77) / 100) & !1;
    let p2 = ((w * 82) / 100) & !1;
    let p3 = ((w * 87) / 100) & !1;
    fill_rect_nv12(&mut nv12, w, h, 0, strip_h, b0, h, COLOR_NAVY_I);
    fill_rect_nv12(&mut nv12, w, h, b0, strip_h, b1, h, COLOR_WHITE_100);
    fill_rect_nv12(&mut nv12, w, h, b1, strip_h, b2, h, COLOR_VIOLET_Q);
    fill_rect_nv12(&mut nv12, w, h, b2, strip_h, b3, h, COLOR_BLACK);
    fill_rect_nv12(&mut nv12, w, h, b3, strip_h, p1, h, COLOR_BLACK);
    fill_rect_nv12(&mut nv12, w, h, p1, strip_h, p2, h, COLOR_PLUGE_MID);
    fill_rect_nv12(&mut nv12, w, h, p2, strip_h, p3, h, COLOR_PLUGE_HI);
    fill_rect_nv12(&mut nv12, w, h, p3, strip_h, w, h, COLOR_BLACK);

    // 4. Center studio plaque ("FRAMEVCAM" / "NO SIGNAL")
    let min_dim = w.min(h);
    let card_w = ((w * 56) / 100).clamp(140.min(w), 640.min(w)) & !1;
    let card_h = ((min_dim * 24) / 100).clamp(56.min(h), 180.min(h)) & !1;
    let cx0 = ((w - card_w) / 2) & !1;
    let cy0 = ((bar_h.saturating_sub(card_h)) / 2 + (h - bar_h) / 4).min(h - card_h) & !1;
    let cx1 = (cx0 + card_w).min(w);
    let cy1 = (cy0 + card_h).min(h);
    let border = (min_dim / 240).clamp(2, 6) & !1;

    fill_rect_nv12(&mut nv12, w, h, cx0, cy0, cx1, cy1, COLOR_CYAN_ACCENT);
    fill_rect_nv12(
        &mut nv12,
        w,
        h,
        cx0 + border,
        cy0 + border,
        cx1.saturating_sub(border),
        cy1.saturating_sub(border),
        COLOR_PLAQUE_BG,
    );

    let title_scale = (card_w / (title.len().max(1) * 7 + 8)).clamp(2, 10);
    let sub_scale = (title_scale * 2 / 3).max(1);
    let mid_y = cy0 + card_h / 2;
    draw_text_centered_nv12(
        &mut nv12,
        w,
        h,
        title,
        mid_y.saturating_sub(title_scale * 4),
        title_scale,
        COLOR_TEXT_WHITE,
    );
    draw_text_centered_nv12(
        &mut nv12,
        w,
        h,
        b"NO SIGNAL",
        mid_y + title_scale * 4,
        sub_scale,
        COLOR_CYAN_ACCENT,
    );

    nv12
}

pub struct SmpteStandbyCache {
    width: usize,
    height: usize,
    base: Vec<u8>,
    frame: Vec<u8>,
    tick: usize,
}

impl SmpteStandbyCache {
    pub fn new() -> Self {
        Self {
            width: 0,
            height: 0,
            base: Vec::new(),
            frame: Vec::new(),
            tick: 0,
        }
    }

    pub fn next_frame_nv12(&mut self, w: usize, h: usize) -> &[u8] {
        if self.width != w || self.height != h || self.base.len() != w * h * 3 / 2 {
            self.width = w;
            self.height = h;
            self.base = build_smpte_standby_nv12(w, h, b"FRAMEVCAM");
            self.frame.resize(self.base.len(), 0);
        }
        self.frame.copy_from_slice(&self.base);

        // Subtle moving cyan scan pulse along the middle SMPTE divider strip
        let bar_h = ((h * 67) / 100) & !1;
        let strip_h = ((h * 75) / 100) & !1;
        let y0 = (bar_h + 2).min(strip_h);
        let y1 = strip_h.saturating_sub(2).max(y0);
        if y1 > y0 && w >= 32 {
            let pulse_w = (w / 10).max(24) & !1;
            let travel = w + pulse_w;
            let pos = (self.tick * (w / 48).max(4)) % travel;
            let x0 = pos.saturating_sub(pulse_w) & !1;
            let x1 = pos.min(w) & !1;
            if x1 > x0 {
                fill_rect_nv12(&mut self.frame, w, h, x0, y0, x1, y1, COLOR_CYAN_ACCENT);
            }
        }
        self.tick = self.tick.wrapping_add(1);
        &self.frame
    }
}
