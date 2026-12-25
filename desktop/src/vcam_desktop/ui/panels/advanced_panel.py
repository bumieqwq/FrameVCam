"""Inspector Tab 3: Transport, Codec, Hardware Decode Engine, and Preview Utilities."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from vcam_desktop.ui.icons import icon_size, load_icon
from vcam_desktop.ui.theme import PALETTE
from vcam_desktop.ui.widgets import InspectorSection


class AdvancedPanel(QWidget):
    """Frameless inspector tab for network transport, codec/decoder engine, and preview test tools."""

    def __init__(self, *, initial_backend_text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # -------------------------------------------------------------- Section 1: Transport & Codec
        net_sec = InspectorSection("传输与编码", icon_name="wifi", top_divider=False, parent=self)
        nv = net_sec.body_layout

        t_row = QHBoxLayout()
        t_row.setSpacing(8)
        t_row.addWidget(QLabel("传输协议"))
        self.transport_combo = QComboBox(net_sec)
        self.transport_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.transport_combo.setMinimumContentsLength(10)
        self.transport_combo.addItem("自动 (优先 UDP 低延迟)", "auto")
        self.transport_combo.addItem("UDP (强制超低延迟)", "udp")
        self.transport_combo.addItem("TCP (稳定兼容 / USB)", "tcp")
        t_row.addWidget(self.transport_combo, 1)
        nv.addLayout(t_row)

        c_row = QHBoxLayout()
        c_row.setSpacing(8)
        c_row.addWidget(QLabel("编码格式"))
        self.codec_combo = QComboBox(net_sec)
        self.codec_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.codec_combo.setMinimumContentsLength(10)
        self.codec_combo.addItem("自动 (按设备硬编硬解优选)", ("auto", "h264"))
        self.codec_combo.addItem("H.264 (AVC)", ("manual", "h264"))
        c_row.addWidget(self.codec_combo, 1)
        nv.addLayout(c_row)

        b_row = QHBoxLayout()
        b_row.setSpacing(8)
        self.abr_check = QCheckBox("自动动态码率 (ABR)", net_sec)
        self.abr_check.setChecked(True)
        b_row.addWidget(self.abr_check)
        b_row.addStretch(1)
        self.live_br_lbl = QLabel("-- Mbps", net_sec)
        self.live_br_lbl.setObjectName("MonoValue")
        b_row.addWidget(self.live_br_lbl)
        nv.addLayout(b_row)

        net_hint = QLabel("自动模式优先探测 UDP 连通性，遇防火墙或 USB 转发无感回落 TCP；拥塞时动态调节码率。", net_sec)
        net_hint.setObjectName("MutedLabel")
        net_hint.setWordWrap(True)
        nv.addWidget(net_hint)
        root.addWidget(net_sec)

        # -------------------------------------------------------------- Section 2: Decoder & HW Accel
        dec_sec = InspectorSection("解码与硬件加速", icon_name="tune", top_divider=True, parent=self)
        dv = dec_sec.body_layout

        e_row = QHBoxLayout()
        e_row.setSpacing(8)
        e_row.addWidget(QLabel("解码引擎"))
        self.engine_combo = QComboBox(dec_sec)
        self.engine_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.engine_combo.setMinimumContentsLength(10)
        self.engine_combo.addItem("高性能 · Rust 内核 (默认)", "rust_native")
        self.engine_combo.addItem("Rust 软解模式 (防驱动异常)", "rust_sw")
        self.engine_combo.addItem("兼容模式 (PyAV)", "compat_pyav")
        self.engine_combo.setToolTip(
            "默认采用高性能 Rust 内核（优先硬解），遇驱动异常或解码失败时自动降级至 Rust 软解或 PyAV 兼容模式"
        )
        e_row.addWidget(self.engine_combo, 1)
        dv.addLayout(e_row)

        self.decoder_backend_lbl = QLabel(initial_backend_text, dec_sec)
        self.decoder_backend_lbl.setObjectName("MutedLabel")
        self.decoder_backend_lbl.setWordWrap(True)
        dv.addWidget(self.decoder_backend_lbl)

        self.nvdec_hw_scale_check = QCheckBox("NVIDIA NVDEC 硬件裁缩快路径 (自动)", dec_sec)
        self.nvdec_hw_scale_check.setToolTip(
            "检测到 NVIDIA CUVID 硬解且画面稳定 1.2 秒后，将降采样/裁剪下沉至 GPU 硅片执行，降低 4K 显存拷贝带宽；"
            "切回裁剪编辑或拖动选框时立即无感退回全帧模式"
        )
        dv.addWidget(self.nvdec_hw_scale_check)
        root.addWidget(dec_sec)

        # -------------------------------------------------------------- Section 3: Preview & Debug
        dbg_sec = InspectorSection("预览与调试", icon_name="play-arrow", top_divider=True, parent=self)
        pv = dbg_sec.body_layout

        foot_row = QHBoxLayout()
        foot_row.setSpacing(8)
        self.eco_check = QCheckBox("省电预览 20fps", dbg_sec)
        self.eco_check.setToolTip("仅降低本窗口预览刷新率，不影响 OBS / 虚拟摄像头高帧率输出")
        foot_row.addWidget(self.eco_check, 1)

        self.sim_btn = QPushButton("本地模拟推流", dbg_sec)
        self.sim_btn.setIcon(load_icon("play-arrow", PALETTE["text_primary"], 15))
        self.sim_btn.setIconSize(icon_size(15))
        foot_row.addWidget(self.sim_btn)
        pv.addLayout(foot_row)

        root.addWidget(dbg_sec)
        root.addStretch(1)
