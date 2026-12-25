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

        # -------------------------------------------------------------- Section 3: Preview & Debug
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

    def retranslate_ui(self, lang: str, *, sim_running: bool) -> None:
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

        self.dbg_sec.set_title(tr("adv.sec_debug", lang))
        self.eco_check.setText(tr("adv.eco", lang))
        self.eco_check.setToolTip(tr("adv.eco_tip", lang))
        self.sim_btn.setText(tr("adv.sim_stop" if sim_running else "adv.sim_start", lang))
