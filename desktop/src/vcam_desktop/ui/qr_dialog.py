"""QR Code connection dialog with manual network adapter / IP picker and live QR regeneration."""

from __future__ import annotations

import io

import qrcode
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication, QImage, QPixmap
from PySide6.QtWidgets import QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from vcam_desktop.net import NetworkInterface, get_network_interfaces
from vcam_desktop.protocol import build_connect_uri
from vcam_desktop.ui.icons import icon_size, load_icon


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
        self.setFixedWidth(400)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        title = QLabel("选择局域网网卡并使用 FrameVCam 安卓端扫码")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("font-size: 14px; font-weight: 600; color: #F8FAFC;")
        layout.addWidget(title)

        # Manual NIC / IP selector inside QR dialog
        nic_row = QHBoxLayout()
        nic_row.addWidget(QLabel("网卡:"))
        self._nic_combo = QComboBox()
        for iface in self._interfaces:
            self._nic_combo.addItem(iface.display_label, iface.ip)

        # Ensure selected host exists in dropdown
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

        self._qr_label = QLabel()
        self._qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._qr_label.setStyleSheet("background-color: #FFFFFF; border-radius: 10px; padding: 12px;")
        layout.addWidget(self._qr_label, alignment=Qt.AlignmentFlag.AlignCenter)

        self._addr_label = QLabel()
        self._addr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._addr_label.setStyleSheet("font-size: 13px; color: #93C5FD; font-family: Consolas, monospace;")
        layout.addWidget(self._addr_label)

        hint = QLabel("请确认选择与手机同一 Wi-Fi 的物理网卡（如 WLAN / Wi-Fi），切勿选择虚拟网卡或 VPN。")
        hint.setObjectName("MutedLabel")
        hint.setWordWrap(True)
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(hint)

        btn_row = QHBoxLayout()
        copy_btn = QPushButton("复制地址")
        copy_btn.setIcon(load_icon("content-copy", "#E2E8F0", 18))
        copy_btn.setIconSize(icon_size(18))
        copy_btn.clicked.connect(self._copy_address)

        close_btn = QPushButton("关闭")
        close_btn.setIcon(load_icon("close", "#E2E8F0", 18))
        close_btn.setIconSize(icon_size(18))
        close_btn.clicked.connect(self.accept)

        btn_row.addWidget(copy_btn)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

        self._refresh_qr()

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
        self._qr_label.setPixmap(self._render_qr_pixmap(uri, 236))
        self._addr_label.setText(f"地址：{self._host}:{self._port}")

    def _copy_address(self) -> None:
        QGuiApplication.clipboard().setText(f"{self._host}:{self._port}")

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
