"""Streamlined Obsidian top bar: connection target, quick tools, telemetry pill, theater toggle, listener."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QWidget,
)

from vcam_desktop.ui.icons import icon_size, load_icon
from vcam_desktop.ui.theme import PALETTE
from vcam_desktop.ui.widgets import ElidedLabel, LinkMetricsPill, make_divider


class TopBar(QWidget):
    """Compact single-row global header that never forces window horizontal overflow."""

    def __init__(self, initial_port: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TopBar")
        self.setFixedHeight(46)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 6, 12, 6)
        layout.setSpacing(7)

        # 1. Connection target cluster
        self.wifi_icon_label = QLabel(self)
        self.wifi_icon_label.setPixmap(load_icon("wifi-off", PALETTE["text_muted"], 18).pixmap(18, 18))
        layout.addWidget(self.wifi_icon_label)

        self.ip_combo = QComboBox(self)
        self.ip_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.ip_combo.setMinimumContentsLength(14)
        self.ip_combo.setMinimumWidth(156)
        self.ip_combo.setMaximumWidth(235)
        self.ip_combo.setToolTip("本机局域网网卡与 IP 地址")
        layout.addWidget(self.ip_combo)

        self.refresh_ip_btn = QPushButton(self)
        self.refresh_ip_btn.setObjectName("IconBtn")
        self.refresh_ip_btn.setToolTip("刷新本机网卡与 IP 列表")
        self.refresh_ip_btn.setIcon(load_icon("refresh", PALETTE["text_secondary"], 16))
        self.refresh_ip_btn.setIconSize(icon_size(16))
        layout.addWidget(self.refresh_ip_btn)

        self.port_spin = QSpinBox(self)
        self.port_spin.setRange(1024, 65535)
        self.port_spin.setValue(int(initial_port))
        self.port_spin.setFixedWidth(74)
        self.port_spin.setToolTip("监听端口")
        layout.addWidget(self.port_spin)

        layout.addWidget(make_divider(vertical=True, parent=self))

        # 2. Quick connect cluster
        self.copy_btn = QPushButton("复制", self)
        self.copy_btn.setObjectName("GhostBtn")
        self.copy_btn.setToolTip("复制当前 IP:端口 到剪贴板")
        self.copy_btn.setIcon(load_icon("content-copy", PALETTE["text_secondary"], 15))
        self.copy_btn.setIconSize(icon_size(15))
        layout.addWidget(self.copy_btn)

        self.qr_btn = QPushButton("扫码", self)
        self.qr_btn.setObjectName("GhostBtn")
        self.qr_btn.setToolTip("显示局域网二维码供 FrameVCam 安卓端扫码连接")
        self.qr_btn.setIcon(load_icon("qr-code-2", PALETTE["text_secondary"], 15))
        self.qr_btn.setIconSize(icon_size(15))
        layout.addWidget(self.qr_btn)

        self.usb_btn = QPushButton("USB", self)
        self.usb_btn.setObjectName("GhostBtn")
        self.usb_btn.setToolTip("一键配置 ADB USB 有线高速通道（低延迟且不受 Wi-Fi 隔离限制）")
        self.usb_btn.setIcon(load_icon("usb", PALETTE["accent_subtle_text"], 15))
        self.usb_btn.setIconSize(icon_size(15))
        layout.addWidget(self.usb_btn)

        layout.addStretch(1)

        # 3. Live status & telemetry pill cluster
        self.conn_badge = ElidedLabel("服务未启动", parent=self)
        self.conn_badge.setObjectName("StatusBadgeIdle")
        self.conn_badge.setMaximumWidth(185)
        layout.addWidget(self.conn_badge)

        self.metrics_pill = LinkMetricsPill(self)
        layout.addWidget(self.metrics_pill)

        layout.addWidget(make_divider(vertical=True, parent=self))

        # 4. Theater toggle & primary server listener action
        self.theater_btn = QPushButton(self)
        self.theater_btn.setObjectName("IconBtn")
        self.theater_btn.setCheckable(True)
        self.theater_btn.setToolTip("专注监看模式：收起 / 展开右侧检查器 (快捷键 F)")
        self.theater_btn.setIcon(load_icon("visibility-outline", PALETTE["text_secondary"], 16))
        self.theater_btn.setIconSize(icon_size(16))
        layout.addWidget(self.theater_btn)

        self.server_btn = QPushButton("启动监听", self)
        self.server_btn.setObjectName("PrimaryBtn")
        self.server_btn.setIcon(load_icon("play-arrow", "#FFFFFF", 16))
        self.server_btn.setIconSize(icon_size(16))
        layout.addWidget(self.server_btn)
