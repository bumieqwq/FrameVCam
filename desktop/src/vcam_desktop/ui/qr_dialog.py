"""QR Code + 6-Digit Pairing Code connection dialog with adapter picker, external tunnel address, and bilingual UI."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING

import qrcode
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QImage, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from vcam_desktop.net import NetworkInterface, get_network_interfaces
from vcam_desktop.protocol import build_connect_uri, format_host_port, parse_connect_uri_v2
from vcam_desktop.ui.i18n import normalize_lang, tr
from vcam_desktop.ui.icons import icon_size, load_app_icon, load_icon
from vcam_desktop.ui.theme import DARK_STYLESHEET, PALETTE, apply_windows_dark_titlebar
from vcam_desktop.ui.widgets import repolish

if TYPE_CHECKING:
    from vcam_desktop.net.security import SecurityManager


class QrConnectDialog(QDialog):
    """Non-modal QR & 6-digit Connect Code window supporting LAN/tunnel NICs and external mapped addresses."""

    host_selected = Signal(str)

    def __init__(
        self,
        host: str,
        port: int,
        parent=None,
        interfaces: list[NetworkInterface] | None = None,
        lang: str = "zh",
        security_manager: SecurityManager | None = None,
    ) -> None:
        # Independent non-modal top-level Window so Linux GNOME/Mutter never locks it to MainWindow.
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
        self._security = security_manager
        self._active_code_str = ""

        if self._security is not None:
            st = self._security.pairing_code_status()
            if st.get("state") != "active":
                self._security.generate_pairing_code()

        self.setModal(False)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setFixedWidth(420)
        self.setStyleSheet(DARK_STYLESHEET)
        if parent is not None and hasattr(parent, "windowIcon") and not parent.windowIcon().isNull():
            self.setWindowIcon(parent.windowIcon())
        else:
            self.setWindowIcon(load_app_icon())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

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

        ext_row = QHBoxLayout()
        ext_row.setSpacing(8)
        self._ext_lbl = QLabel()
        ext_row.addWidget(self._ext_lbl)
        self._ext_edit = QLineEdit()
        self._ext_edit.textChanged.connect(self._refresh_qr)
        ext_row.addWidget(self._ext_edit, 1)
        layout.addLayout(ext_row)

        qr_card = QFrame(self)
        qr_card.setObjectName("QrCard")
        qr_card_l = QVBoxLayout(qr_card)
        qr_card_l.setContentsMargins(10, 10, 10, 10)
        self._qr_label = QLabel(qr_card)
        self._qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        qr_card_l.addWidget(self._qr_label)
        layout.addWidget(qr_card, alignment=Qt.AlignmentFlag.AlignCenter)

        self._addr_label = QLabel()
        self._addr_label.setObjectName("MonoValue")
        self._addr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._addr_label)

        # 6-Digit Connect Code card (shown when SecurityManager is active)
        self._code_card = QFrame(self)
        self._code_card.setObjectName("Card")
        code_l = QVBoxLayout(self._code_card)
        code_l.setContentsMargins(12, 8, 12, 8)
        code_l.setSpacing(6)

        code_hdr = QHBoxLayout()
        self._code_title_lbl = QLabel()
        self._code_title_lbl.setObjectName("SectionTitle")
        self._code_ttl_lbl = QLabel()
        self._code_ttl_lbl.setObjectName("MutedLabel")
        code_hdr.addWidget(self._code_title_lbl)
        code_hdr.addStretch(1)
        code_hdr.addWidget(self._code_ttl_lbl)
        code_l.addLayout(code_hdr)

        self._code_value_lbl = QLabel()
        self._code_value_lbl.setObjectName("DialogTitle")
        self._code_value_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        code_l.addWidget(self._code_value_lbl)

        code_btns = QHBoxLayout()
        code_btns.setSpacing(8)
        self._refresh_code_btn = QPushButton()
        self._refresh_code_btn.setIcon(load_icon("refresh", PALETTE["text_primary"], 15))
        self._refresh_code_btn.setIconSize(icon_size(15))
        self._refresh_code_btn.clicked.connect(self._on_refresh_code_clicked)

        self._copy_code_btn = QPushButton()
        self._copy_code_btn.setIcon(load_icon("key-outline", PALETTE["text_primary"], 15))
        self._copy_code_btn.setIconSize(icon_size(15))
        self._copy_code_btn.clicked.connect(self._copy_pairing_code)
        code_btns.addWidget(self._refresh_code_btn, 1)
        code_btns.addWidget(self._copy_code_btn, 1)
        code_l.addLayout(code_btns)

        self._fp_label = QLabel()
        self._fp_label.setObjectName("MutedLabel")
        self._fp_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        code_l.addWidget(self._fp_label)

        self._code_card.setVisible(self._security is not None)
        layout.addWidget(self._code_card)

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

        self._code_copy_timer = QTimer(self)
        self._code_copy_timer.setSingleShot(True)
        self._code_copy_timer.setInterval(1800)
        self._code_copy_timer.timeout.connect(self._restore_copy_code_button)

        self._ttl_timer = QTimer(self)
        self._ttl_timer.setInterval(1000)
        self._ttl_timer.timeout.connect(self._refresh_code_ui)
        if self._security is not None:
            self._ttl_timer.start()

        self._apply_language_texts()
        self._populate_interfaces()
        self._refresh_code_ui()
        self._refresh_qr()
        apply_windows_dark_titlebar(self)

    @property
    def selected_host(self) -> str:
        return self._host

    def _effective_host_port(self) -> tuple[str, int]:
        ext = self._ext_edit.text().strip()
        if ext:
            parsed = parse_connect_uri_v2(ext)
            if parsed is not None:
                return parsed.host, parsed.port
            return ext, self._port
        return self._host, self._port

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._centered_once:
            self._centered_once = True
            self._center_over_owner()

    def closeEvent(self, event) -> None:
        self._ttl_timer.stop()
        super().closeEvent(event)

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
        self._ext_lbl.setText(tr("qr.ext_addr", self._lang))
        self._ext_edit.setPlaceholderText(tr("qr.ext_placeholder", self._lang))
        self._code_title_lbl.setText(tr("qr.code_lbl", self._lang))
        self._refresh_code_btn.setText(tr("qr.code_refresh", self._lang))
        self._hint_lbl.setText(tr("qr.hint", self._lang))
        self._close_btn.setText(tr("qr.close", self._lang))
        if not self._copy_reset_timer.isActive():
            self._copy_btn.setText(tr("qr.copy", self._lang))
        else:
            self._copy_btn.setText(tr("qr.copied", self._lang))
        if not self._code_copy_timer.isActive():
            self._copy_code_btn.setText(tr("qr.code_copy", self._lang))
        else:
            self._copy_code_btn.setText(tr("qr.code_copied", self._lang))
        if self._security is not None:
            self._fp_label.setText(tr("qr.fp_lbl", self._lang, fp=self._security.server_short_fingerprint))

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
        self._refresh_code_ui()
        self._refresh_qr()

    def _on_nic_changed(self) -> None:
        ip = self._nic_combo.currentData()
        if ip:
            self._host = str(ip)
            self._refresh_qr()
            self.host_selected.emit(self._host)

    def _on_refresh_code_clicked(self) -> None:
        if self._security is None:
            return
        self._security.generate_pairing_code()
        self._refresh_code_ui()
        self._refresh_qr()

    def _refresh_code_ui(self) -> None:
        if self._security is None:
            return
        st = self._security.pairing_code_status()
        state = str(st.get("state", "inactive"))
        if state == "active":
            code = str(st.get("code", ""))
            self._active_code_str = code
            rem = max(0, int(float(st.get("remaining_sec", 0.0))))
            self._code_value_lbl.setText(f"{code[:3]} {code[3:]}" if len(code) == 6 else code)
            self._code_ttl_lbl.setText(tr("qr.code_ttl", self._lang, mm=rem // 60, ss=rem % 60))
            self._copy_code_btn.setEnabled(True)
        elif state == "expired":
            self._active_code_str = ""
            self._code_value_lbl.setText(tr("qr.code_expired", self._lang))
            self._code_ttl_lbl.setText("")
            self._copy_code_btn.setEnabled(False)
        elif state == "invalidated":
            self._active_code_str = ""
            self._code_value_lbl.setText(tr("qr.code_invalidated", self._lang))
            self._code_ttl_lbl.setText("")
            self._copy_code_btn.setEnabled(False)
        else:
            self._active_code_str = ""
            self._code_value_lbl.setText(tr("qr.code_inactive", self._lang))
            self._code_ttl_lbl.setText("")
            self._copy_code_btn.setEnabled(False)

    def _refresh_qr(self) -> None:
        eff_host, eff_port = self._effective_host_port()
        if self._security is not None:
            is_plain = self._security.is_plaintext_allowed_for_ip(eff_host)
            self._code_card.setVisible(not is_plain)
            self._hint_lbl.setText(tr("qr.plain_notice" if is_plain else "qr.hint", self._lang))
            uri = self._security.build_v2_connect_uri(eff_host, eff_port, ensure_active_token=False)
        else:
            uri = build_connect_uri(eff_host, eff_port)
        self._qr_label.setPixmap(self._render_qr_pixmap(uri, 208))
        self._addr_label.setText(tr("qr.addr", self._lang, host=eff_host, port=eff_port))

    def _copy_address(self) -> None:
        eff_host, eff_port = self._effective_host_port()
        QGuiApplication.clipboard().setText(format_host_port(eff_host, eff_port))
        self._copy_btn.setText(tr("qr.copied", self._lang))
        self._copy_btn.setObjectName("SuccessBtn")
        repolish(self._copy_btn)
        self._copy_reset_timer.start()

    def _restore_copy_button(self) -> None:
        self._copy_btn.setText(tr("qr.copy", self._lang))
        self._copy_btn.setObjectName("")
        repolish(self._copy_btn)

    def _copy_pairing_code(self) -> None:
        if not self._active_code_str:
            return
        QGuiApplication.clipboard().setText(self._active_code_str)
        self._copy_code_btn.setText(tr("qr.code_copied", self._lang))
        self._copy_code_btn.setObjectName("SuccessBtn")
        repolish(self._copy_code_btn)
        self._code_copy_timer.start()

    def _restore_copy_code_button(self) -> None:
        self._copy_code_btn.setText(tr("qr.code_copy", self._lang))
        self._copy_code_btn.setObjectName("")
        repolish(self._copy_code_btn)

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
