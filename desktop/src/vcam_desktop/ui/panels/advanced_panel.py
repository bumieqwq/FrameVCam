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

from vcam_desktop.ui.i18n import tr
from vcam_desktop.ui.icons import icon_size, load_icon
from vcam_desktop.ui.theme import PALETTE
from vcam_desktop.ui.widgets import InspectorSection


class AdvancedPanel(QWidget):
    """Frameless inspector tab for network transport, codec/decoder engine, and preview test tools."""

    def __init__(self, *, initial_backend_text: str, lang: str = "zh", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # -------------------------------------------------------------- Section 1: Transport & Codec
        self.net_sec = InspectorSection("", icon_name="wifi", top_divider=False, parent=self)
        nv = self.net_sec.body_layout

        t_row = QHBoxLayout()
        t_row.setSpacing(8)
        self._transport_lbl = QLabel(self.net_sec)
        t_row.addWidget(self._transport_lbl)
        self.transport_combo = QComboBox(self.net_sec)
        self.transport_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.transport_combo.setMinimumContentsLength(10)
        self.transport_combo.addItem("", "auto")
        self.transport_combo.addItem("", "udp")
        self.transport_combo.addItem("", "tcp")
        t_row.addWidget(self.transport_combo, 1)
        nv.addLayout(t_row)

        c_row = QHBoxLayout()
        c_row.setSpacing(8)
        self._codec_lbl = QLabel(self.net_sec)
        c_row.addWidget(self._codec_lbl)
        self.codec_combo = QComboBox(self.net_sec)
        self.codec_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.codec_combo.setMinimumContentsLength(10)
        self.codec_combo.addItem(tr("adv.codec_auto", lang), ("auto", "h264"))
        self.codec_combo.addItem("H.264", ("manual", "h264"))
        c_row.addWidget(self.codec_combo, 1)
        nv.addLayout(c_row)

        b_row = QHBoxLayout()
        b_row.setSpacing(8)
        self.abr_check = QCheckBox(self.net_sec)
        self.abr_check.setChecked(True)
        b_row.addWidget(self.abr_check)
        b_row.addStretch(1)
        self.live_br_lbl = QLabel("-- Mbps", self.net_sec)
        self.live_br_lbl.setObjectName("MonoValue")
        b_row.addWidget(self.live_br_lbl)
        nv.addLayout(b_row)

        root.addWidget(self.net_sec)

        # -------------------------------------------------------------- Section 2: Decoder & HW Accel
        self.dec_sec = InspectorSection("", icon_name="tune", top_divider=True, parent=self)
        dv = self.dec_sec.body_layout

        e_row = QHBoxLayout()
        e_row.setSpacing(8)
        self._engine_lbl = QLabel(self.dec_sec)
        e_row.addWidget(self._engine_lbl)
        self.engine_combo = QComboBox(self.dec_sec)
        self.engine_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.engine_combo.setMinimumContentsLength(10)
        self.engine_combo.addItem("", "rust_native")
        self.engine_combo.addItem("", "rust_sw")
        self.engine_combo.addItem("", "compat_pyav")
        e_row.addWidget(self.engine_combo, 1)
        dv.addLayout(e_row)

        self.decoder_backend_lbl = QLabel(initial_backend_text, self.dec_sec)
        self.decoder_backend_lbl.setObjectName("MutedLabel")
        self.decoder_backend_lbl.setWordWrap(True)
        dv.addWidget(self.decoder_backend_lbl)

        self.nvdec_hw_scale_check = QCheckBox(self.dec_sec)
        dv.addWidget(self.nvdec_hw_scale_check)
        root.addWidget(self.dec_sec)

        # -------------------------------------------------------------- Section 3: Security & Tunnel
        self.sec_sec = InspectorSection("", icon_name="shield-outline", top_divider=True, parent=self)
        sv = self.sec_sec.body_layout

        self.enc_check = QCheckBox(self.sec_sec)
        self.enc_check.setChecked(True)
        sv.addWidget(self.enc_check)

        self.loopback_plain_check = QCheckBox(self.sec_sec)
        self.loopback_plain_check.setChecked(False)
        sv.addWidget(self.loopback_plain_check)

        bind_row = QHBoxLayout()
        bind_row.setSpacing(8)
        self._bind_lbl = QLabel(self.sec_sec)
        bind_row.addWidget(self._bind_lbl)
        self.bind_combo = QComboBox(self.sec_sec)
        self.bind_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.bind_combo.setMinimumContentsLength(10)
        self.bind_combo.addItem("", "all")
        self.bind_combo.addItem("", "nic")
        bind_row.addWidget(self.bind_combo, 1)
        sv.addLayout(bind_row)

        sec_btn_row = QHBoxLayout()
        sec_btn_row.setSpacing(6)
        self.trusted_btn = QPushButton(self.sec_sec)
        self.trusted_btn.setIcon(load_icon("verified-user-outline", PALETTE["text_secondary"], 15))
        self.trusted_btn.setIconSize(icon_size(15))
        self.fw_btn = QPushButton(self.sec_sec)
        self.fw_btn.setIcon(load_icon("shield-outline", PALETTE["text_secondary"], 15))
        self.fw_btn.setIconSize(icon_size(15))
        sec_btn_row.addWidget(self.trusted_btn, 1)
        sec_btn_row.addWidget(self.fw_btn, 1)
        sv.addLayout(sec_btn_row)

        self.sec_status_lbl = QLabel(self.sec_sec)
        self.sec_status_lbl.setObjectName("MutedLabel")
        self.sec_status_lbl.setWordWrap(True)
        sv.addWidget(self.sec_status_lbl)

        root.addWidget(self.sec_sec)

        # -------------------------------------------------------------- Section 4: Preview & Debug
        self.dbg_sec = InspectorSection("", icon_name="play-arrow", top_divider=True, parent=self)
        pv = self.dbg_sec.body_layout

        foot_row = QHBoxLayout()
        foot_row.setSpacing(8)
        self.eco_check = QCheckBox(self.dbg_sec)
        foot_row.addWidget(self.eco_check, 1)

        self.sim_btn = QPushButton(self.dbg_sec)
        self.sim_btn.setIcon(load_icon("play-arrow", PALETTE["text_primary"], 15))
        self.sim_btn.setIconSize(icon_size(15))
        foot_row.addWidget(self.sim_btn)
        pv.addLayout(foot_row)

        root.addWidget(self.dbg_sec)
        root.addStretch(1)

        self.retranslate_ui(lang, sim_running=False)

    def retranslate_ui(
        self,
        lang: str,
        *,
        sim_running: bool,
        trusted_count: int = 0,
        encryption_enabled: bool = True,
        loopback_plaintext: bool = False,
        cipher_label: str = "AES-HW / ChaCha20",
    ) -> None:
        self.net_sec.set_title(tr("adv.sec_transport", lang))
        self._transport_lbl.setText(tr("adv.transport", lang))
        self.transport_combo.setToolTip(tr("adv.transport_tip", lang))
        t_keys = {
            "auto": "adv.transport_auto",
            "udp": "adv.transport_udp",
            "tcp": "adv.transport_tcp",
        }
        self.transport_combo.blockSignals(True)
        for i in range(self.transport_combo.count()):
            m = str(self.transport_combo.itemData(i) or "")
            if m in t_keys:
                self.transport_combo.setItemText(i, tr(t_keys[m], lang))
        self.transport_combo.blockSignals(False)

        self._codec_lbl.setText(tr("adv.codec", lang))
        self.abr_check.setText(tr("adv.abr", lang))
        self.abr_check.setToolTip(tr("adv.abr_tip", lang))

        self.dec_sec.set_title(tr("adv.sec_decode", lang))
        self._engine_lbl.setText(tr("adv.engine", lang))
        self.engine_combo.setToolTip(tr("adv.engine_tip", lang))
        e_keys = {
            "rust_native": "adv.engine_rust_native",
            "rust_sw": "adv.engine_rust_sw",
            "compat_pyav": "adv.engine_compat_pyav",
        }
        self.engine_combo.blockSignals(True)
        for i in range(self.engine_combo.count()):
            e = str(self.engine_combo.itemData(i) or "")
            if e in e_keys:
                self.engine_combo.setItemText(i, tr(e_keys[e], lang))
        self.engine_combo.blockSignals(False)

        self.nvdec_hw_scale_check.setText(tr("adv.nvdec", lang))
        self.nvdec_hw_scale_check.setToolTip(tr("adv.nvdec_tip", lang))

        self.sec_sec.set_title(tr("adv.sec_security", lang))
        self.enc_check.setText(tr("adv.enc_check", lang))
        self.enc_check.setToolTip(tr("adv.enc_tip", lang))
        self.loopback_plain_check.setText(tr("adv.loopback_plain_check", lang))
        self.loopback_plain_check.setToolTip(tr("adv.loopback_plain_tip", lang))
        self._bind_lbl.setText(tr("adv.bind_mode", lang))
        self.bind_combo.blockSignals(True)
        for i in range(self.bind_combo.count()):
            v = str(self.bind_combo.itemData(i) or "")
            if v == "all":
                self.bind_combo.setItemText(i, tr("adv.bind_all", lang))
            elif v == "nic":
                self.bind_combo.setItemText(i, tr("adv.bind_nic", lang))
        self.bind_combo.blockSignals(False)
        self.trusted_btn.setText(tr("adv.trusted_btn", lang, n=trusted_count))
        self.fw_btn.setText(tr("adv.fw_btn", lang))
        if not encryption_enabled:
            self.sec_status_lbl.setText(tr("adv.sec_note_plain", lang))
        elif loopback_plaintext:
            self.sec_status_lbl.setText(tr("adv.sec_note_loopback", lang))
        else:
            self.sec_status_lbl.setText(tr("adv.sec_note_enc", lang, cipher=cipher_label))

        self.dbg_sec.set_title(tr("adv.sec_debug", lang))
        self.eco_check.setText(tr("adv.eco", lang))
        self.eco_check.setToolTip(tr("adv.eco_tip", lang))
        self.sim_btn.setText(tr("adv.sim_stop" if sim_running else "adv.sim_start", lang))
