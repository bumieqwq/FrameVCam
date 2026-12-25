"""Inspector Tab 2: Local Framing Adjustments and Remote Phone Camera Controls."""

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

from vcam_desktop.ui.icons import icon_size, load_icon
from vcam_desktop.ui.theme import PALETTE
from vcam_desktop.ui.widgets import InspectorSection


class LensPanel(QWidget):
    """Frameless inspector tab combining local framing tools with remote Android lens controls."""

    def __init__(self, *, zoom_slider_max: int = 1000, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # -------------------------------------------------------------- Section 1: Local Framing
        crop_sec = InspectorSection("本地画面微调", icon_name="crop", top_divider=False, parent=self)
        cv = crop_sec.body_layout

        fit_row = QHBoxLayout()
        fit_row.setSpacing(8)
        fit_row.addWidget(QLabel("适配方式"))
        self.fit_combo = QComboBox(crop_sec)
        self.fit_combo.addItem("等比补黑边 (不变形)", "letterbox")
        self.fit_combo.addItem("拉伸填满输出", "stretch")
        fit_row.addWidget(self.fit_combo, 1)
        cv.addLayout(fit_row)

        act_row1 = QHBoxLayout()
        act_row1.setSpacing(6)
        self.reset_crop_btn = QPushButton("重置全屏", crop_sec)
        self.reset_crop_btn.setIcon(load_icon("restart-alt", PALETTE["text_secondary"], 15))
        self.reset_crop_btn.setIconSize(icon_size(15))

        self.center_crop_btn = QPushButton("居中选框", crop_sec)
        self.center_crop_btn.setIcon(load_icon("center-focus-strong-outline", PALETTE["text_secondary"], 15))
        self.center_crop_btn.setIconSize(icon_size(15))

        act_row1.addWidget(self.reset_crop_btn, 1)
        act_row1.addWidget(self.center_crop_btn, 1)
        cv.addLayout(act_row1)

        act_row2 = QHBoxLayout()
        act_row2.setSpacing(6)
        self.rotate_btn = QPushButton("本地旋转 90°", crop_sec)
        self.rotate_btn.setIcon(load_icon("rotate-right", PALETTE["text_secondary"], 15))
        self.rotate_btn.setIconSize(icon_size(15))

        self.mirror_btn = QPushButton("水平镜像", crop_sec)
        self.mirror_btn.setCheckable(True)
        self.mirror_btn.setIcon(load_icon("flip", PALETTE["text_secondary"], 15))
        self.mirror_btn.setIconSize(icon_size(15))

        act_row2.addWidget(self.rotate_btn, 1)
        act_row2.addWidget(self.mirror_btn, 1)
        cv.addLayout(act_row2)

        root.addWidget(crop_sec)

        # -------------------------------------------------------------- Section 2: Remote Phone Lens
        rem_sec = InspectorSection("手机镜头联动", icon_name="cameraswitch-outline", top_divider=True, parent=self)
        rv = rem_sec.body_layout

        r1 = QHBoxLayout()
        r1.setSpacing(8)
        r1.addWidget(QLabel("采集分辨率"))
        self.remote_res_combo = QComboBox(rem_sec)
        self.remote_res_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.remote_res_combo.setMinimumContentsLength(10)
        r1.addWidget(self.remote_res_combo, 1)
        rv.addLayout(r1)

        r2 = QHBoxLayout()
        r2.setSpacing(6)
        r2.addWidget(QLabel("帧率"))
        self.remote_fps_combo = QComboBox(rem_sec)
        r2.addWidget(self.remote_fps_combo, 1)

        r2.addWidget(QLabel("码率"))
        self.remote_br_combo = QComboBox(rem_sec)
        r2.addWidget(self.remote_br_combo, 1)
        rv.addLayout(r2)

        r3 = QHBoxLayout()
        r3.setSpacing(6)
        self.remote_rot_mode_btn = QPushButton("方向：自动挡", rem_sec)
        self.remote_rot_mode_btn.setCheckable(True)
        self.remote_rot_mode_btn.setChecked(True)
        self.remote_rot_mode_btn.setIcon(load_icon("screen-rotation", PALETTE["text_primary"], 15))
        self.remote_rot_mode_btn.setIconSize(icon_size(15))

        self.remote_rot_step_btn = QPushButton("当前 0°", rem_sec)
        self.remote_rot_step_btn.setIcon(load_icon("rotate-right", PALETTE["text_secondary"], 15))
        self.remote_rot_step_btn.setIconSize(icon_size(15))

        r3.addWidget(self.remote_rot_mode_btn, 1)
        r3.addWidget(self.remote_rot_step_btn)
        rv.addLayout(r3)

        # Continuous logarithmic zoom slider + quick presets
        z_hdr = QHBoxLayout()
        z_hdr.addWidget(QLabel("连续变焦"))
        z_hdr.addStretch(1)
        self.remote_zoom_lbl = QLabel("1.0x", rem_sec)
        self.remote_zoom_lbl.setObjectName("MonoValue")
        z_hdr.addWidget(self.remote_zoom_lbl)
        rv.addLayout(z_hdr)

        self.remote_zoom_slider = QSlider(Qt.Orientation.Horizontal, rem_sec)
        self.remote_zoom_slider.setRange(0, zoom_slider_max)
        self.remote_zoom_slider.setValue(0)
        rv.addWidget(self.remote_zoom_slider)

        self.zoom_preset_row = QHBoxLayout()
        self.zoom_preset_row.setSpacing(5)
        self.zoom_preset_buttons: list[QPushButton] = []
        rv.addLayout(self.zoom_preset_row)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.switch_cam_btn = QPushButton("切镜头", rem_sec)
        self.switch_cam_btn.setIcon(load_icon("cameraswitch-outline", PALETTE["text_secondary"], 15))
        self.switch_cam_btn.setIconSize(icon_size(15))

        self.torch_btn = QPushButton("补光灯", rem_sec)
        self.torch_btn.setCheckable(True)
        self.torch_btn.setIcon(load_icon("flash-off", PALETTE["text_secondary"], 15))
        self.torch_btn.setIconSize(icon_size(15))

        self.keyframe_btn = QPushButton("关键帧", rem_sec)
        self.keyframe_btn.setIcon(load_icon("refresh", PALETTE["text_secondary"], 15))
        self.keyframe_btn.setIconSize(icon_size(15))

        row.addWidget(self.switch_cam_btn, 1)
        row.addWidget(self.torch_btn, 1)
        row.addWidget(self.keyframe_btn, 1)
        rv.addLayout(row)

        self.reacquire_cam_btn = QPushButton("通知手机重新获取摄像头", rem_sec)
        self.reacquire_cam_btn.setIcon(load_icon("videocam-outline", PALETTE["warn_text"], 15))
        self.reacquire_cam_btn.setIconSize(icon_size(15))
        self.reacquire_cam_btn.setVisible(False)
        rv.addWidget(self.reacquire_cam_btn)

        self.remote_info_lbl = QLabel("连接手机后自动识别当前镜头支持的分辨率、帧率与变焦范围", rem_sec)
        self.remote_info_lbl.setObjectName("MutedLabel")
        self.remote_info_lbl.setWordWrap(True)
        rv.addWidget(self.remote_info_lbl)

        root.addWidget(rem_sec)
        root.addStretch(1)
