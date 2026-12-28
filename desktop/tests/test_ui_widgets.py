"""Offscreen Qt UI tests for MainWindow, CropCanvas, QrConnectDialog, and Material Symbols icons."""

from __future__ import annotations

import os

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, Qt
from PySide6.QtWidgets import QApplication

from vcam_desktop.config import AppConfig
from vcam_desktop.media.pipeline import CropRect
from vcam_desktop.ui.crop_canvas import CropCanvas
from vcam_desktop.ui.icons import load_icon, load_pixmap
from vcam_desktop.ui.main_window import MainWindow
from vcam_desktop.ui.qr_dialog import QrConnectDialog


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_material_symbols_svg_rendering(qapp: QApplication) -> None:
    from vcam_desktop.ui.icons import load_app_icon

    pm = load_pixmap("crop", "#38BDF8", 24)
    assert not pm.isNull()
    assert pm.width() == 48  # 2x HiDPI
    icon = load_icon("qr-code-2", "#FFFFFF", 20)
    assert not icon.isNull()

    app_icon = load_app_icon()
    assert not app_icon.isNull()
    assert not app_icon.pixmap(64, 64).isNull()
    assert not app_icon.pixmap(256, 256).isNull()


def test_crop_canvas_aspect_and_frame_rendering(qapp: QApplication) -> None:
    canvas = CropCanvas()
    canvas.resize(640, 400)
    frame = np.full((540, 960, 3), (30, 60, 90), dtype=np.uint8)
    canvas.set_frame(frame)
    canvas.set_aspect_mode("1:1", adjust_now=True)

    c = canvas.crop_rect
    x0, y0, x1, y1 = c.to_pixel_box(960, 540)
    assert abs((x1 - x0) / (y1 - y0) - 1.0) < 0.03

    canvas.set_crop_rect(CropRect(0.2, 0.2, 0.4, 0.4))
    canvas.center_crop()
    assert abs(canvas.crop_rect.x - 0.3) < 1e-6
    assert abs(canvas.crop_rect.y - 0.3) < 1e-6
    canvas.repaint()


def test_qr_dialog_and_main_window_lifecycle(qapp: QApplication) -> None:
    from vcam_desktop.net import NetworkInterface

    ifaces = [
        NetworkInterface("WLAN", "192.168.1.10", False),
        NetworkInterface("VMnet8", "198.51.100.1", True),
    ]
    dlg = QrConnectDialog("192.168.1.10", 9000, interfaces=ifaces)
    assert dlg.windowTitle() == "扫码连接手机"
    assert dlg.selected_host == "192.168.1.10"
    dlg._nic_combo.setCurrentIndex(1)
    assert dlg.selected_host == "198.51.100.1"
    dlg.close()

    win = MainWindow(config=AppConfig(port=0))
    win.show()
    qapp.processEvents()
    win.close()


