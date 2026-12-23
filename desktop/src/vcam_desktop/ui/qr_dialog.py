"""QR Code connection dialog for one-scan Android pairing."""

from __future__ import annotations

import io

import qrcode
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication, QImage, QPixmap
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from vcam_desktop.protocol import build_connect_uri
from vcam_desktop.ui.icons import icon_size, load_icon


class QrConnectDialog(QDialog):
    """Displays scannable vcam://connect?host=...&port=... QR code."""

    def __init__(self, host: str, port: int, parent=None) -> None:
        super().__init__(parent)
        self._host = host
        self._port = port
        self._uri = build_connect_uri(host, port)

        self.setWindowTitle("扫码连接手机")
        self.setModal(True)
        self.setFixedWidth(360)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)

        title = QLabel("使用 VCam 安卓端扫描二维码")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("font-size: 15px; font-weight: 600; color: #F8FAFC;")
        layout.addWidget(title)

        qr_label = QLabel()
        qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        qr_label.setStyleSheet("background-color: #FFFFFF; border-radius: 10px; padding: 12px;")
        qr_label.setPixmap(self._render_qr_pixmap(self._uri, 240))
        layout.addWidget(qr_label, alignment=Qt.AlignmentFlag.AlignCenter)

        addr_label = QLabel(f"地址：{host}:{port}")
        addr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        addr_label.setStyleSheet("font-size: 13px; color: #93C5FD; font-family: Consolas, monospace;")
        layout.addWidget(addr_label)

        hint = QLabel("请确保手机与电脑连接在同一局域网 Wi-Fi，\n或直接手动输入上方 IP 与端口。")
        hint.setObjectName("MutedLabel")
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
