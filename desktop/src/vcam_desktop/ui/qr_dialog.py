"""QR Code connection dialog with manual network adapter / IP picker and live QR regeneration."""

from __future__ import annotations

import io

import qrcode
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QImage, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from vcam_desktop.net import NetworkInterface, get_network_interfaces
from vcam_desktop.protocol import build_connect_uri
from vcam_desktop.ui.icons import icon_size, load_icon
from vcam_desktop.ui.theme import DARK_STYLESHEET, PALETTE, apply_windows_dark_titlebar
from vcam_desktop.ui.widgets import repolish


class QrConnectDialog(QDialog):
    """Lets the user pick the exact LAN NIC/IP manually and live-updates the scannable QR code."""

    host_selected = Signal(str)

    def __init__(
        self,
        host: str,
        port: int,
        parent=None,
        interfaces: list[NetworkInterface] | None = None,
    ) -> None:
        super().__init__(parent)
        self._port = int(port)
        self._interfaces = interfaces if interfaces is not None else get_network_interfaces()
        self._host = host.strip() or (self._interfaces[0].ip if self._interfaces else "127.0.0.1")

        self.setWindowTitle("扫码连接手机")
        self.setModal(True)
        self.setFixedWidth(410)
        if parent is None:
            self.setStyleSheet(DARK_STYLESHEET)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        title = QLabel("选择局域网网卡并使用 FrameVCam 安卓端扫码")
        title.setObjectName("DialogTitle")
        title.setWordWrap(True)
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)

        # Manual NIC / IP selector inside QR dialog
        nic_row = QHBoxLayout()
        nic_row.setSpacing(8)
        nic_row.addWidget(QLabel("本机网卡"))
        self._nic_combo = QComboBox()
        for iface in self._interfaces:
            self._nic_combo.addItem(iface.display_label, iface.ip)

        matched = False
        for i in range(self._nic_combo.count()):
            if self._nic_combo.itemData(i) == self._host:
                self._nic_combo.setCurrentIndex(i)
                matched = True
                break
        if not matched:
            self._nic_combo.insertItem(0, f"当前地址 ({self._host})", self._host)
            self._nic_combo.setCurrentIndex(0)

        self._nic_combo.currentIndexChanged.connect(self._on_nic_changed)
        nic_row.addWidget(self._nic_combo, 1)
        layout.addLayout(nic_row)

        qr_card = QFrame(self)
        qr_card.setObjectName("QrCard")
        qr_card_l = QVBoxLayout(qr_card)
        qr_card_l.setContentsMargins(12, 12, 12, 12)
        self._qr_label = QLabel(qr_card)
        self._qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        qr_card_l.addWidget(self._qr_label)
        layout.addWidget(qr_card, alignment=Qt.AlignmentFlag.AlignCenter)

        self._addr_label = QLabel()
        self._addr_label.setObjectName("MonoValue")
        self._addr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._addr_label)

        hint = QLabel("请选择与手机同一 Wi-Fi 的物理网卡（如 WLAN / Wi-Fi），避免选择虚拟网卡或 VPN。")
        hint.setObjectName("MutedLabel")
        hint.setWordWrap(True)
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(hint)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self._copy_btn = QPushButton("复制地址")
        self._copy_btn.setIcon(load_icon("content-copy", PALETTE["text_primary"], 16))
        self._copy_btn.setIconSize(icon_size(16))
        self._copy_btn.clicked.connect(self._copy_address)

        close_btn = QPushButton("关闭")
        close_btn.setIcon(load_icon("close", PALETTE["text_secondary"], 16))
        close_btn.setIconSize(icon_size(16))
        close_btn.clicked.connect(self.accept)

        btn_row.addWidget(self._copy_btn, 1)
        btn_row.addWidget(close_btn, 1)
        layout.addLayout(btn_row)

        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.setInterval(1800)
        self._copy_reset_timer.timeout.connect(self._restore_copy_button)

        self._refresh_qr()
        apply_windows_dark_titlebar(self)

    @property
    def selected_host(self) -> str:
        return self._host

    def _on_nic_changed(self) -> None:
        ip = self._nic_combo.currentData()
        if ip:
            self._host = str(ip)
            self._refresh_qr()
            self.host_selected.emit(self._host)

    def _refresh_qr(self) -> None:
        uri = build_connect_uri(self._host, self._port)
        self._qr_label.setPixmap(self._render_qr_pixmap(uri, 224))
        self._addr_label.setText(f"地址：{self._host}:{self._port}")

    def _copy_address(self) -> None:
        QGuiApplication.clipboard().setText(f"{self._host}:{self._port}")
        self._copy_btn.setText("已复制地址")
        self._copy_btn.setObjectName("SuccessBtn")
        repolish(self._copy_btn)
        self._copy_reset_timer.start()

    def _restore_copy_button(self) -> None:
        self._copy_btn.setText("复制地址")
        self._copy_btn.setObjectName("")
        repolish(self._copy_btn)

    @staticmethod
    def _render_qr_pixmap(data: str, size: int) -> QPixmap:
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=2,
        )
        qr.add_data(data)
        qr.make(fit=True)
        pil_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
        buf = io.BytesIO()
        pil_img.save(buf, format="PNG")
        qimg = QImage.fromData(buf.getvalue(), "PNG")
        return QPixmap.fromImage(qimg).scaled(
            size,
            size,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.FastTransformation,
        )
