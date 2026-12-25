"""Inspector Tab 2: Local Framing Adjustments and Remote Phone Lens Controls."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from vcam_desktop.ui.i18n import tr
from vcam_desktop.ui.icons import icon_size, load_icon
from vcam_desktop.ui.theme import PALETTE
from vcam_desktop.ui.widgets import InspectorSection


class LensPanel(QWidget):
    """Frameless inspector tab combining local framing tools with remote Android lens controls."""

    def __init__(self, *, zoom_slider_max: int = 1000, lang: str = "zh", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # -------------------------------------------------------------- Section 1: Local Framing
        self.crop_sec = InspectorSection("", icon_name="crop", top_divider=False, parent=self)
        cv = self.crop_sec.body_layout

        fit_row = QHBoxLayout()
        fit_row.setSpacing(8)
        self._fit_lbl = QLabel(self.crop_sec)
        fit_row.addWidget(self._fit_lbl)
        self.fit_combo = QComboBox(self.crop_sec)
        self.fit_combo.addItem("", "letterbox")
        self.fit_combo.addItem("", "stretch")
        fit_row.addWidget(self.fit_combo, 1)
        cv.addLayout(fit_row)

        act_row1 = QHBoxLayout()
        act_row1.setSpacing(6)
        self.reset_crop_btn = QPushButton(self.crop_sec)
        self.reset_crop_btn.setIcon(load_icon("restart-alt", PALETTE["text_secondary"], 15))
        self.reset_crop_btn.setIconSize(icon_size(15))

        self.center_crop_btn = QPushButton(self.crop_sec)
        self.center_crop_btn.setIcon(load_icon("center-focus-strong-outline", PALETTE["text_secondary"], 15))
        self.center_crop_btn.setIconSize(icon_size(15))

        act_row1.addWidget(self.reset_crop_btn, 1)
        act_row1.addWidget(self.center_crop_btn, 1)
        cv.addLayout(act_row1)

        act_row2 = QHBoxLayout()
        act_row2.setSpacing(6)
        self.rotate_btn = QPushButton(self.crop_sec)
        self.rotate_btn.setIcon(load_icon("rotate-right", PALETTE["text_secondary"], 15))
        self.rotate_btn.setIconSize(icon_size(15))

        self.mirror_btn = QPushButton(self.crop_sec)
        self.mirror_btn.setCheckable(True)
        self.mirror_btn.setIcon(load_icon("flip", PALETTE["text_secondary"], 15))
        self.mirror_btn.setIconSize(icon_size(15))

        act_row2.addWidget(self.rotate_btn, 1)
        act_row2.addWidget(self.mirror_btn, 1)
        cv.addLayout(act_row2)

        root.addWidget(self.crop_sec)

        # -------------------------------------------------------------- Section 2: Remote Phone Lens
        self.rem_sec = InspectorSection("", icon_name="cameraswitch-outline", top_divider=True, parent=self)
        rv = self.rem_sec.body_layout

        r1 = QHBoxLayout()
        r1.setSpacing(8)
        self._res_lbl = QLabel(self.rem_sec)
        r1.addWidget(self._res_lbl)
        self.remote_res_combo = QComboBox(self.rem_sec)
        self.remote_res_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.remote_res_combo.setMinimumContentsLength(10)
        r1.addWidget(self.remote_res_combo, 1)
        rv.addLayout(r1)

        r2 = QHBoxLayout()
        r2.setSpacing(6)
        self._fps_lbl = QLabel(self.rem_sec)
        r2.addWidget(self._fps_lbl)
        self.remote_fps_combo = QComboBox(self.rem_sec)
        r2.addWidget(self.remote_fps_combo, 1)

        self._br_lbl = QLabel(self.rem_sec)
        r2.addWidget(self._br_lbl)
        self.remote_br_combo = QComboBox(self.rem_sec)
        r2.addWidget(self.remote_br_combo, 1)
        rv.addLayout(r2)

        r3 = QHBoxLayout()
        r3.setSpacing(6)
        self.remote_rot_mode_btn = QPushButton(self.rem_sec)
        self.remote_rot_mode_btn.setCheckable(True)
        self.remote_rot_mode_btn.setChecked(True)
        self.remote_rot_mode_btn.setIcon(load_icon("screen-rotation", PALETTE["text_primary"], 15))
        self.remote_rot_mode_btn.setIconSize(icon_size(15))

        self.remote_rot_step_btn = QPushButton(self.rem_sec)
        self.remote_rot_step_btn.setIcon(load_icon("rotate-right", PALETTE["text_secondary"], 15))
        self.remote_rot_step_btn.setIconSize(icon_size(15))

        r3.addWidget(self.remote_rot_mode_btn, 1)
        r3.addWidget(self.remote_rot_step_btn)
        rv.addLayout(r3)

        # Continuous logarithmic zoom slider + quick presets
        z_hdr = QHBoxLayout()
        self._zoom_lbl = QLabel(self.rem_sec)
        z_hdr.addWidget(self._zoom_lbl)
        z_hdr.addStretch(1)
        self.remote_zoom_lbl = QLabel("1.0x", self.rem_sec)
        self.remote_zoom_lbl.setObjectName("MonoValue")
        z_hdr.addWidget(self.remote_zoom_lbl)
        rv.addLayout(z_hdr)

        self.remote_zoom_slider = QSlider(Qt.Orientation.Horizontal, self.rem_sec)
        self.remote_zoom_slider.setRange(0, zoom_slider_max)
        self.remote_zoom_slider.setValue(0)
        rv.addWidget(self.remote_zoom_slider)

        self.zoom_preset_row = QHBoxLayout()
        self.zoom_preset_row.setSpacing(5)
        self.zoom_preset_buttons: list[QPushButton] = []
        rv.addLayout(self.zoom_preset_row)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.switch_cam_btn = QPushButton(self.rem_sec)
        self.switch_cam_btn.setIcon(load_icon("cameraswitch-outline", PALETTE["text_secondary"], 15))
        self.switch_cam_btn.setIconSize(icon_size(15))

        self.torch_btn = QPushButton(self.rem_sec)
        self.torch_btn.setCheckable(True)
        self.torch_btn.setIcon(load_icon("flash-off", PALETTE["text_secondary"], 15))
        self.torch_btn.setIconSize(icon_size(15))

        self.keyframe_btn = QPushButton(self.rem_sec)
        self.keyframe_btn.setIcon(load_icon("refresh", PALETTE["text_secondary"], 15))
        self.keyframe_btn.setIconSize(icon_size(15))

        row.addWidget(self.switch_cam_btn, 1)
        row.addWidget(self.torch_btn, 1)
        row.addWidget(self.keyframe_btn, 1)
        rv.addLayout(row)

        self.reacquire_cam_btn = QPushButton(self.rem_sec)
        self.reacquire_cam_btn.setIcon(load_icon("videocam-outline", PALETTE["warn_text"], 15))
        self.reacquire_cam_btn.setIconSize(icon_size(15))
        self.reacquire_cam_btn.setVisible(False)
        rv.addWidget(self.reacquire_cam_btn)

        self.remote_info_lbl = QLabel(self.rem_sec)
        self.remote_info_lbl.setObjectName("MutedLabel")
        self.remote_info_lbl.setWordWrap(True)
        rv.addWidget(self.remote_info_lbl)

        root.addWidget(self.rem_sec)
        root.addStretch(1)

        self.retranslate_ui(lang, local_rot_deg=0, remote_rot_mode="auto", remote_rot_deg=0, connected=False)

    def retranslate_ui(
        self,
        lang: str,
        *,
        local_rot_deg: int,
        remote_rot_mode: str,
        remote_rot_deg: int,
        connected: bool,
    ) -> None:
        self.crop_sec.set_title(tr("lens.sec_framing", lang))
        self._fit_lbl.setText(tr("lens.fit", lang))
        self.fit_combo.blockSignals(True)
        for i in range(self.fit_combo.count()):
            data = self.fit_combo.itemData(i)
            self.fit_combo.setItemText(
                i,
                tr("lens.fit_stretch" if data == "stretch" else "lens.fit_letterbox", lang),
            )
        self.fit_combo.blockSignals(False)

        self.reset_crop_btn.setText(tr("lens.reset_crop", lang))
        self.center_crop_btn.setText(tr("lens.center_crop", lang))
        rot = int(local_rot_deg) % 360
        self.rotate_btn.setText(tr("lens.rotate_deg", lang, deg=rot) if rot else tr("lens.rotate", lang))
        self.mirror_btn.setText(tr("lens.mirror", lang))

        self.rem_sec.set_title(tr("lens.sec_remote", lang))
        self._res_lbl.setText(tr("lens.capture_res", lang))
        self._fps_lbl.setText(tr("lens.fps", lang))
        self._br_lbl.setText(tr("lens.bitrate", lang))
        self._zoom_lbl.setText(tr("lens.zoom", lang))
        if remote_rot_mode == "auto":
            self.remote_rot_mode_btn.setText(tr("lens.orient_auto", lang))
            self.remote_rot_step_btn.setText(tr("lens.orient_cur", lang, deg=remote_rot_deg))
        else:
            self.remote_rot_mode_btn.setText(tr("lens.orient_manual", lang))
            self.remote_rot_step_btn.setText(tr("lens.orient_step", lang, deg=remote_rot_deg))
        self.switch_cam_btn.setText(tr("lens.switch_cam", lang))
        self.torch_btn.setText(tr("lens.torch", lang))
        self.keyframe_btn.setText(tr("lens.keyframe", lang))
        self.reacquire_cam_btn.setText(tr("lens.reacquire", lang))
        if not connected:
            self.remote_info_lbl.setText(tr("lens.info_idle", lang))
