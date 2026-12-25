"""Phase 1 & 2 unit tests for Obsidian Minimal theme, StudioProxyStyle, and UI primitives."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QLabel,
    QListWidget,
    QSlider,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from vcam_desktop.ui.theme import (
    DARK_STYLESHEET,
    PALETTE,
    RADIUS,
    StudioProxyStyle,
    apply_studio_theme,
    apply_windows_dark_titlebar,
)
from vcam_desktop.ui.widgets import (
    CollapsibleSection,
    ElidedLabel,
    InspectorSection,
    LinkMetricsPill,
    SegmentedBar,
    make_divider,
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    apply_studio_theme(app)
    return app


def test_dark_stylesheet_covers_all_required_widgets_and_small_radii() -> None:
    required_selectors = (
        "QMainWindow",
        "QDialog",
        "QMessageBox",
        "QListWidget",
        "QTextEdit",
        "QSlider::groove:horizontal",
        "QCheckBox::indicator:checked",
        "QComboBox::down-arrow",
        "QSpinBox",
        "QScrollBar:vertical",
        "QScrollBar:horizontal",
        "QToolTip",
    )
    for selector in required_selectors:
        assert selector in DARK_STYLESHEET, f"Missing QSS selector: {selector}"

    # Verify spinbox stepper buttons and nested protocol badge boxes are gone
    assert "QSpinBox::up-button" not in DARK_STYLESHEET
    assert "QSpinBox::down-button" not in DARK_STYLESHEET
    assert "QLabel#ProtoBadgeUdp {\n    background: transparent;" in DARK_STYLESHEET

    assert RADIUS["badge"] <= 4
    assert RADIUS["control"] <= 5
    assert RADIUS["container"] <= 6
    assert PALETTE["bg_canvas"] == "#090A0D"


def test_studio_proxy_style_renders_all_controls_without_error(qapp: QApplication) -> None:
    container = QWidget()
    container.setStyle(StudioProxyStyle())
    container.setStyleSheet(DARK_STYLESHEET)
    layout = QVBoxLayout(container)

    cb = QCheckBox("Enable feature")
    cb.setChecked(True)
    combo = QComboBox()
    combo.addItems(["Option A", "Option B"])
    spin = QSpinBox()
    spin.setValue(9000)
    slider = QSlider(Qt.Orientation.Horizontal)
    slider.setRange(0, 100)
    slider.setValue(42)
    lst = QListWidget()
    lst.addItems(["Item 1", "Item 2"])
    lst.setCurrentRow(0)
    txt = QTextEdit("Sample monospace guide text")

    for w in (cb, combo, spin, slider, lst, txt):
        layout.addWidget(w)

    container.resize(360, 420)
    container.show()
    qapp.processEvents()
    pm = container.grab()
    assert not pm.isNull() and pm.width() > 0 and pm.height() > 0
    # Dark titlebar helper must be safe even on offscreen platform
    apply_windows_dark_titlebar(container)
    container.close()


def test_ui_primitives_behavior(qapp: QApplication) -> None:
    # 1. ElidedLabel must keep compact minimumSizeHint even for very long device names
    elided = ElidedLabel("已连接 Very Long Device Name Android Flagship Special Edition 123456")
    assert elided.minimumSizeHint().width() <= 40
    assert elided.toolTip() == elided.text()
    elided.resize(120, 24)
    elided.show()
    qapp.processEvents()
    assert not elided.grab().isNull()
    elided.close()

    # 2. SegmentedBar mutual exclusivity and signals
    seg = SegmentedBar()
    seg.add_segment("out", "输出", icon_name="videocam-outline")
    seg.add_segment("lens", "镜头", icon_name="crop")
    seg.add_segment("adv", "高级", icon_name="tune")
    seen: list[str] = []
    seg.current_changed.connect(seen.append)
    assert seg.count() == 3
    assert seg.current_key() == "out"
    seg.button("lens").click()
    assert seg.current_key() == "lens"
    assert seg.current_index() == 1
    assert seen == ["lens"]
    seg.set_current_key("adv", emit_signal=True)
    assert seg.current_index() == 2
    assert seen == ["lens", "adv"]

    # 3. CollapsibleSection toggles body visibility cleanly
    col = CollapsibleSection("驱动与通道维护", expanded=False)
    col.body_layout.addWidget(QLabel("内容"))
    col.show()
    qapp.processEvents()
    assert not col.is_expanded()
    assert not col._body.isVisible()
    col.toggle()
    qapp.processEvents()
    assert col.is_expanded()
    assert col._body.isVisible()
    col.set_expanded(False)
    assert not col.is_expanded()
    col.close()

    # 4. InspectorSection & hairline dividers
    sec = InspectorSection("虚拟摄像头", icon_name="videocam-outline", top_divider=True)
    sec.body_layout.addWidget(make_divider(vertical=False))
    assert sec.title_label.text() == "虚拟摄像头"

    # 5. LinkMetricsPill state transitions
    pill = LinkMetricsPill()
    pill.set_protocol("udp", connected=True)
    assert pill.proto_badge.objectName() == "ProtoBadgeUdp"
    pill.set_metrics(18, 0.2)
    assert pill.rtt_label.text() == "18ms"
    assert pill.rtt_label.property("level") == "ok"
    assert pill.loss_label.property("level") == "ok"
    pill.set_metrics(160, 6.5)
    assert pill.rtt_label.property("level") == "danger"
    assert pill.loss_label.property("level") == "danger"
    pill.reset()
    assert pill.proto_badge.objectName() == "ProtoBadgeIdle"
    assert pill.rtt_label.text() == "--ms"
    assert pill.loss_label.text() == "--%"


def test_crop_canvas_badge_clamped_and_hud_overlay(qapp: QApplication) -> None:
    import numpy as np

    from vcam_desktop.media.pipeline import CropRect
    from vcam_desktop.ui.crop_canvas import CropCanvas

    canvas = CropCanvas()
    canvas.resize(640, 400)
    canvas.set_output_target_size(1280, 720)
    canvas.set_frame(np.full((720, 1280, 3), 24, dtype=np.uint8), is_source_frame=True)
    # Place tiny crop box in extreme bottom-right corner — badge must stay inside image_rect
    canvas.set_crop_rect(CropRect(0.90, 0.90, 0.10, 0.10), emit_signal=False)
    canvas.set_hud_overlay(True, "已连接 · 60.0 FPS", level="ok")
    canvas.show()
    qapp.processEvents()
    pm = canvas.grab()
    assert not pm.isNull()
    assert not canvas._last_badge_rect.isEmpty()
    assert canvas._last_badge_rect.left() >= canvas._image_rect.left()
    assert canvas._last_badge_rect.right() <= canvas._image_rect.right()
    assert canvas._last_badge_rect.top() >= canvas._image_rect.top()
    assert canvas._last_badge_rect.bottom() <= canvas._image_rect.bottom()
    canvas.set_hud_overlay(False)
    canvas.close()


def test_qr_dialog_copy_feedback(qapp: QApplication) -> None:
    from PySide6.QtGui import QGuiApplication

    from vcam_desktop.net import NetworkInterface
    from vcam_desktop.ui.qr_dialog import QrConnectDialog

    dlg = QrConnectDialog(
        "192.168.50.10",
        9000,
        interfaces=[NetworkInterface("WLAN", "192.168.50.10", False)],
    )
    dlg.show()
    qapp.processEvents()
    dlg._copy_btn.click()
    qapp.processEvents()
    assert QGuiApplication.clipboard().text() == "192.168.50.10:9000"
    assert dlg._copy_btn.text() == "已复制"
    dlg._restore_copy_button()
    assert dlg._copy_btn.text() == "复制地址"
    dlg.close()


def test_i18n_dictionary_completeness_and_zero_emoji() -> None:
    import re

    from vcam_desktop.ui.i18n import STRINGS, tr

    zh_keys = set(STRINGS["zh"].keys())
    en_keys = set(STRINGS["en"].keys())
    assert zh_keys == en_keys, f"i18n key mismatch: zh-en={zh_keys - en_keys}, en-zh={en_keys - zh_keys}"
    emoji_re = re.compile(
        "[\U0001F300-\U0001FAFF\u2600-\u27BF]"
    )
    for lang in ("zh", "en"):
        for k, val in STRINGS[lang].items():
            assert val.strip(), f"Empty i18n value for {lang}.{k}"
            assert not emoji_re.search(val), f"Forbidden emoji/dingbat in {lang}.{k}: {val!r}"
    assert tr("top.start", "zh") == "启动监听"
    assert tr("top.start", "en") == "Start"


def test_obs_plugin_dialog_custom_dir_elevation_detection(qapp: QApplication, monkeypatch, tmp_path) -> None:
    from pathlib import Path

    from vcam_desktop.ui.obs_plugin_dialog import ObsPluginDialog

    protected_root = tmp_path / "protected_obs"
    protected_root.mkdir()
    monkeypatch.setattr(
        "vcam_desktop.ui.obs_plugin_dialog._path_needs_elevation",
        lambda p: "protected_obs" in str(p),
    )
    dlg = ObsPluginDialog()
    cand = dlg._add_custom_obs_dir(Path(protected_root))
    assert cand.needs_elevation is True
    assert "UAC" in dlg._target_preview_lbl.text()
    dlg.close()