def test_match_output_maximizes_full_crop_and_no_shrink_ratchet(qapp: QApplication) -> None:
    canvas = CropCanvas()
    canvas.resize(640, 400)
    canvas.set_output_target_size(1280, 720)
    canvas.set_frame(np.zeros((1080, 1920, 3), dtype=np.uint8))

    # 1. Previously shrunken crop must expand to 100% full frame when selecting match_output
    canvas.set_crop_rect(CropRect(0.25, 0.25, 0.4, 0.4), emit_signal=False)
    canvas.set_aspect_mode("match_output", adjust_now=True)
    assert canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    assert canvas.get_crop_pixel_size() == (1920, 1080)

    # 2. Repeatedly switching aspect ratios must NEVER ratchet-shrink the crop box
    for _ in range(5):
        canvas.set_aspect_mode("9:16", adjust_now=True)
        assert abs(canvas.crop_rect.h - 1.0) < 1e-6
        canvas.set_aspect_mode("1:1", adjust_now=True)
        assert abs(canvas.crop_rect.h - 1.0) < 1e-6
        canvas.set_aspect_mode("16:9", adjust_now=True)
        assert canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
        canvas.set_aspect_mode("match_output", adjust_now=True)
        assert canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)

    # 3. Switching output resolution 1280x720 -> 720x1280 -> 1280x720 in match_output maximizes every time
    canvas.set_output_target_size(720, 1280)
    assert abs(canvas.crop_rect.h - 1.0) < 1e-6
    assert abs((canvas.crop_rect.x + canvas.crop_rect.w * 0.5) - 0.5) < 1e-6
    canvas.set_output_target_size(1280, 720)
    assert canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)

    # 4. Selecting match_output BEFORE any frame arrives must auto-maximize on first real frame
    canvas2 = CropCanvas()
    canvas2.set_crop_rect(CropRect(0.2, 0.2, 0.3, 0.3), emit_signal=False)
    canvas2.set_aspect_mode("match_output", adjust_now=True)
    canvas2.set_output_target_size(720, 1280)
    canvas2.set_frame(np.zeros((1280, 720, 3), dtype=np.uint8), is_source_frame=True)
    assert canvas2.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)

    # 5. Source frame orientation flip (landscape -> portrait) in match_output auto-recalculates full crop
    canvas2.set_frame(np.zeros((720, 1280, 3), dtype=np.uint8), is_source_frame=True)
    assert abs(canvas2.crop_rect.h - 1.0) < 1e-6
    assert canvas2.crop_rect.w < 0.5  # centered 9:16 strip inside 16:9 landscape
    canvas2.set_frame(np.zeros((1280, 720, 3), dtype=np.uint8), is_source_frame=True)
    assert canvas2.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)

    # 6. Output-preview / standby non-source frames and sync_crop_size must NOT clobber hand-drawn crop
    hand_crop = CropRect(0.25, 0.25, 0.5, 0.5)
    canvas2.set_crop_rect(hand_crop, emit_signal=False)
    canvas2.set_frame(np.zeros((720, 1280, 3), dtype=np.uint8), is_source_frame=False)
    assert canvas2.crop_rect == hand_crop

    win = MainWindow(config=AppConfig(port=0, aspect_mode="match_output", out_width=1280, out_height=720))
    win._canvas.set_frame(np.zeros((1080, 1920, 3), dtype=np.uint8), is_source_frame=True)
    win._canvas.set_crop_rect(hand_crop, emit_signal=True)
    win._sync_crop_size_to_output()
    assert (win._cfg.out_width, win._cfg.out_height) == (960, 540)
    assert win._canvas.crop_rect == hand_crop
    # Clicking "跟随输出" chip afterwards restores full 100% selection
    win._aspect_chips["match_output"].click()
    assert win._canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    win.close()


