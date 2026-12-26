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
from vcam_desktop.ui.icons import icon_size, load_app_icon, load_icon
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
        # Use an independent non-modal top-level window (Qt parent=None) so Linux GNOME/Mutter
        # (`attach-modal-dialogs`) and Wayland `xdg_toplevel::set_parent` never fuse the QR window
        # onto the main window titlebar, allowing free dragging on all desktop environments.
        super().__init__(
            None,
            Qt.WindowType.Window
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
            | Qt.WindowType.WindowSystemMenuHint,
        )
        self._owner = parent
        self._centered_once = False
        self._lang = normalize_lang(lang)
        self._port = int(port)
        self._interfaces = interfaces if interfaces is not None else get_network_interfaces()
        self._host = host.strip() or (self._interfaces[0].ip if self._interfaces else "127.0.0.1")

        self.setModal(False)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setFixedWidth(400)
        self.setStyleSheet(DARK_STYLESHEET)
        if parent is not None and hasattr(parent, "windowIcon") and not parent.windowIcon().isNull():
            self.setWindowIcon(parent.windowIcon())
        else:
            self.setWindowIcon(load_app_icon())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        self._title_lbl = QLabel()
        self._title_lbl.setObjectName("DialogTitle")
        self._title_lbl.setWordWrap(True)
        self._title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._title_lbl)

        nic_row = QHBoxLayout()
        nic_row.setSpacing(8)
        self._nic_lbl = QLabel()
        nic_row.addWidget(self._nic_lbl)
        self._nic_combo = QComboBox()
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

        self._hint_lbl = QLabel()
        self._hint_lbl.setObjectName("MutedLabel")
        self._hint_lbl.setWordWrap(True)
        self._hint_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._hint_lbl)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self._copy_btn = QPushButton()
        self._copy_btn.setIcon(load_icon("content-copy", PALETTE["text_primary"], 16))
        self._copy_btn.setIconSize(icon_size(16))
        self._copy_btn.clicked.connect(self._copy_address)

        self._close_btn = QPushButton()
        self._close_btn.setIcon(load_icon("close", PALETTE["text_secondary"], 16))
        self._close_btn.setIconSize(icon_size(16))
        self._close_btn.clicked.connect(self.accept)

        btn_row.addWidget(self._copy_btn, 1)
        btn_row.addWidget(self._close_btn, 1)
        layout.addLayout(btn_row)

        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.setInterval(1800)
        self._copy_reset_timer.timeout.connect(self._restore_copy_button)

        self._apply_language_texts()
        self._populate_interfaces()
        self._refresh_qr()
        apply_windows_dark_titlebar(self)

    @property
    def selected_host(self) -> str:
        return self._host

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._centered_once:
            self._centered_once = True
            self._center_over_owner()

    def _center_over_owner(self) -> None:
        owner = self._owner
        if owner is None or not hasattr(owner, "frameGeometry"):
            return
        try:
            owner_rect = owner.frameGeometry()
            if owner_rect.isEmpty():
                return
            self.adjustSize()
            geo = self.frameGeometry()
            geo.moveCenter(owner_rect.center())
            screen = owner.screen() if hasattr(owner, "screen") else QGuiApplication.primaryScreen()
            if screen is not None:
                avail = screen.availableGeometry()
                x = max(avail.left(), min(geo.left(), avail.right() - geo.width()))
                y = max(avail.top(), min(geo.top(), avail.bottom() - geo.height()))
                self.move(x, y)
            else:
                self.move(geo.topLeft())
        except Exception:
            pass

    def _apply_language_texts(self) -> None:
        self.setWindowTitle(tr("qr.window_title", self._lang))
        self._title_lbl.setText(tr("qr.title", self._lang))
        self._nic_lbl.setText(tr("qr.nic", self._lang))
        self._hint_lbl.setText(tr("qr.hint", self._lang))
        self._close_btn.setText(tr("qr.close", self._lang))
        if not self._copy_reset_timer.isActive():
            self._copy_btn.setText(tr("qr.copy", self._lang))
        else:
            self._copy_btn.setText(tr("qr.copied", self._lang))

    def _populate_interfaces(self) -> None:
        self._nic_combo.blockSignals(True)
        try:
            self._nic_combo.clear()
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
        finally:
            self._nic_combo.blockSignals(False)

    def update_connection(
        self,
        host: str,
        port: int,
        interfaces: list[NetworkInterface] | None = None,
        lang: str | None = None,
    ) -> None:
        """Refresh host/port/NIC list and UI language in place when the non-modal QR window is reused."""
        if lang is not None:
            self._lang = normalize_lang(lang)
        self._port = int(port)
        if interfaces is not None:
            self._interfaces = interfaces
        cleaned = host.strip()
        if cleaned:
            self._host = cleaned
        elif self._interfaces:
            self._host = self._interfaces[0].ip
        else:
            self._host = "127.0.0.1"
        self._apply_language_texts()
        self._populate_interfaces()
        self._refresh_qr()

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
