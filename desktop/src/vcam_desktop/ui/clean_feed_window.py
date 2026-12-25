"""Opt-in pure-video Clean Feed output window for zero-reencode OBS Window Capture."""

from __future__ import annotations

import numpy as np
from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QCloseEvent, QColor, QImage, QMouseEvent, QPainter
from PySide6.QtWidgets import QWidget

from vcam_desktop.ui.i18n import normalize_lang, tr
from vcam_desktop.ui.icons import load_icon
from vcam_desktop.ui.theme import PALETTE, apply_windows_dark_titlebar


class CleanFeedWindow(QWidget):
    """Pure cropped output window (zero UI overlays/chrome) for OBS Window Capture.

    Always opt-in (never auto-opened). Double-click toggles frameless borderless mode.
    """

    window_closed = Signal()

    def __init__(self, width: int = 1280, height: int = 720, parent=None, lang: str = "zh") -> None:
        super().__init__(parent)
        self._lang = normalize_lang(lang)
        self.setWindowTitle(tr("clean_feed.window_title", self._lang))
        self.setWindowIcon(load_icon("videocam-outline", PALETTE["accent"], 24))
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setMinimumSize(320, 180)
        self.resize(max(320, min(1280, width)), max(180, min(720, height)))
        apply_windows_dark_titlebar(self)

        self._frame_rgb: np.ndarray | None = None
        self._qimage: QImage | None = None
        self._frameless = False

    def set_frame(self, frame_rgb: np.ndarray | None) -> None:
        if frame_rgb is None:
            self._frame_rgb = None
            self._qimage = None
            self.update()
            return
        if not frame_rgb.flags["C_CONTIGUOUS"]:
            frame_rgb = np.ascontiguousarray(frame_rgb)
        self._frame_rgb = frame_rgb
        h, w, _ = frame_rgb.shape
        self._qimage = QImage(frame_rgb.data, w, h, w * 3, QImage.Format.Format_RGB888)
        self.update()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._frameless = not self._frameless
            was_vis = self.isVisible()
            self.setWindowFlag(Qt.WindowType.FramelessWindowHint, self._frameless)
            if was_vis:
                self.show()
            event.accept()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(PALETTE["bg_canvas"]))
        if self._qimage is not None and not self._qimage.isNull():
            iw = float(self._qimage.width())
            ih = float(self._qimage.height())
            scale = min(self.width() / max(1.0, iw), self.height() / max(1.0, ih))
            dw = iw * scale
            dh = ih * scale
            target = QRectF((self.width() - dw) * 0.5, (self.height() - dh) * 0.5, dw, dh)
            painter.drawImage(target, self._qimage)
        painter.end()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.window_closed.emit()
        super().closeEvent(event)