def test_match_input_selects_full_frame_and_locks_source_aspect(qapp: QApplication) -> None:
    canvas = CropCanvas()
    canvas.resize(640, 400)
    # Output is vertical 9:16 while input is horizontal 16:9
    canvas.set_output_target_size(720, 1280)
    canvas.set_frame(np.zeros((1080, 1920, 3), dtype=np.uint8), is_source_frame=True)

    # First switch to match_output -> gets narrow centered vertical crop
    canvas.set_aspect_mode("match_output", adjust_now=True)
    assert canvas.crop_rect.w < 0.5
    assert abs(canvas.crop_rect.h - 1.0) < 1e-6

    # Now switch to match_input -> must immediately select 100% of the 1920x1080 input
    canvas.set_aspect_mode("match_input", adjust_now=True)
    assert canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    assert canvas.get_crop_pixel_size() == (1920, 1080)
    assert abs((canvas._active_aspect_ratio() or 0.0) - (16.0 / 9.0)) < 1e-6

    # Changing output resolutions in match_input must NOT shrink or crop the input selection
    for ow, oh in ((1080, 1080), (640, 480), (720, 1280)):
        canvas.set_output_target_size(ow, oh)
        assert canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)

    # Source orientation flip to portrait 720x1280 keeps 100% full input and updates aspect lock to 9:16
    canvas.set_crop_rect(CropRect(0.1, 0.1, 0.5, 0.5), emit_signal=False)
    canvas.set_frame(np.zeros((1280, 720, 3), dtype=np.uint8), is_source_frame=True)
    assert canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    assert abs((canvas._active_aspect_ratio() or 0.0) - (9.0 / 16.0)) < 1e-6

    # Selecting match_input BEFORE any frame arrives immediately resets to full frame
    canvas2 = CropCanvas()
    canvas2.set_crop_rect(CropRect(0.2, 0.2, 0.3, 0.3), emit_signal=False)
    canvas2.set_aspect_mode("match_input", adjust_now=True)
    assert canvas2.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    canvas2.set_frame(np.zeros((720, 1280, 3), dtype=np.uint8), is_source_frame=True)
    assert canvas2.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)

    # MainWindow chip + combo bidirectional sync AND automatic output resolution sync in match_input
    win = MainWindow(config=AppConfig(port=0, aspect_mode="match_output", out_width=720, out_height=1280))
    win._canvas.set_frame(np.zeros((1080, 1920, 3), dtype=np.uint8), is_source_frame=True)
    win._aspect_chips["match_output"].click()
    assert win._canvas.crop_rect.w < 0.5
    assert (win._cfg.out_width, win._cfg.out_height) == (720, 1280)

    # Clicking "跟随输入" selects 100% full input AND automatically syncs output resolution to 1920x1080
    win._aspect_chips["match_input"].click()
    assert win._cfg.aspect_mode == "match_input"
    assert win._canvas._aspect_mode == "match_input"
    assert win._aspect_chips["match_input"].isChecked()
    assert not win._aspect_chips["match_output"].isChecked()
    assert win._canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    assert (win._cfg.out_width, win._cfg.out_height) == (1920, 1080)
    assert (win._transform.out_width, win._transform.out_height) == (1920, 1080)

    # Incoming phone frame rotating 90 deg (1920x1080 + stream_rot=90 -> 1080x1920) auto-updates output to 1080x1920
    win._frame_buf.put(np.zeros((1080, 1920, 3), dtype=np.uint8), stream_rotation=90)
    win._on_ui_tick()
    assert (win._cfg.out_width, win._cfg.out_height) == (1080, 1920)
    assert win._canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    win.close()


def test_match_input_syncs_output_fps_from_hello_and_status(qapp: QApplication) -> None:
    from vcam_desktop.protocol import HelloMessage, StatusMessage

    win = MainWindow(
        config=AppConfig(port=0, aspect_mode="match_output", out_width=720, out_height=1280, out_fps=30)
    )
    win._canvas.set_frame(np.zeros((1080, 1920, 3), dtype=np.uint8), is_source_frame=True)

    # In match_output mode, incoming HELLO @ 120fps must NOT overwrite user's output resolution or FPS
    win._on_hello(HelloMessage(device="Android Phone", width=1920, height=1080, fps=120, bitrate_kbps=20000))
    assert (win._cfg.out_width, win._cfg.out_height, win._cfg.out_fps) == (720, 1280, 30)

    # Switching to match_input immediately syncs crop=full, resolution=1920x1080, and output FPS=120
    win._aspect_chips["match_input"].click()
    assert win._canvas.crop_rect == CropRect(0.0, 0.0, 1.0, 1.0)
    assert (win._cfg.out_width, win._cfg.out_height) == (1920, 1080)
    assert win._cfg.out_fps == 120
    assert win._fps_combo.currentData() == 120

    # Phone switches FPS to 240 then 60 via STATUS -> Desktop output FPS follows automatically
    win._on_status(StatusMessage(fps=239.5, target_fps=240, width=1280, height=720, bitrate_kbps=20000))
    assert win._cfg.out_fps == 240
    assert win._fps_combo.currentData() == 240

    win._on_status(StatusMessage(fps=60.0, target_fps=60, width=1920, height=1080, bitrate_kbps=16000))
    assert win._cfg.out_fps == 60
    assert win._fps_combo.currentData() == 60

    # Switching back to match_output stops phone FPS from overwriting Desktop output FPS
    win._aspect_chips["match_output"].click()
    win._on_status(StatusMessage(fps=24.0, target_fps=24, width=1920, height=1080, bitrate_kbps=6000))
    assert win._cfg.out_fps == 60
    assert win._fps_combo.currentData() == 60
    win.close()


