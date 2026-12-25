"""QR Code connection dialog with manual network adapter / IP picker and bilingual UI."""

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
from vcam_desktop.ui.i18n import normalize_lang, tr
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
        lang: str = "zh",
    ) -> None:
        super().__init__(parent)
        self._lang = normalize_lang(lang)
        self._port = int(port)
        self._interfaces = interfaces if interfaces is not None else get_network_interfaces()
        self._host = host.strip() or (self._interfaces[0].ip if self._interfaces else "127.0.0.1")

        self.setWindowTitle(tr("qr.window_title", self._lang))
        self.setModal(True)
        self.setFixedWidth(400)
        if parent is None:
            self.setStyleSheet(DARK_STYLESHEET)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        title = QLabel(tr("qr.title", self._lang))
        title.setObjectName("DialogTitle")
        title.setWordWrap(True)
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)

        nic_row = QHBoxLayout()
        nic_row.setSpacing(8)
        nic_row.addWidget(QLabel(tr("qr.nic", self._lang)))
        self._nic_combo = QComboBox()
        for iface in self._interfaces:
            self._nic_combo.addItem(iface.format_label(self._lang), iface.ip)

        matched = False
        for i in range(self._nic_combo.count()):
            if self._nic_combo.itemData(i) == self._host:
                self._nic_combo.setCurrentIndex(i)
                matched = True
                break
        if not matched:
            self._nic_combo.insertItem(0, tr("qr.cur_addr", self._lang, ip=self._host), self._host)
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

        hint = QLabel(tr("qr.hint", self._lang))
        hint.setObjectName("MutedLabel")
        hint.setWordWrap(True)
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(hint)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self._copy_btn = QPushButton(tr("qr.copy", self._lang))
        self._copy_btn.setIcon(load_icon("content-copy", PALETTE["text_primary"], 16))
        self._copy_btn.setIconSize(icon_size(16))
        self._copy_btn.clicked.connect(self._copy_address)

        close_btn = QPushButton(tr("qr.close", self._lang))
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
        self._addr_label.setText(tr("qr.addr", self._lang, host=self._host, port=self._port))

    def _copy_address(self) -> None:
        QGuiApplication.clipboard().setText(f"{self._host}:{self._port}")
        self._copy_btn.setText(tr("qr.copied", self._lang))
        self._copy_btn.setObjectName("SuccessBtn")
        repolish(self._copy_btn)
        self._copy_reset_timer.start()

    def _restore_copy_button(self) -> None:
        self._copy_btn.setText(tr("qr.copy", self._lang))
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
