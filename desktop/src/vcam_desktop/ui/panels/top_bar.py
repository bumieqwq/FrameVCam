"""Streamlined Obsidian top bar: connection target, quick tools, inline telemetry pill, language & theater toggles."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QWidget,
)

from vcam_desktop.ui.i18n import tr
from vcam_desktop.ui.icons import icon_size, load_icon
from vcam_desktop.ui.theme import PALETTE
from vcam_desktop.ui.widgets import ElidedLabel, LinkMetricsPill, PopupRefreshComboBox, make_divider


class TopBar(QWidget):
    """Compact single-row global header with elastic status width and zero spinbox clutter."""

    def __init__(self, initial_port: int, lang: str = "zh", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TopBar")
        self.setMinimumHeight(46)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 7, 12, 7)
        layout.setSpacing(7)

        # 1. Connection target cluster
        self.wifi_icon_label = QLabel(self)
        self.wifi_icon_label.setPixmap(load_icon("wifi-off", PALETTE["text_muted"], 18).pixmap(18, 18))
        layout.addWidget(self.wifi_icon_label)

        self.ip_combo = PopupRefreshComboBox(self)
        self.ip_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.ip_combo.setMinimumContentsLength(14)
        self.ip_combo.setMinimumWidth(156)
        self.ip_combo.setMaximumWidth(235)
        layout.addWidget(self.ip_combo)

        self.refresh_ip_btn = QPushButton(self)
        self.refresh_ip_btn.setObjectName("IconBtn")
        self.refresh_ip_btn.setIcon(load_icon("refresh", PALETTE["text_secondary"], 16))
        self.refresh_ip_btn.setIconSize(icon_size(16))
        layout.addWidget(self.refresh_ip_btn)

        self.port_spin = QSpinBox(self)
        self.port_spin.setRange(1024, 65535)
        self.port_spin.setValue(int(initial_port))
        self.port_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.port_spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.port_spin.setFixedWidth(78)
        layout.addWidget(self.port_spin)

        layout.addWidget(make_divider(vertical=True, parent=self))

        # 2. Quick connect cluster
        self.copy_btn = QPushButton(self)
        self.copy_btn.setObjectName("GhostBtn")
        self.copy_btn.setIcon(load_icon("content-copy", PALETTE["text_secondary"], 15))
        self.copy_btn.setIconSize(icon_size(15))
        layout.addWidget(self.copy_btn)

        self.qr_btn = QPushButton(self)
        self.qr_btn.setObjectName("GhostBtn")
        self.qr_btn.setIcon(load_icon("qr-code-2", PALETTE["text_secondary"], 15))
        self.qr_btn.setIconSize(icon_size(15))
        layout.addWidget(self.qr_btn)

        self.usb_btn = QPushButton(self)
        self.usb_btn.setObjectName("GhostBtn")
        self.usb_btn.setIcon(load_icon("usb", PALETTE["accent_subtle_text"], 15))
        self.usb_btn.setIconSize(icon_size(15))
        layout.addWidget(self.usb_btn)

        layout.addStretch(1)

        # 3. Live status (elastic, no artificial tight cap) & single-level telemetry pill
        self.conn_badge = ElidedLabel("", parent=self)
        self.conn_badge.setObjectName("StatusBadgeIdle")
        self.conn_badge.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.conn_badge.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.conn_badge.setMaximumWidth(340)
        layout.addWidget(self.conn_badge)

        self.metrics_pill = LinkMetricsPill(self)
        layout.addWidget(self.metrics_pill)

        self.sec_badge_btn = QPushButton(self)
        self.sec_badge_btn.setObjectName("IconBtn")
        self.sec_badge_btn.setIcon(load_icon("lock-outline", PALETTE["live_text"], 16))
        self.sec_badge_btn.setIconSize(icon_size(16))
        layout.addWidget(self.sec_badge_btn)

        layout.addWidget(make_divider(vertical=True, parent=self))

        # 4. Language toggle, focus toggle & primary listener action
        self.lang_btn = QPushButton(self)
        self.lang_btn.setObjectName("LangBtn")
        layout.addWidget(self.lang_btn)

        self.theater_btn = QPushButton(self)
        self.theater_btn.setObjectName("IconBtn")
        self.theater_btn.setCheckable(True)
        self.theater_btn.setIcon(load_icon("visibility-outline", PALETTE["text_secondary"], 16))
        self.theater_btn.setIconSize(icon_size(16))
        layout.addWidget(self.theater_btn)

        self.server_btn = QPushButton(self)
        self.server_btn.setObjectName("PrimaryBtn")
        self.server_btn.setIcon(load_icon("play-arrow", "#FFFFFF", 16))
        self.server_btn.setIconSize(icon_size(16))
        layout.addWidget(self.server_btn)

        self.retranslate_ui(lang, server_running=False)

    def retranslate_ui(self, lang: str, *, server_running: bool) -> None:
        self.ip_combo.setToolTip(tr("top.ip_tip", lang))
        self.refresh_ip_btn.setToolTip(tr("top.refresh_tip", lang))
        self.port_spin.setToolTip(tr("top.port_tip", lang))
        self.copy_btn.setText(tr("top.copy", lang))
        self.copy_btn.setToolTip(tr("top.copy_tip", lang))
        self.qr_btn.setText(tr("top.qr", lang))
        self.qr_btn.setToolTip(tr("top.qr_tip", lang))
        self.usb_btn.setText(tr("top.usb", lang))
        self.usb_btn.setToolTip(tr("top.usb_tip", lang))
        self.metrics_pill.set_tooltips(
            tr("top.proto_tip", lang),
            tr("top.rtt_tip", lang),
            tr("top.loss_tip", lang),
        )
        self.lang_btn.setText(tr("lang.toggle_label", lang))
        self.lang_btn.setToolTip(tr("lang.toggle_tip", lang))
        self.theater_btn.setToolTip(tr("top.theater_tip", lang))
        self.server_btn.setText(tr("top.stop" if server_running else "top.start", lang))

    def set_security_indicator(
        self,
        lang: str,
        *,
        encryption_enabled: bool,
        loopback_plaintext: bool,
        active_cipher: str = "",
    ) -> None:
        if not encryption_enabled:
            self.sec_badge_btn.setIcon(load_icon("lock-open-outline", PALETTE["danger_text"], 16))
            self.sec_badge_btn.setToolTip(tr("top.sec_plain_tip", lang))
        elif loopback_plaintext:
            self.sec_badge_btn.setIcon(load_icon("lock-open-outline", PALETTE["warn_text"], 16))
            self.sec_badge_btn.setToolTip(tr("top.sec_loopback_tip", lang))
        else:
            self.sec_badge_btn.setIcon(load_icon("lock-outline", PALETTE["live_text"], 16))
            base = tr("top.sec_encrypted_tip", lang)
            self.sec_badge_btn.setToolTip(f"{base}\n{active_cipher}" if active_cipher else base)