def test_no_widget_crush_across_states_and_compact_window(qapp: QApplication) -> None:
    """Verify QScrollArea + ElidedLabel eliminate widget crush even when expanded or resized to 1024x660."""
    from PySide6.QtWidgets import QComboBox, QPushButton, QSpinBox

    from vcam_desktop.protocol import CodecCapabilityInfo, DeviceCapabilities, HelloMessage

    win = MainWindow(config=AppConfig(port=0))
    win.show()
    qapp.processEvents()

    # Expand custom res, driver maintenance collapsible, UAC button, and long device name
    win._custom_res_row_widget.setVisible(True)
    if win._output_panel.driver_section is not None:
        win._output_panel.driver_section.set_expanded(True)
    if win._vcam_mf_uac_btn is not None:
        win._vcam_mf_uac_btn.setVisible(True)
    win._on_client_connected("192.168.1.99:55555")
    win._on_hello(
        HelloMessage(
            device="Android Flagship Phone Special Edition Long Name",
            width=1920,
            height=1080,
            fps=60,
            bitrate_kbps=16000,
            capabilities=DeviceCapabilities(
                resolutions=[(3840, 2160), (1920, 1080), (1280, 720)],
                fps=[30, 60, 120],
                bitrates_kbps=[4000, 8000, 16000],
                zoom_min=0.6,
                zoom_max=10.0,
                zoom_presets=[0.6, 1.0, 2.0, 3.2, 5.0],
                has_flash=True,
                codecs=[CodecCapabilityInfo("h264", True), CodecCapabilityInfo("hevc", True)],
            ),
        )
    )

    # Window must smoothly resize down to 1024x660 without refusing or overflowing
    win.resize(1024, 660)
    qapp.processEvents()
    assert win.width() <= 1040
    assert win.height() <= 680

    # Check all 3 tabs: zero visible buttons/combos/spinboxes crushed below 24px height
    for tab_idx in range(win._side_tabs.count()):
        win._side_tabs.setCurrentIndex(tab_idx)
        qapp.processEvents()
        panel = win._side_tabs.widget(tab_idx)
        assert panel is not None
        for cls in (QPushButton, QComboBox, QSpinBox):
            for ctrl in panel.findChildren(cls):
                if ctrl.isVisible() and ctrl.objectName() != "CollapseHeaderBtn":
                    assert ctrl.height() >= 24, (
                        f"Crushed control in tab {tab_idx}: {cls.__name__} "
                        f"({ctrl.objectName()!r}) height={ctrl.height()}"
                    )
    win.close()


def test_theater_mode_toggles_inspector_and_canvas_hud(qapp: QApplication) -> None:
    win = MainWindow(config=AppConfig(port=0))
    win.resize(1240, 760)
    win.show()
    qapp.processEvents()

    normal_canvas_w = win._canvas.width()
    assert win._side_tabs.isVisible()
    assert not win._canvas._hud_visible

    win.toggle_theater_mode(True)
    qapp.processEvents()
    assert not win._side_tabs.isVisible()
    assert win._theater_btn.isChecked()
    assert win._canvas._hud_visible
    assert win._canvas.width() > normal_canvas_w + 200

    win.toggle_theater_mode(False)
    qapp.processEvents()
    assert win._side_tabs.isVisible()
    assert not win._theater_btn.isChecked()
    assert not win._canvas._hud_visible
    win.close()


