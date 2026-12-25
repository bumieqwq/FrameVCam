"""Interactive video preview canvas with draggable & 8-handle resizable ROI crop box."""

from __future__ import annotations

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QImage, QMouseEvent, QPainter, QPen, QRegion
from PySide6.QtWidgets import QWidget

from vcam_desktop.media.pipeline import MIN_CROP_FRACTION, CropRect
from vcam_desktop.ui.i18n import normalize_lang, tr
from vcam_desktop.ui.icons import load_pixmap
from vcam_desktop.ui.theme import PALETTE, RADIUS

ASPECT_RATIOS: dict[str, float | None] = {
    "match_input": None,   # dynamically resolved from source frame size (100% full input)
    "match_output": None,  # dynamically resolved from _out_target_size
    "free": None,
    "16:9": 16.0 / 9.0,
    "9:16": 9.0 / 16.0,
    "4:3": 4.0 / 3.0,
    "1:1": 1.0,
}

HANDLE_RADIUS = 6.0
HIT_TOLERANCE = 11.0


class CropCanvas(QWidget):
    """Displays live RGB frames and lets users move/resize the virtual camera crop box."""

    crop_changed = Signal(object)  # emits CropRect

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setMinimumSize(480, 320)

        self._frame_rgb: np.ndarray | None = None
        self._qimage: QImage | None = None
        self._image_rect = QRectF()
        self._crop = CropRect(0.0, 0.0, 1.0, 1.0)
        self._aspect_mode: str = "16:9"
        self._preview_output_only: bool = False
        self._out_target_size: tuple[int, int] = (1280, 720)
        self._last_edit_frame_size: tuple[int, int] | None = None
        self._pending_maximize_crop: bool = False

        # Optional minimal Theater Mode HUD overlay (top-right inside canvas)
        self._lang: str = "zh"
        self._hud_visible: bool = False
        self._hud_text: str = ""
        self._hud_level: str = "idle"
        self._last_badge_rect = QRectF()

        # Drag interaction state
        self._drag_mode: str | None = None  # "move" or handle id ("tl","t","tr","r","br","b","bl","l")
        self._drag_start_pos = QPointF()
        self._drag_start_crop = self._crop

    @property
    def crop_rect(self) -> CropRect:
        return self._crop

    @property
    def has_frame(self) -> bool:
        return self._qimage is not None

    def _active_aspect_ratio(self) -> float | None:
        if self._aspect_mode == "match_input":
            src = self._active_source_size()
            if src is None:
                return None
            return float(src[0]) / float(max(1, src[1]))
        if self._aspect_mode == "match_output":
            ow, oh = self._out_target_size
            return float(ow) / float(max(1, oh))
        return ASPECT_RATIOS.get(self._aspect_mode)

    def _active_source_size(self) -> tuple[int, int] | None:
        if self._last_edit_frame_size is not None:
            return self._last_edit_frame_size
        if self._frame_rgb is not None and not self._preview_output_only:
            h, w = self._frame_rgb.shape[:2]
            return w, h
        return None

    def get_crop_pixel_size(self) -> tuple[int, int] | None:
        src = self._active_source_size()
        if src is None:
            return None
        src_w, src_h = src
        x0, y0, x1, y1 = self._crop.to_pixel_box(src_w, src_h)
        return x1 - x0, y1 - y0

    def set_output_target_size(
        self,
        width: int,
        height: int,
        *,
        maximize_crop: bool = True,
    ) -> None:
        self._out_target_size = (max(16, width), max(16, height))
        if self._aspect_mode == "match_output" and maximize_crop:
            ratio = self._active_aspect_ratio()
            src = self._active_source_size()
            if ratio is not None:
                if src is not None:
                    self._pending_maximize_crop = False
                    self._crop = CropRect.max_fitted_to_aspect(ratio, src[0], src[1])
                    self.crop_changed.emit(self._crop)
                else:
                    self._pending_maximize_crop = True
        self.update()

    def set_preview_output_only(self, enabled: bool) -> None:
        self._preview_output_only = enabled
        self._drag_mode = None
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.update()

    def set_language(self, lang: str) -> None:
        self._lang = normalize_lang(lang)
        self.update()

    def set_hud_overlay(self, visible: bool, text: str = "", level: str = "idle") -> None:
        """Toggle minimal floating HUD badge (used when Inspector is collapsed in Theater Mode)."""
        self._hud_visible = bool(visible)
        self._hud_text = text
        self._hud_level = level
        self.update()

    def set_aspect_mode(self, mode: str, adjust_now: bool = True) -> None:
        if mode not in ASPECT_RATIOS:
            mode = "free"
        self._aspect_mode = mode
        if mode == "match_input":
            self._pending_maximize_crop = False
            if adjust_now:
                self._crop = CropRect(0.0, 0.0, 1.0, 1.0)
                self.crop_changed.emit(self._crop)
            self.update()
            return
        ratio = self._active_aspect_ratio()
        if adjust_now and ratio is not None:
            src = self._active_source_size()
            if src is not None:
                self._pending_maximize_crop = False
                self._crop = CropRect.max_fitted_to_aspect(ratio, src[0], src[1])
                self.crop_changed.emit(self._crop)
            else:
                self._pending_maximize_crop = True
        elif mode == "free":
            self._pending_maximize_crop = False
        self.update()

    def set_crop_rect(self, crop: CropRect, emit_signal: bool = False) -> None:
        self._crop = crop.clamped()
        self._pending_maximize_crop = False
        if emit_signal:
            self.crop_changed.emit(self._crop)
        self.update()

    def reset_crop(self) -> None:
        ratio = self._active_aspect_ratio()
        src = self._active_source_size()
        if ratio is not None and src is not None:
            self._crop = CropRect.max_fitted_to_aspect(ratio, src[0], src[1])
        else:
            self._crop = CropRect(0.0, 0.0, 1.0, 1.0)
        self._pending_maximize_crop = False
        self.crop_changed.emit(self._crop)
        self.update()

    def center_crop(self) -> None:
        c = self._crop.clamped()
        self._crop = CropRect((1.0 - c.w) * 0.5, (1.0 - c.h) * 0.5, c.w, c.h).clamped()
        self.crop_changed.emit(self._crop)
        self.update()

    def set_frame(
        self,
        frame_rgb: np.ndarray | None,
        *,
        is_source_frame: bool = True,
        logical_source_size: tuple[int, int] | None = None,
    ) -> None:
        if frame_rgb is None:
            self._frame_rgb = None
            self._qimage = None
            self._last_edit_frame_size = None
            self.update()
            return

        if not frame_rgb.flags["C_CONTIGUOUS"]:
            frame_rgb = np.ascontiguousarray(frame_rgb)
        self._frame_rgb = frame_rgb
        h, w, _ = frame_rgb.shape
        # Keep reference to frame_rgb so QImage buffer stays valid
        self._qimage = QImage(frame_rgb.data, w, h, w * 3, QImage.Format.Format_RGB888)

        if is_source_frame and not self._preview_output_only:
            eff_size = (
                (int(logical_source_size[0]), int(logical_source_size[1]))
                if (logical_source_size is not None and logical_source_size[0] > 0 and logical_source_size[1] > 0)
                else (w, h)
            )
            prev_size = self._last_edit_frame_size
            self._last_edit_frame_size = eff_size
            ratio = self._active_aspect_ratio()
            aspect_changed = False
            if prev_size is not None and prev_size != eff_size:
                prev_aspect = float(prev_size[0]) / float(max(1, prev_size[1]))
                cur_aspect = float(eff_size[0]) / float(max(1, eff_size[1]))
                aspect_changed = abs(prev_aspect - cur_aspect) > 1e-3

            if self._aspect_mode == "match_input" and aspect_changed:
                self._pending_maximize_crop = False
                self._crop = CropRect(0.0, 0.0, 1.0, 1.0)
                self.crop_changed.emit(self._crop)
            elif ratio is not None and (
                self._pending_maximize_crop
                or (self._aspect_mode == "match_output" and aspect_changed)
            ):
                self._pending_maximize_crop = False
                self._crop = CropRect.max_fitted_to_aspect(ratio, eff_size[0], eff_size[1])
                self.crop_changed.emit(self._crop)

        self.update()

    def _compute_image_rect(self) -> QRectF:
        if self._qimage is None or self._qimage.isNull():
            return QRectF()
        margin = 16.0
        avail_w = max(10.0, self.width() - 2 * margin)
        avail_h = max(10.0, self.height() - 2 * margin)
        img_w = float(self._qimage.width())
        img_h = float(self._qimage.height())
        scale = min(avail_w / img_w, avail_h / img_h)
        draw_w = img_w * scale
        draw_h = img_h * scale
        x = (self.width() - draw_w) * 0.5
        y = (self.height() - draw_h) * 0.5
        return QRectF(x, y, draw_w, draw_h)

    def _crop_to_widget_rect(self, crop: CropRect, img_rect: QRectF) -> QRectF:
        return QRectF(
            img_rect.x() + crop.x * img_rect.width(),
            img_rect.y() + crop.y * img_rect.height(),
            crop.w * img_rect.width(),
            crop.h * img_rect.height(),
        )

    def _handle_points(self, r: QRectF) -> dict[str, QPointF]:
        cx = r.center().x()
        cy = r.center().y()
        return {
            "tl": r.topLeft(),
            "t": QPointF(cx, r.top()),
            "tr": r.topRight(),
            "r": QPointF(r.right(), cy),
            "br": r.bottomRight(),
            "b": QPointF(cx, r.bottom()),
            "bl": r.bottomLeft(),
            "l": QPointF(r.left(), cy),
        }

    def _hit_test(self, pos: QPointF) -> str | None:
        if self._preview_output_only or self._image_rect.isEmpty():
            return None
        crop_r = self._crop_to_widget_rect(self._crop, self._image_rect)
        for name, pt in self._handle_points(crop_r).items():
            if (pos - pt).manhattanLength() <= HIT_TOLERANCE * 1.4:
                return name
        if crop_r.contains(pos):
            return "move"
        return None

    def _cursor_for_hit(self, hit: str | None) -> Qt.CursorShape:
        mapping = {
            "tl": Qt.CursorShape.SizeFDiagCursor,
            "br": Qt.CursorShape.SizeFDiagCursor,
            "tr": Qt.CursorShape.SizeBDiagCursor,
            "bl": Qt.CursorShape.SizeBDiagCursor,
            "t": Qt.CursorShape.SizeVerCursor,
            "b": Qt.CursorShape.SizeVerCursor,
            "l": Qt.CursorShape.SizeHorCursor,
            "r": Qt.CursorShape.SizeHorCursor,
            "move": Qt.CursorShape.SizeAllCursor,
        }
        return mapping.get(hit or "", Qt.CursorShape.ArrowCursor)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position()
        hit = self._hit_test(pos)
        if hit is not None:
            self._drag_mode = hit
            self._drag_start_pos = pos
            self._drag_start_crop = self._crop
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        if self._drag_mode is None:
            self.setCursor(self._cursor_for_hit(self._hit_test(pos)))
            return

        if self._image_rect.isEmpty():
            return

        dx = (pos.x() - self._drag_start_pos.x()) / max(1.0, self._image_rect.width())
        dy = (pos.y() - self._drag_start_pos.y()) / max(1.0, self._image_rect.height())
        sc = self._drag_start_crop

        if self._drag_mode == "move":
            nx = max(0.0, min(1.0 - sc.w, sc.x + dx))
            ny = max(0.0, min(1.0 - sc.h, sc.y + dy))
            self._crop = CropRect(nx, ny, sc.w, sc.h).clamped()
            self.crop_changed.emit(self._crop)
            self.update()
            return

        left = sc.x
        top = sc.y
        right = sc.x + sc.w
        bottom = sc.y + sc.h

        if "l" in self._drag_mode:
            left = max(0.0, min(right - MIN_CROP_FRACTION, sc.x + dx))
        if "r" in self._drag_mode:
            right = min(1.0, max(left + MIN_CROP_FRACTION, sc.x + sc.w + dx))
        if "t" in self._drag_mode:
            top = max(0.0, min(bottom - MIN_CROP_FRACTION, sc.y + dy))
        if "b" in self._drag_mode:
            bottom = min(1.0, max(top + MIN_CROP_FRACTION, sc.y + sc.h + dy))

        ratio = self._active_aspect_ratio()
        if ratio is not None and self._frame_rgb is not None:
            src_h, src_w = self._frame_rgb.shape[:2]
            # Convert normalized dimensions to pixel space, enforce ratio, then back
            px_w = (right - left) * src_w
            px_h = (bottom - top) * src_h

            if self._drag_mode in ("l", "r"):
                px_h = px_w / ratio
                cy = (top + bottom) * 0.5 * src_h
                top = (cy - px_h * 0.5) / src_h
                bottom = (cy + px_h * 0.5) / src_h
            elif self._drag_mode in ("t", "b"):
                px_w = px_h * ratio
                cx = (left + right) * 0.5 * src_w
                left = (cx - px_w * 0.5) / src_w
                right = (cx + px_w * 0.5) / src_w
            else:
                # Corner drag: drive from dominant axis while anchoring opposite corner
                if px_w / max(1.0, px_h) > ratio:
                    px_w = px_h * ratio
                else:
                    px_h = px_w / ratio
                nw = px_w / src_w
                nh = px_h / src_h
                if "l" in self._drag_mode:
                    left = right - nw
                else:
                    right = left + nw
                if "t" in self._drag_mode:
                    top = bottom - nh
                else:
                    bottom = top + nh

            # Clamp within [0, 1] while preserving ratio
            if left < 0.0 or top < 0.0 or right > 1.0 or bottom > 1.0:
                candidate = CropRect(left, top, right - left, bottom - top).fitted_to_aspect(
                    ratio, src_w, src_h
                )
                self._crop = candidate
            else:
                self._crop = CropRect(left, top, right - left, bottom - top).clamped()
        else:
            self._crop = CropRect(left, top, right - left, bottom - top).clamped()

        self.crop_changed.emit(self._crop)
        self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._drag_mode is not None:
            self._drag_mode = None
            self.setCursor(self._cursor_for_hit(self._hit_test(event.position())))
            event.accept()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), QColor(PALETTE["bg_canvas"]))

        if self._qimage is None or self._qimage.isNull():
            self._image_rect = QRectF()
            self._last_badge_rect = QRectF()
            self._paint_empty_state(painter)
        else:
            self._image_rect = self._compute_image_rect()
            painter.drawImage(self._image_rect, self._qimage)

            if not self._preview_output_only:
                self._paint_crop_overlay(painter, self._image_rect)
            else:
                self._last_badge_rect = self._paint_badge(
                    painter,
                    QPointF(self._image_rect.left() + 8, self._image_rect.top() + 8),
                    tr(
                        "canvas.badge_output",
                        self._lang,
                        w=self._out_target_size[0],
                        h=self._out_target_size[1],
                    ),
                    bg=QColor(PALETTE["live_bg"]),
                    border=QColor(PALETTE["live_border"]),
                    fg=QColor(PALETTE["live_text"]),
                    bounds=self._image_rect,
                )

        if self._hud_visible and self._hud_text:
            self._paint_hud_overlay(painter)

        painter.end()

    def _paint_hud_overlay(self, painter: QPainter) -> None:
        color_map = {
            "ok": (PALETTE["live_bg"], PALETTE["live_border"], PALETTE["live_text"]),
            "warn": (PALETTE["warn_bg"], PALETTE["warn_border"], PALETTE["warn_text"]),
            "idle": (PALETTE["bg_elevated"], PALETTE["border_control"], PALETTE["text_secondary"]),
        }
        bg_hex, border_hex, fg_hex = color_map.get(self._hud_level, color_map["idle"])
        font = QFont(self.font())
        font.setPointSize(9)
        font.setBold(True)
        painter.setFont(font)
        fm = painter.fontMetrics()
        tw = fm.horizontalAdvance(self._hud_text) + 16
        if not self._image_rect.isEmpty():
            pos = QPointF(max(self._image_rect.left() + 14.0, self._image_rect.right() - tw - 14.0), self._image_rect.top() + 8.0)
            bounds = self._image_rect
        else:
            pos = QPointF(max(12.0, self.width() - tw - 12.0), 12.0)
            bounds = QRectF(self.rect())
        self._paint_badge(
            painter,
            pos,
            self._hud_text,
            bg=QColor(bg_hex),
            border=QColor(border_hex),
            fg=QColor(fg_hex),
            bounds=bounds,
        )

    def _paint_empty_state(self, painter: QPainter) -> None:
        cx = self.width() * 0.5
        cy = self.height() * 0.5
        pm = load_pixmap("videocam-off-outline", PALETTE["border_hover"], 44)
        painter.drawPixmap(int(cx - 22), int(cy - 52), pm)

        painter.setPen(QColor(PALETTE["text_secondary"]))
        title_font = QFont(self.font())
        title_font.setPointSize(11)
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.drawText(
            QRectF(20, cy + 4, self.width() - 40, 26),
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
            tr("canvas.empty_title", self._lang),
        )

        painter.setPen(QColor(PALETTE["text_muted"]))
        sub_font = QFont(self.font())
        sub_font.setPointSize(9)
        painter.setFont(sub_font)
        painter.drawText(
            QRectF(20, cy + 32, self.width() - 40, 44),
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
            tr("canvas.empty_sub", self._lang),
        )

    def _paint_crop_overlay(self, painter: QPainter, img_rect: QRectF) -> None:
        crop_r = self._crop_to_widget_rect(self._crop, img_rect)

        # Dark translucent mask outside crop box
        outer = QRegion(img_rect.toAlignedRect())
        inner = QRegion(crop_r.toAlignedRect())
        mask_region = outer.subtracted(inner)
        painter.save()
        painter.setClipRegion(mask_region)
        painter.fillRect(img_rect, QColor(0, 0, 0, 160))
        painter.restore()

        # Subtle rule-of-thirds grid inside crop box
        grid_pen = QPen(QColor(255, 255, 255, 48), 1.0, Qt.PenStyle.DashLine)
        painter.setPen(grid_pen)
        for frac in (1.0 / 3.0, 2.0 / 3.0):
            gx = crop_r.left() + crop_r.width() * frac
            gy = crop_r.top() + crop_r.height() * frac
            painter.drawLine(QPointF(gx, crop_r.top()), QPointF(gx, crop_r.bottom()))
            painter.drawLine(QPointF(crop_r.left(), gy), QPointF(crop_r.right(), gy))

        # Crisp highlight border
        border_pen = QPen(QColor(PALETTE["accent"]), 1.8)
        painter.setPen(border_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(crop_r)

        # 8 resize handles
        painter.setPen(QPen(QColor(PALETTE["bg_surface"]), 1.5))
        painter.setBrush(QBrush(QColor(PALETTE["text_primary"])))
        for pt in self._handle_points(crop_r).values():
            painter.drawEllipse(pt, HANDLE_RADIUS - 0.5, HANDLE_RADIUS - 0.5)

        # Crop pixel size indicator badge (clamped cleanly inside img_rect so it never clips)
        src = self._active_source_size()
        if src is not None:
            src_w, src_h = src
            x0, y0, x1, y1 = self._crop.to_pixel_box(src_w, src_h)
            cw, ch = x1 - x0, y1 - y0
            low_res = cw < self._out_target_size[0] * 0.5 or ch < self._out_target_size[1] * 0.5
            label = tr("canvas.badge_crop_small" if low_res else "canvas.badge_crop", self._lang, w=cw, h=ch)
            if low_res:
                bg = QColor(PALETTE["warn_bg"])
                bd = QColor(PALETTE["warn_border"])
                fg = QColor(PALETTE["warn_text"])
            else:
                bg = QColor(PALETTE["accent_subtle_bg"])
                bd = QColor(PALETTE["accent_subtle_border"])
                fg = QColor(PALETTE["text_primary"])
            badge_pos = QPointF(
                max(img_rect.left() + 6, crop_r.left() + 6),
                max(img_rect.top() + 6, crop_r.top() + 6),
            )
            self._last_badge_rect = self._paint_badge(
                painter,
                badge_pos,
                label,
                bg=bg,
                border=bd,
                fg=fg,
                bounds=img_rect,
            )

    def _compute_badge_rect(
        self,
        pos: QPointF,
        text_width: float,
        text_height: float,
        bounds: QRectF | None = None,
    ) -> QRectF:
        tw = text_width + 14.0
        th = text_height + 8.0
        x = pos.x()
        y = pos.y()
        if bounds is not None and not bounds.isEmpty():
            pad = 6.0
            max_x = max(bounds.left() + pad, bounds.right() - tw - pad)
            max_y = max(bounds.top() + pad, bounds.bottom() - th - pad)
            x = max(bounds.left() + pad, min(x, max_x))
            y = max(bounds.top() + pad, min(y, max_y))
        return QRectF(x, y, tw, th)

    def _paint_badge(
        self,
        painter: QPainter,
        pos: QPointF,
        text: str,
        *,
        bg: QColor,
        border: QColor | None = None,
        fg: QColor | None = None,
        bounds: QRectF | None = None,
    ) -> QRectF:
        font = QFont(self.font())
        font.setPointSize(9)
        font.setBold(True)
        painter.setFont(font)
        fm = painter.fontMetrics()
        rect = self._compute_badge_rect(pos, float(fm.horizontalAdvance(text)), float(fm.height()), bounds=bounds)
        radius = float(RADIUS["badge"])
        painter.setPen(QPen(border, 1.0) if border is not None else Qt.PenStyle.NoPen)
        painter.setBrush(QColor(bg.red(), bg.green(), bg.blue(), 228))
        painter.drawRoundedRect(rect, radius, radius)
        painter.setPen(fg if fg is not None else QColor("#FFFFFF"))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
        return rect
