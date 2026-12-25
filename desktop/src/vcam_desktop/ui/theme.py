"""Obsidian Minimal dark studio design system (Windows & macOS 12.7+ compatible).

Design principles:
- Neutral charcoal/obsidian surface ladder (no blue-tinted navy cast)
- Strict small corner radii (4px badges/chips/checks, 5px controls, 6px containers)
- Crisp 1px hairline borders instead of heavy drop shadows
- Restrained single primary accent (#3B82F6) with subtle semantic tones
- Complete QSS coverage (including QListWidget, QTextEdit, QSlider, QCheckBox,
  QSpinBox, QScrollBar, QToolTip, QMessageBox) + generated SVG indicator icons
- Native Windows 10/11 immersive dark title bar via DwmSetWindowAttribute
"""

from __future__ import annotations

import ctypes
from functools import lru_cache
from pathlib import Path
import sys
import tempfile

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QProxyStyle, QStyle, QStyleFactory, QWidget

PALETTE: dict[str, str] = {
    "bg_canvas": "#090A0D",
    "bg_surface": "#111216",
    "bg_elevated": "#17191F",
    "bg_hover": "#20232B",
    "bg_pressed": "#0D0E12",
    "border_subtle": "#22252D",
    "border_control": "#2E323D",
    "border_hover": "#434959",
    "text_primary": "#F1F3F5",
    "text_secondary": "#A1A6B2",
    "text_muted": "#6E7485",
    "text_disabled": "#4B505E",
    "accent": "#3B82F6",
    "accent_hover": "#2563EB",
    "accent_border": "#60A5FA",
    "accent_subtle_bg": "#14223B",
    "accent_subtle_border": "#25457A",
    "accent_subtle_text": "#93C5FD",
    "live_bg": "#0F291E",
    "live_border": "#1B4D38",
    "live_text": "#4ADE80",
    "live_solid": "#18794E",
    "live_solid_hover": "#156843",
    "live_solid_border": "#249A65",
    "warn_bg": "#2A200D",
    "warn_border": "#5C4114",
    "warn_text": "#FBBF24",
    "danger_bg": "#2C1417",
    "danger_border": "#61252B",
    "danger_text": "#F87171",
    "danger_solid": "#B91C1C",
    "danger_solid_hover": "#991B1B",
    "danger_solid_border": "#DC2626",
}

RADIUS: dict[str, int] = {
    "container": 6,
    "control": 5,
    "badge": 4,
    "scrollbar": 3,
}

FONT_SANS = '"Microsoft YaHei UI", "PingFang SC", "Segoe UI", "Helvetica Neue", Arial, sans-serif'
FONT_MONO = '"JetBrains Mono", "Cascadia Mono", "SF Mono", "Menlo", Consolas, monospace'

_INDICATOR_SVGS: dict[str, str] = {
    "check_white.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
        '<path d="M2.2 6.2L4.8 8.8L9.8 3.2" fill="none" stroke="#FFFFFF" '
        'stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>'
        "</svg>"
    ),
    "chevron_down.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
        '<path d="M3 4.5L6 7.5L9 4.5" fill="none" stroke="#A1A6B2" '
        'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>'
        "</svg>"
    ),
    "chevron_down_disabled.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
        '<path d="M3 4.5L6 7.5L9 4.5" fill="none" stroke="#4B505E" '
        'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>'
        "</svg>"
    ),
    "chevron_up.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
        '<path d="M3 7.5L6 4.5L9 7.5" fill="none" stroke="#A1A6B2" '
        'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>'
        "</svg>"
    ),
    "chevron_up_disabled.svg": (
        '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
        '<path d="M3 7.5L6 4.5L9 7.5" fill="none" stroke="#4B505E" '
        'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>'
        "</svg>"
    ),
}