def test_ui_bugfix_regressions(qapp: QApplication) -> None:
    """Regression suite covering Bugs #1-#6 fixed during Phase 3."""
    from vcam_desktop.protocol import CodecCapabilityInfo, DeviceCapabilities, HelloMessage

    # Bug #1: Saved non-zero rotation_deg must be reflected in _rotate_btn label on startup
    win = MainWindow(config=AppConfig(port=0, rotation_deg=90))
    assert "90" in win._rotate_btn.text() and "·" in win._rotate_btn.text()

    # Bug #2: _on_hello must keep _format_decoder_backend_text() format (no flicker/mismatch)
    win._on_client_connected("127.0.0.1:40000")
    win._on_hello(
        HelloMessage(
            device="Pixel 9 Pro",
            width=1920,
            height=1080,
            fps=60,
            bitrate_kbps=12000,
            codec="h264",
            capabilities=DeviceCapabilities(
                resolutions=[(1920, 1080), (1280, 720)],
                fps=[30, 60],
                bitrates_kbps=[6000, 12000],
                zoom_min=0.5,
                zoom_max=5.0,
                zoom_presets=[0.5, 1.0, 2.0, 5.0],
                has_flash=True,
                codecs=[CodecCapabilityInfo("h264", True), CodecCapabilityInfo("hevc", True)],
            ),
        )
    )
    assert win._decoder_backend_lbl.text() == win._format_decoder_backend_text()
    assert "1920x1080" in win._status_right.text()

    # Bug #4: Zoom preset buttons use ChipBtn (no 26px fixedHeight clipping)
    assert len(win._zoom_preset_buttons) == 4
    for zbtn in win._zoom_preset_buttons:
        assert zbtn.objectName() == "ChipBtn"

    # Bug #3: OBS HTTP stream and SHM direct status must compose independently
    win._obs_shm_running = True
    win._refresh_obs_status_text()
    assert "共享内存" in win._obs_status_lbl.text()
    win._obs_server.start(port=0)
    try:
        win._refresh_obs_status_text()
        assert "后台拉流" in win._obs_status_lbl.text()
        assert "共享内存" in win._obs_status_lbl.text()
        # Stopping HTTP stream must NOT wipe SHM direct status
        win._obs_server.stop()
        win._refresh_obs_status_text()
        assert "共享内存" in win._obs_status_lbl.text()
        assert "未开启" not in win._obs_status_lbl.text()
    finally:
        win._obs_server.stop()
        win._obs_shm_running = False

    # Bug #5: Changing ports/backend without starting updates self._cfg immediately
    win._port_spin.setValue(9123)
    win._obs_port_spin.setValue(19234)
    assert win._cfg.port == 9123
    assert win._cfg.obs_stream_port == 19234

    # Bug #6: Disconnect clears stale remote device combos & zoom presets
    win._on_client_disconnected("127.0.0.1:40000")
    assert win._remote_res_combo.count() == 0
    assert win._remote_fps_combo.count() == 0
    assert win._remote_br_combo.count() == 0
    assert len(win._zoom_preset_buttons) == 0
    win.close()


def test_zero_text_truncation_zh_and_en(qapp: QApplication) -> None:
    """Enforce zero button/spinbox clipping across zh & en at both 1240x760 and 1024x660."""
    from PySide6.QtGui import QFontDatabase
    from PySide6.QtWidgets import QAbstractSpinBox, QPushButton, QSpinBox

    from vcam_desktop.protocol import CodecCapabilityInfo, DeviceCapabilities, HelloMessage
    from vcam_desktop.ui.obs_plugin_dialog import ObsPluginDialog
    from vcam_desktop.ui.theme import apply_studio_theme

    # Qt's Windows/CI offscreen QPA starts with an empty font database and falls back to
    # a 12px-per-glyph fixed bitmap font. Load real system UI fonts when available so
    # width assertions reflect true rendered metrics.
    if not QFontDatabase.families():
        for font_path in (
            "C:/Windows/Fonts/msyh.ttc",
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/consola.ttf",
            "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ):
            if os.path.exists(font_path):
                QFontDatabase.addApplicationFont(font_path)
    apply_studio_theme(qapp)
    has_real_fonts = bool(QFontDatabase.families())

    for lang in ("zh", "en"):
        win = MainWindow(config=AppConfig(port=0, language=lang))
        win.show()
        win._custom_res_row_widget.setVisible(True)
        if win._output_panel.driver_section is not None:
            win._output_panel.driver_section.set_expanded(True)
        win._on_client_connected("192.168.1.42:54321")
        win._on_hello(
            HelloMessage(
                device="Android Flagship Phone",
                width=1920,
                height=1080,
                fps=60,
                bitrate_kbps=16000,
                active_transport="udp",
                capabilities=DeviceCapabilities(
                    resolutions=[(3840, 2160), (1920, 1080), (1280, 720)],
                    fps=[30, 60, 120],
                    bitrates_kbps=[6000, 16000],
                    zoom_min=0.6,
                    zoom_max=10.0,
                    zoom_presets=[0.6, 1.0, 2.0, 3.2, 5.0],
                    has_flash=True,
                    codecs=[CodecCapabilityInfo("h264", True), CodecCapabilityInfo("hevc", True)],
                ),
            )
        )
        win._update_link_metrics_ui(14, 0.2)

        # Every QSpinBox must hide up/down stepper arrows
        for spin in win.findChildren(QSpinBox):
            assert spin.buttonSymbols() == QAbstractSpinBox.ButtonSymbols.NoButtons

        for w_px, h_px in ((1240, 760), (1024, 660)):
            eff_w = w_px if has_real_fonts else max(w_px, win.minimumSizeHint().width())
            win.resize(eff_w, h_px)
            for tab_idx in range(win._side_tabs.count()):
                win._side_tabs.setCurrentIndex(tab_idx)
                qapp.processEvents()
                # Check device name fits fully at 1240x760 without premature elision
                if w_px == 1240:
                    assert win._conn_badge.width() >= win._conn_badge.sizeHint().width() - 2
                # Check protocol label inside MetricsPill never clips
                assert win._proto_badge.width() >= win._proto_badge.sizeHint().width()
                # Enforce uniform control height parity across toolbar & inspector rows
                if has_real_fonts and tab_idx == 0:
                    tb = win._canvas_toolbar
                    canvas_row_heights = [
                        tb.mode_bar.height(),
                        tb.aspect_chips["match_input"].height(),
                        tb.sync_crop_res_btn.height(),
                        win._side_tabs.seg_bar.height(),
                    ]
                    assert max(canvas_row_heights) - min(canvas_row_heights) <= 2, (
                        f"CANVAS_HEIGHT_MISMATCH lang={lang} heights={canvas_row_heights}"
                    )
                    top_row_heights = [
                        win._top_bar.ip_combo.height(),
                        win._top_bar.port_spin.height(),
                        win._top_bar.metrics_pill.height(),
                        win._top_bar.lang_btn.height(),
                        win._top_bar.server_btn.height(),
                    ]
                    assert max(top_row_heights) - min(top_row_heights) <= 2, (
                        f"TOPBAR_HEIGHT_MISMATCH lang={lang} heights={top_row_heights}"
                    )
                    assert abs(win._output_panel.obs_mode_combo.height() - win._output_panel.obs_port_spin.height()) <= 2
                for btn in win.findChildren(QPushButton):
                    if not btn.isVisible() or btn.objectName() in ("IconBtn", "CollapseHeaderBtn"):
                        continue
                    sh = btn.sizeHint()
                    assert btn.width() + 2 >= sh.width(), (
                        f"W_CLIP lang={lang} {eff_w}x{h_px} tab={tab_idx} "
                        f"btn={btn.text()!r} actual={btn.width()} hint={sh.width()}"
                    )
                    assert btn.height() + 1 >= sh.height(), (
                        f"H_CLIP lang={lang} {eff_w}x{h_px} tab={tab_idx} "
                        f"btn={btn.text()!r} actual={btn.height()} hint={sh.height()}"
                    )
                for spin in win.findChildren(QSpinBox):
                    if spin.isVisible():
                        need_w = spin.fontMetrics().horizontalAdvance(str(spin.maximum())) + 16
                        assert spin.width() >= need_w, (
                            f"SPIN_CLIP lang={lang} {eff_w}x{h_px} val={spin.value()} "
                            f"actual={spin.width()} need={need_w}"
                        )

        # Check bilingual dialogs construct cleanly
        qr = QrConnectDialog("192.168.1.100", 9000, parent=win, lang=lang)
        obs = ObsPluginDialog(parent=win, lang=lang)
        qr.close()
        obs.close()
        win.close()


def test_live_language_switch_preserves_state(qapp: QApplication) -> None:
    """Clicking top-bar language toggle switches zh <-> en live without losing selections."""
    win = MainWindow(config=AppConfig(port=0, language="zh", out_fps=60, fit_mode="stretch", decoder_engine="rust_sw"))
    win.show()
    qapp.processEvents()

    assert win._lang == "zh"
    assert win._server_btn.text() == "启动监听"
    assert win._edit_mode_btn.text() == "裁剪"
    assert win._lang_btn.text() == "EN"

    # Toggle to English
    win._lang_btn.click()
    qapp.processEvents()
    assert win._lang == "en"
    assert win._cfg.language == "en"
    assert win._server_btn.text() == "Start"
    assert win._edit_mode_btn.text() == "Crop"
    assert win._out_mode_btn.text() == "Preview"
    assert win._lang_btn.text() == "中"
    assert win._fps_combo.currentData() == 60
    assert win._fit_combo.currentData() == "stretch"
    assert win._engine_combo.currentData() == "rust_sw"
    assert "Rust" in win._decoder_backend_lbl.text()

    # Toggle back to Chinese
    win._lang_btn.click()
    qapp.processEvents()
    assert win._lang == "zh"
    assert win._server_btn.text() == "启动监听"
    assert win._edit_mode_btn.text() == "裁剪"
    assert win._fps_combo.currentData() == 60
    assert win._fit_combo.currentData() == "stretch"
    assert win._engine_combo.currentData() == "rust_sw"
    win.close()


def test_qr_dialog_independent_nonmodal_window_for_linux_dragging(qapp: QApplication) -> None:
    """QR dialog must be an independent non-modal top-level Window so Linux GNOME/Mutter never locks it to MainWindow."""
    from vcam_desktop.net import NetworkInterface

    win = MainWindow(config=AppConfig(port=0))
    win.show()
    qapp.processEvents()
    win_start_pos = win.pos()

    ifaces = [
        NetworkInterface("wlp3s0", "192.168.1.100", False),
        NetworkInterface("lo", "127.0.0.1", False),
    ]
    dlg = QrConnectDialog("192.168.1.100", 9000, parent=win, interfaces=ifaces, lang="zh")
    try:
        # Critical Linux invariants: no Qt parent (prevents WM_TRANSIENT_FOR / xdg_toplevel.set_parent),
        # non-modal (prevents GNOME Mutter attach-modal-dialogs sheet fusion), and standard draggable Window flags.
        assert dlg.parent() is None
        assert not dlg.isModal()
        assert dlg.windowModality() == Qt.WindowModality.NonModal
        flags = dlg.windowFlags()
        assert bool(flags & Qt.WindowType.Window)
        assert bool(flags & Qt.WindowType.WindowTitleHint)
        assert bool(flags & Qt.WindowType.WindowCloseButtonHint)
        assert bool(dlg.styleSheet().strip())

        dlg.show()
        qapp.processEvents()
        orig_dlg_pos = dlg.pos()
        target_x, target_y = orig_dlg_pos.x() + 140, orig_dlg_pos.y() + 90
        dlg.move(target_x, target_y)
        qapp.processEvents()

        assert dlg.pos().x() == target_x and dlg.pos().y() == target_y
        assert win.pos() == win_start_pos
    finally:
        dlg.close()
        win.close()
        qapp.processEvents()


def test_qr_dialog_singleton_reuse_and_auto_close_on_hello_connect(qapp: QApplication) -> None:
    """QR dialog reuses a single non-modal instance, syncs language, ignores raw TCP probes, auto-closes on HELLO, and closes with MainWindow."""
    import socket
    import time

    from vcam_desktop.protocol import HelloMessage, MsgType, pack_frame

    # Pick a guaranteed-free port >= 1024 so QSpinBox clamping (min=1024) never collides
    # with another local service holding port 1024 and triggers a blocking QMessageBox.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
        probe_sock.bind(("127.0.0.1", 0))
        free_port = int(probe_sock.getsockname()[1])

    win = MainWindow(config=AppConfig(port=free_port, language="zh"))
    win.show()
    qapp.processEvents()
    try:
        # 1. Open QR dialog non-blockingly and verify singleton reuse on second click
        win._open_qr_dialog()
        qapp.processEvents()
        first_dlg = win._qr_dialog
        assert first_dlg is not None
        assert first_dlg.isVisible()
        assert not first_dlg.isModal()
        assert first_dlg.parent() is None

        win._open_qr_dialog()
        qapp.processEvents()
        assert win._qr_dialog is first_dlg

        # 2. Live language switch updates the open QR window in place
        win.set_language("en")
        qapp.processEvents()
        assert first_dlg.windowTitle() == "Scan QR to Connect"
        win.set_language("zh")
        qapp.processEvents()
        assert first_dlg.windowTitle() == "扫码连接手机"

        # 3. Raw TCP accept without HELLO handshake must NOT dismiss the QR dialog
        win._on_client_connected("192.168.1.99:54321")
        qapp.processEvents()
        assert win._qr_dialog is first_dlg
        assert first_dlg.isVisible()

        # 4. Real loopback TLS 1.3 mTLS + QR token handshake triggers sig_hello -> _on_hello and auto-closes QR dialog
        assert win._server.is_running and win._server.bound_port > 0
        cli = socket.create_connection(("127.0.0.1", win._server.bound_port), timeout=2.0)
        chan = None
        try:
            hello = HelloMessage(
                device="ScanPhone",
                width=1280,
                height=720,
                fps=30,
                bitrate_kbps=6000,
                rotation=0,
            )
            if win._security is not None:
                import json as _json
                from vcam_desktop.net import drive_client_tls_handshake, generate_ephemeral_client_identity
                from vcam_desktop.protocol import FrameParser

                st = win._security.pairing_code_status()
                qr_tok = str(st.get("qr_token", ""))
                assert qr_tok
                ident = generate_ephemeral_client_identity("ScanPhone")
                chan = drive_client_tls_handshake(
                    cli,
                    ident[0],
                    ident[1],
                    expected_server_fingerprint=win._security.server_short_fingerprint,
                )
                chan.sendall(
                    pack_frame(
                        MsgType.AUTH_HELLO,
                        _json.dumps(
                            {"mode": "qr", "device": "ScanPhone", "hw_aes": True, "qr_token": qr_tok}
                        ).encode("utf-8"),
                    )
                )
                # Read AUTH_RESULT(ok) then send HELLO
                auth_parser = FrameParser()
                auth_ok = False
                end_a = time.monotonic() + 3.0
                while time.monotonic() < end_a and not auth_ok:
                    chan.settimeout(0.3)
                    chunk = chan.recv(4096)
                    for p in auth_parser.feed(chunk):
                        if p.msg_type == MsgType.AUTH_RESULT and _json.loads(p.payload.decode("utf-8")).get("status") == "ok":
                            auth_ok = True
                assert auth_ok
                chan.sendall(pack_frame(MsgType.HELLO, hello.to_bytes()))
            else:
                cli.sendall(pack_frame(MsgType.HELLO, hello.to_bytes()))

            deadline = time.monotonic() + 3.0
            while win._qr_dialog is not None and time.monotonic() < deadline:
                qapp.processEvents()
                time.sleep(0.01)
            assert win._qr_dialog is None, "QR dialog did not auto-close after HELLO handshake"
            assert win._connected_device == "ScanPhone"
            # Clean up test trusted device so developer's local identity DB stays clean
            if win._security is not None:
                win._security.revoke_client(ident[4])
        finally:
            if chan is not None:
                chan.close()
            else:
                cli.close()
            qapp.processEvents()

        # 5. Re-opening QR dialog works cleanly, and closing MainWindow cascades close & deletion to the QR window
        win._open_qr_dialog()
        qapp.processEvents()
        second_dlg = win._qr_dialog
        assert second_dlg is not None
        assert second_dlg is not first_dlg
        assert second_dlg.isVisible()
        second_destroyed = [False]
        second_dlg.destroyed.connect(lambda: second_destroyed.__setitem__(0, True))

        win.close()
        qapp.processEvents()
        assert win._qr_dialog is None
        try:
            assert not second_dlg.isVisible()
        except RuntimeError:
            # C++ QrConnectDialog was already destroyed by deleteLater() -> zero orphan window / zero leak
            assert second_destroyed[0] is True
    finally:
        win.close()
        qapp.processEvents()