@lru_cache(maxsize=1)
def _ensure_indicator_icon_paths() -> dict[str, str]:
    """Write crisp vector SVG indicators to a user-local temp folder for QSS url()."""
    cache_dir = Path(tempfile.gettempdir()) / "framevcam_obsidian_icons_v1"
    cache_dir.mkdir(parents=True, exist_ok=True)
    paths: dict[str, str] = {}
    for fname, svg_text in _INDICATOR_SVGS.items():
        fpath = cache_dir / fname
        if not fpath.exists() or fpath.read_text(encoding="utf-8") != svg_text:
            fpath.write_text(svg_text, encoding="utf-8")
        paths[fname] = fpath.as_posix()
    return paths


def build_dark_stylesheet() -> str:
    """Build the complete Obsidian Minimal Qt Style Sheet."""
    p = PALETTE
    icons = _ensure_indicator_icon_paths()
    return f"""
/* ==========================================================================
   Obsidian Minimal Dark Studio Theme (4px-6px small radius, 1px hairlines)
   ========================================================================== */

QMainWindow, QDialog, QMessageBox, QInputDialog {{
    background-color: {p['bg_canvas']};
    color: {p['text_primary']};
    font-family: {FONT_SANS};
    font-size: 12.5px;
}}

QWidget {{
    color: {p['text_primary']};
    font-family: {FONT_SANS};
}}

QLabel {{
    color: {p['text_secondary']};
    background: transparent;
}}

QLabel#DialogTitle {{
    color: {p['text_primary']};
    font-size: 14px;
    font-weight: 600;
}}

QLabel#CardTitle, QLabel#SectionTitle {{
    color: {p['text_secondary']};
    font-size: 11.5px;
    font-weight: 600;
    letter-spacing: 0.3px;
}}

QLabel#MutedLabel {{
    color: {p['text_muted']};
    font-size: 11.5px;
}}

QLabel#MonoValue, QLabel#PathPreview {{
    color: {p['accent_subtle_text']};
    font-family: {FONT_MONO};
    font-size: 11.5px;
    font-weight: 600;
}}

QLabel#StatusBadgeOk {{
    color: {p['live_text']};
    font-weight: 600;
    font-size: 12px;
}}

QLabel#StatusBadgeIdle {{
    color: {p['text_muted']};
    font-weight: 500;
    font-size: 12px;
}}

QLabel#StatusBadgeWarn {{
    color: {p['warn_text']};
    font-weight: 600;
    font-size: 12px;
}}

/* ---------------- Structural Surfaces & Dividers ---------------- */

QWidget#TopBar {{
    background-color: {p['bg_surface']};
    border-bottom: 1px solid {p['border_subtle']};
}}

QWidget#CanvasToolbar {{
    background-color: {p['bg_canvas']};
    border-bottom: 1px solid {p['border_subtle']};
}}

QFrame#InspectorContainer {{
    background-color: {p['bg_surface']};
    border-left: 1px solid {p['border_subtle']};
}}

QFrame#InspectorHeader {{
    background-color: {p['bg_surface']};
    border-bottom: 1px solid {p['border_subtle']};
}}

QFrame#Card {{
    background-color: {p['bg_surface']};
    border: 1px solid {p['border_subtle']};
    border-radius: 6px;
}}

QFrame#HLine {{
    background-color: {p['border_subtle']};
    max-height: 1px;
    min-height: 1px;
    border: none;
}}

QFrame#VLine {{
    background-color: {p['border_subtle']};
    max-width: 1px;
    min-width: 1px;
    border: none;
}}

QFrame#QrCard {{
    background-color: #FFFFFF;
    border: 1px solid {p['border_control']};
    border-radius: 6px;
}}

/* ---------------- Segmented Bar & Metrics Pill ---------------- */

QFrame#SegmentedBar {{
    background-color: {p['bg_elevated']};
    border: 1px solid {p['border_subtle']};
    border-radius: 5px;
}}

QPushButton#SegBtn {{
    background-color: transparent;
    color: {p['text_secondary']};
    border: 1px solid transparent;
    border-radius: 4px;
    padding: 4px 10px;
    font-size: 12px;
    font-weight: 500;
    min-height: 20px;
}}

QPushButton#SegBtn:hover:!checked {{
    background-color: {p['bg_hover']};
    color: {p['text_primary']};
}}

QPushButton#SegBtn:checked {{
    background-color: {p['bg_hover']};
    border-color: {p['border_hover']};
    color: {p['text_primary']};
    font-weight: 600;
}}

QFrame#MetricsPill {{
    background-color: {p['bg_elevated']};
    border: 1px solid {p['border_subtle']};
    border-radius: 4px;
}}

QLabel#MetricValue {{
    font-family: {FONT_MONO};
    font-size: 11px;
    font-weight: 600;
    color: {p['text_muted']};
}}

QLabel#MetricValue[level="ok"] {{
    color: {p['live_text']};
}}

QLabel#MetricValue[level="warn"] {{
    color: {p['warn_text']};
}}

QLabel#MetricValue[level="danger"] {{
    color: {p['danger_text']};
}}

QLabel#ProtoBadgeUdp {{
    background-color: {p['live_bg']};
    color: {p['live_text']};
    border: 1px solid {p['live_border']};
    border-radius: 4px;
    padding: 1px 6px;
    font-weight: 700;
    font-family: {FONT_MONO};
    font-size: 10.5px;
}}

QLabel#ProtoBadgeTcp {{
    background-color: {p['accent_subtle_bg']};
    color: {p['accent_subtle_text']};
    border: 1px solid {p['accent_subtle_border']};
    border-radius: 4px;
    padding: 1px 6px;
    font-weight: 700;
    font-family: {FONT_MONO};
    font-size: 10.5px;
}}

QLabel#ProtoBadgeIdle {{
    background-color: {p['bg_hover']};
    color: {p['text_muted']};
    border: 1px solid {p['border_control']};
    border-radius: 4px;
    padding: 1px 6px;
    font-weight: 700;
    font-family: {FONT_MONO};
    font-size: 10.5px;
}}

/* ---------------- Buttons ---------------- */

QPushButton {{
    background-color: {p['bg_elevated']};
    color: {p['text_primary']};
    border: 1px solid {p['border_control']};
    border-radius: 5px;
    padding: 5px 11px;
    font-weight: 500;
    min-height: 20px;
}}

QPushButton:hover {{
    background-color: {p['bg_hover']};
    border-color: {p['border_hover']};
}}

QPushButton:pressed {{
    background-color: {p['bg_pressed']};
}}

QPushButton:disabled {{
    color: {p['text_disabled']};
    background-color: {p['bg_surface']};
    border-color: {p['border_subtle']};
}}

QPushButton:checked {{
    background-color: {p['accent_subtle_bg']};
    border-color: {p['accent']};
    color: {p['text_primary']};
}}

QPushButton#PrimaryBtn {{
    background-color: {p['accent']};
    border: 1px solid {p['accent_border']};
    color: #FFFFFF;
    font-weight: 600;
}}

QPushButton#PrimaryBtn:hover {{
    background-color: {p['accent_hover']};
}}

QPushButton#PrimaryBtn:pressed {{
    background-color: #1D4ED8;
}}

QPushButton#SuccessBtn {{
    background-color: {p['live_solid']};
    border: 1px solid {p['live_solid_border']};
    color: #FFFFFF;
    font-weight: 600;
}}

QPushButton#SuccessBtn:hover {{
    background-color: {p['live_solid_hover']};
}}

QPushButton#DangerBtn {{
    background-color: {p['danger_solid']};
    border: 1px solid {p['danger_solid_border']};
    color: #FFFFFF;
    font-weight: 600;
}}

QPushButton#DangerBtn:hover {{
    background-color: {p['danger_solid_hover']};
}}

QPushButton#GhostBtn {{
    background-color: transparent;
    border: 1px solid transparent;
    color: {p['text_secondary']};
    padding: 4px 8px;
}}

QPushButton#GhostBtn:hover {{
    background-color: {p['bg_hover']};
    border-color: {p['border_subtle']};
    color: {p['text_primary']};
}}

QPushButton#GhostBtn:checked {{
    background-color: {p['accent_subtle_bg']};
    border-color: {p['accent_subtle_border']};
    color: {p['accent_subtle_text']};
}}

QPushButton#IconBtn {{
    background-color: {p['bg_elevated']};
    border: 1px solid {p['border_control']};
    border-radius: 5px;
    padding: 0px;
    min-width: 28px;
    max-width: 28px;
    min-height: 28px;
    max-height: 28px;
}}

QPushButton#IconBtn:hover {{
    background-color: {p['bg_hover']};
    border-color: {p['border_hover']};
}}

QPushButton#ChipBtn {{
    background-color: {p['bg_elevated']};
    color: {p['text_secondary']};
    border: 1px solid {p['border_subtle']};
    border-radius: 4px;
    padding: 3px 8px;
    font-size: 11.5px;
    font-weight: 500;
    min-height: 18px;
}}

QPushButton#ChipBtn:hover {{
    background-color: {p['bg_hover']};
    border-color: {p['border_hover']};
    color: {p['text_primary']};
}}

QPushButton#ChipBtn:checked {{
    background-color: {p['accent_subtle_bg']};
    border-color: {p['accent']};
    color: {p['accent_subtle_text']};
    font-weight: 600;
}}

QPushButton#CollapseHeaderBtn {{
    background-color: transparent;
    border: none;
    border-radius: 4px;
    color: {p['text_secondary']};
    font-size: 11.5px;
    font-weight: 600;
    text-align: left;
    padding: 4px 2px;
    min-height: 20px;
}}

QPushButton#CollapseHeaderBtn:hover {{
    color: {p['text_primary']};
}}

/* ---------------- Inputs, Combos, SpinBoxes ---------------- */

QComboBox, QSpinBox, QLineEdit {{
    background-color: {p['bg_elevated']};
    color: {p['text_primary']};
    border: 1px solid {p['border_control']};
    border-radius: 5px;
    padding: 4px 8px;
    min-height: 20px;
    selection-background-color: {p['accent']};
    selection-color: #FFFFFF;
}}

QComboBox:hover, QSpinBox:hover, QLineEdit:hover {{
    border-color: {p['border_hover']};
}}

QComboBox:focus, QSpinBox:focus, QLineEdit:focus {{
    border-color: {p['accent']};
}}

QComboBox:disabled, QSpinBox:disabled, QLineEdit:disabled {{
    background-color: {p['bg_surface']};
    color: {p['text_disabled']};
    border-color: {p['border_subtle']};
}}

QComboBox {{
    padding-right: 24px;
}}

QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 22px;
    border: none;
    background: transparent;
}}

QComboBox::down-arrow {{
    image: url("{icons['chevron_down.svg']}");
    width: 12px;
    height: 12px;
}}

QComboBox::down-arrow:disabled {{
    image: url("{icons['chevron_down_disabled.svg']}");
}}

QComboBox QAbstractItemView {{
    background-color: {p['bg_surface']};
    color: {p['text_primary']};
    border: 1px solid {p['border_control']};
    border-radius: 6px;
    padding: 3px;
    outline: none;
    selection-background-color: {p['bg_hover']};
    selection-color: {p['text_primary']};
}}

QComboBox QAbstractItemView::item {{
    min-height: 24px;
    padding: 3px 8px;
    border-radius: 4px;
}}

QComboBox QAbstractItemView::item:selected {{
    background-color: {p['bg_hover']};
    color: {p['text_primary']};
}}

QSpinBox {{
    font-family: {FONT_MONO};
    padding-right: 22px;
}}

QSpinBox::up-button, QSpinBox::down-button {{
    subcontrol-origin: border;
    width: 18px;
    background-color: transparent;
    border-left: 1px solid {p['border_subtle']};
}}

QSpinBox::up-button {{
    subcontrol-position: top right;
    border-top-right-radius: 4px;
}}

QSpinBox::down-button {{
    subcontrol-position: bottom right;
    border-bottom-right-radius: 4px;
}}

QSpinBox::up-button:hover, QSpinBox::down-button:hover {{
    background-color: {p['bg_hover']};
}}

QSpinBox::up-arrow {{
    image: url("{icons['chevron_up.svg']}");
    width: 10px;
    height: 10px;
}}

QSpinBox::up-arrow:disabled {{
    image: url("{icons['chevron_up_disabled.svg']}");
}}

QSpinBox::down-arrow {{
    image: url("{icons['chevron_down.svg']}");
    width: 10px;
    height: 10px;
}}

QSpinBox::down-arrow:disabled {{
    image: url("{icons['chevron_down_disabled.svg']}");
}}

/* ---------------- CheckBoxes ---------------- */

QCheckBox {{
    color: {p['text_secondary']};
    spacing: 8px;
    background: transparent;
}}

QCheckBox:hover {{
    color: {p['text_primary']};
}}

QCheckBox:disabled {{
    color: {p['text_disabled']};
}}

QCheckBox::indicator {{
    width: 15px;
    height: 15px;
    border-radius: 4px;
    border: 1px solid {p['border_hover']};
    background-color: {p['bg_elevated']};
}}

QCheckBox::indicator:hover {{
    border-color: {p['accent']};
    background-color: {p['bg_hover']};
}}

QCheckBox::indicator:checked {{
    background-color: {p['accent']};
    border-color: {p['accent']};
    image: url("{icons['check_white.svg']}");
}}

QCheckBox::indicator:disabled {{
    background-color: {p['bg_surface']};
    border-color: {p['border_subtle']};
}}

/* ---------------- Sliders ---------------- */

QSlider::groove:horizontal {{
    height: 4px;
    background-color: {p['border_control']};
    border-radius: 2px;
}}

QSlider::sub-page:horizontal {{
    background-color: {p['accent']};
    border-radius: 2px;
}}

QSlider::sub-page:horizontal:disabled {{
    background-color: {p['border_control']};
}}

QSlider::handle:horizontal {{
    background-color: {p['text_primary']};
    border: 1px solid {p['border_hover']};
    width: 12px;
    height: 12px;
    margin: -5px 0;
    border-radius: 4px;
}}

QSlider::handle:horizontal:hover {{
    background-color: #FFFFFF;
    border-color: {p['accent']};
}}

QSlider::handle:horizontal:disabled {{
    background-color: {p['text_disabled']};
    border-color: {p['border_subtle']};
}}

/* ---------------- Lists, TextEdits & Dialogs ---------------- */

QListWidget, QTextEdit, QPlainTextEdit {{
    background-color: {p['bg_elevated']};
    color: {p['text_primary']};
    border: 1px solid {p['border_control']};
    border-radius: 6px;
    padding: 4px;
    outline: none;
    selection-background-color: {p['accent_subtle_bg']};
    selection-color: {p['text_primary']};
}}

QListWidget::item {{
    padding: 6px 9px;
    border: 1px solid transparent;
    border-radius: 4px;
    color: {p['text_secondary']};
}}

QListWidget::item:hover {{
    background-color: {p['bg_hover']};
    color: {p['text_primary']};
}}

QListWidget::item:selected {{
    background-color: {p['accent_subtle_bg']};
    border: 1px solid {p['accent_subtle_border']};
    color: {p['text_primary']};
}}

QTextEdit, QPlainTextEdit {{
    font-family: {FONT_MONO};
    font-size: 11.5px;
    color: {p['text_secondary']};
    padding: 8px;
}}

/* ---------------- ScrollAreas & ScrollBars ---------------- */

QScrollArea {{
    border: none;
    background: transparent;
}}

QScrollArea > QWidget > QWidget {{
    background: transparent;
}}

QScrollBar:vertical {{
    background: transparent;
    width: 7px;
    margin: 2px 1px 2px 1px;
}}

QScrollBar::handle:vertical {{
    background: {p['border_control']};
    border-radius: 3px;
    min-height: 28px;
}}

QScrollBar::handle:vertical:hover {{
    background: {p['border_hover']};
}}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
    height: 0px;
}}

QScrollBar:horizontal {{
    background: transparent;
    height: 7px;
    margin: 1px 2px 1px 2px;
}}

QScrollBar::handle:horizontal {{
    background: {p['border_control']};
    border-radius: 3px;
    min-width: 28px;
}}

QScrollBar::handle:horizontal:hover {{
    background: {p['border_hover']};
}}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: transparent;
    width: 0px;
}}

/* ---------------- Tabs (Legacy & SideTabs compatibility) ---------------- */

QTabWidget#SideTabs::pane {{
    border: none;
    background: transparent;
    margin-top: 6px;
}}

QTabWidget#SideTabs > QTabBar::tab {{
    background-color: {p['bg_elevated']};
    color: {p['text_secondary']};
    border: 1px solid {p['border_subtle']};
    border-radius: 5px;
    padding: 6px 12px;
    margin-right: 5px;
    font-weight: 600;
    font-size: 12px;
}}

QTabWidget#SideTabs > QTabBar::tab:selected {{
    background-color: {p['bg_hover']};
    border-color: {p['border_hover']};
    color: {p['text_primary']};
}}

QTabWidget#SideTabs > QTabBar::tab:hover:!selected {{
    background-color: {p['bg_hover']};
    color: {p['text_primary']};
}}

/* ---------------- StatusBar, ToolTip & Menus ---------------- */

QStatusBar {{
    background-color: {p['bg_surface']};
    color: {p['text_muted']};
    border-top: 1px solid {p['border_subtle']};
    font-size: 11.5px;
}}

QStatusBar::item {{
    border: none;
}}

QToolTip {{
    background-color: {p['bg_elevated']};
    color: {p['text_primary']};
    border: 1px solid {p['border_control']};
    border-radius: 4px;
    padding: 5px 8px;
    font-size: 11.5px;
}}

QMenu {{
    background-color: {p['bg_surface']};
    color: {p['text_primary']};
    border: 1px solid {p['border_control']};
    border-radius: 6px;
    padding: 4px;
}}

QMenu::item {{
    padding: 5px 14px;
    border-radius: 4px;
}}

QMenu::item:selected {{
    background-color: {p['bg_hover']};
}}
"""


DARK_STYLESHEET = build_dark_stylesheet()


class StudioProxyStyle(QProxyStyle):
    """Cross-platform Fusion proxy style removing noisy dotted focus rects."""

    def __init__(self, base_style: QStyle | str | None = None) -> None:
        if base_style is None:
            base_style = QStyleFactory.create("Fusion")
        super().__init__(base_style)

    def drawPrimitive(self, element, option, painter, widget=None) -> None:
        if element == QStyle.PrimitiveElement.PE_FrameFocusRect:
            return
        super().drawPrimitive(element, option, painter, widget)


def apply_studio_theme(app: QApplication) -> None:
    """Install StudioProxyStyle (Fusion base) and Obsidian Minimal stylesheet on QApplication."""
    app.setStyle(StudioProxyStyle())
    app.setStyleSheet(DARK_STYLESHEET)


def apply_windows_dark_titlebar(window: QWidget) -> bool:
    """Enable native Windows 10/11 immersive dark title bar via DwmSetWindowAttribute.

    Safe no-op on non-Windows platforms or headless/offscreen Qt runs.
    """
    if sys.platform != "win32":
        return False
    try:
        hwnd = int(window.winId())
        if not hwnd:
            return False
        dwmapi = ctypes.windll.dwmapi
        value = ctypes.c_int(1)
        # 20 = Windows 11 & Win10 20H1+, 19 = older Win10 1903/1909 fallback
        for attr in (20, 19):
            res = dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(attr),
                ctypes.byref(value),
                ctypes.sizeof(value),
            )
            if res == 0:
                return True
    except Exception:
        return False
    return False
