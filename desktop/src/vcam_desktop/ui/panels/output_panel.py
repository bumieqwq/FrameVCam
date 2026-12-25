"""Inspector Tab 1: Virtual Camera Output, OBS Capture, and Collapsible Driver Setup."""

from __future__ import annotations

import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from vcam_desktop.ui.i18n import backend_label, output_presets_for_lang, tr
from vcam_desktop.ui.icons import icon_size, load_icon
from vcam_desktop.ui.theme import PALETTE
from vcam_desktop.ui.widgets import CollapsibleSection, InspectorSection


class OutputPanel(QWidget):
    """Frameless inspector tab for virtual camera output and OBS capture paths."""

    def __init__(
        self,
        *,
        custom_res_tag: str,
        initial_out_width: int,
        initial_out_height: int,
        initial_obs_port: int,
        available_backend_codes: list[str],
        native_driver_registered: bool,
        win11_mf_supported: bool,
        mf_driver_registered: bool,
        obs_plugin_installed: bool,
        lang: str = "zh",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._custom_res_tag = custom_res_tag
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # -------------------------------------------------------------- Section 1: Virtual Camera
        self.vcam_sec = InspectorSection("", icon_name="videocam-outline", top_divider=False, parent=self)
        v = self.vcam_sec.body_layout

        res_row = QHBoxLayout()
        res_row.setSpacing(8)
        self._res_lbl = QLabel(self.vcam_sec)
        res_row.addWidget(self._res_lbl)
        self.res_combo = QComboBox(self.vcam_sec)
        self.res_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.res_combo.setMinimumContentsLength(12)
        for label, w, h in output_presets_for_lang(lang):
            self.res_combo.addItem(label, (w, h))
        self.res_combo.addItem(tr("out.custom_option", lang), custom_res_tag)
        res_row.addWidget(self.res_combo, 1)
        v.addLayout(res_row)

        # Inline Custom W x H Row (buttonless clean numeric inputs)
        self.custom_res_row_widget = QWidget(self.vcam_sec)
        crow = QHBoxLayout(self.custom_res_row_widget)
        crow.setContentsMargins(0, 0, 0, 0)
        crow.setSpacing(6)
        self._custom_lbl = QLabel(self.custom_res_row_widget)
        crow.addWidget(self._custom_lbl)

        self.custom_w_spin = QSpinBox(self.custom_res_row_widget)
        self.custom_w_spin.setRange(160, 3840)
        self.custom_w_spin.setSingleStep(2)
        self.custom_w_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.custom_w_spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.custom_w_spin.setValue(initial_out_width)
        crow.addWidget(self.custom_w_spin, 1)

        crow.addWidget(QLabel("x"))

        self.custom_h_spin = QSpinBox(self.custom_res_row_widget)
        self.custom_h_spin.setRange(160, 3840)
        self.custom_h_spin.setSingleStep(2)
        self.custom_h_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.custom_h_spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.custom_h_spin.setValue(initial_out_height)
        crow.addWidget(self.custom_h_spin, 1)

        self.apply_custom_res_btn = QPushButton(self.custom_res_row_widget)
        crow.addWidget(self.apply_custom_res_btn)
        self.custom_res_row_widget.setVisible(False)
        v.addWidget(self.custom_res_row_widget)

        fps_row = QHBoxLayout()
        fps_row.setSpacing(6)
        self._fps_lbl = QLabel(self.vcam_sec)
        fps_row.addWidget(self._fps_lbl)
        self.fps_combo = QComboBox(self.vcam_sec)
        for fps in (240, 120, 90, 60, 30, 24, 15):
            self.fps_combo.addItem(f"{fps} FPS", fps)
        fps_row.addWidget(self.fps_combo, 1)

        self._drv_lbl = QLabel(self.vcam_sec)
        fps_row.addWidget(self._drv_lbl)
        self.backend_combo = QComboBox(self.vcam_sec)
        self.backend_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.backend_combo.setMinimumContentsLength(6)
        self.backend_combo.addItem(tr("out.driver_auto", lang), "auto")
        for code in available_backend_codes:
            self.backend_combo.addItem(backend_label(code, lang), code)
        fps_row.addWidget(self.backend_combo, 1)
        v.addLayout(fps_row)

        self.vcam_mirror_check = QCheckBox(self.vcam_sec)
        v.addWidget(self.vcam_mirror_check)

        self.vcam_btn = QPushButton(self.vcam_sec)
        self.vcam_btn.setObjectName("SuccessBtn")
        self.vcam_btn.setIcon(load_icon("videocam-outline", "#FFFFFF", 16))
        self.vcam_btn.setIconSize(icon_size(16))
        v.addWidget(self.vcam_btn)

        self.vcam_status_lbl = QLabel(self.vcam_sec)
        self.vcam_status_lbl.setObjectName("MutedLabel")
        self.vcam_status_lbl.setWordWrap(True)
        v.addWidget(self.vcam_status_lbl)

        self.vcam_mf_uac_btn: QPushButton | None = None
        if sys.platform == "win32":
            self.vcam_mf_uac_btn = QPushButton(self.vcam_sec)
            self.vcam_mf_uac_btn.setVisible(False)
            v.addWidget(self.vcam_mf_uac_btn)

        root.addWidget(self.vcam_sec)

        # -------------------------------------------------------------- Section 2: OBS Capture
        self.obs_sec = InspectorSection("", icon_name="visibility-outline", top_divider=True, parent=self)
        ov = self.obs_sec.body_layout

        m_row = QHBoxLayout()
        m_row.setSpacing(6)
        self.obs_mode_combo = QComboBox(self.obs_sec)
        self.obs_mode_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.obs_mode_combo.setMinimumContentsLength(10)
        self.obs_mode_combo.addItem("", "cropped_mjpg")
        self.obs_mode_combo.addItem("", "cropped_ts")
        self.obs_mode_combo.addItem("", "raw_ts")
        self.obs_mode_combo.addItem("", "browser_view")
        m_row.addWidget(self.obs_mode_combo, 1)

        self.obs_port_spin = QSpinBox(self.obs_sec)
        self.obs_port_spin.setRange(1024, 65535)
        self.obs_port_spin.setValue(int(initial_obs_port))
        self.obs_port_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.obs_port_spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.obs_port_spin.setFixedWidth(78)
        m_row.addWidget(self.obs_port_spin)
        ov.addLayout(m_row)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.obs_stream_btn = QPushButton(self.obs_sec)
        self.obs_stream_btn.setCheckable(True)
        self.obs_stream_btn.setIcon(load_icon("link", PALETTE["text_primary"], 15))
        self.obs_stream_btn.setIconSize(icon_size(15))

        self.obs_copy_url_btn = QPushButton(self.obs_sec)
        self.obs_copy_url_btn.setIcon(load_icon("content-copy", PALETTE["text_secondary"], 15))
        self.obs_copy_url_btn.setIconSize(icon_size(15))

        self.clean_feed_btn = QPushButton(self.obs_sec)
        self.clean_feed_btn.setCheckable(True)
        self.clean_feed_btn.setIcon(load_icon("visibility-outline", PALETTE["text_secondary"], 15))
        self.clean_feed_btn.setIconSize(icon_size(15))

        btn_row.addWidget(self.obs_stream_btn, 1)
        btn_row.addWidget(self.obs_copy_url_btn)
        btn_row.addWidget(self.clean_feed_btn)
        ov.addLayout(btn_row)

        shm_row = QHBoxLayout()
        shm_row.setSpacing(6)
        self.obs_shm_btn = QPushButton(self.obs_sec)
        self.obs_shm_btn.setCheckable(True)
        self.obs_plugin_btn = QPushButton(self.obs_sec)
        shm_row.addWidget(self.obs_shm_btn, 1)
        shm_row.addWidget(self.obs_plugin_btn)
        ov.addLayout(shm_row)

        self.obs_status_lbl = QLabel(self.obs_sec)
        self.obs_status_lbl.setObjectName("MutedLabel")
        self.obs_status_lbl.setWordWrap(True)
        ov.addWidget(self.obs_status_lbl)

        root.addWidget(self.obs_sec)

        # -------------------------------------------------------------- Section 3: Collapsible Driver Setup
        self.driver_section: CollapsibleSection | None = None
        self.vcam_drv_reg_btn: QPushButton | None = None
        self.vcam_mf_reg_btn: QPushButton | None = None
        if sys.platform == "win32":
            self.driver_section = CollapsibleSection("", expanded=False, top_divider=True, parent=self)
            drv_row = QHBoxLayout()
            drv_row.setSpacing(6)
            self.vcam_drv_reg_btn = QPushButton(self.driver_section)
            drv_row.addWidget(self.vcam_drv_reg_btn, 1)

            if win11_mf_supported:
                self.vcam_mf_reg_btn = QPushButton(self.driver_section)
                drv_row.addWidget(self.vcam_mf_reg_btn, 1)

            self.driver_section.body_layout.addLayout(drv_row)
            root.addWidget(self.driver_section)

        root.addStretch(1)

        self.retranslate_ui(
            lang,
            vcam_running=False,
            obs_http_running=False,
            obs_shm_running=False,
            obs_plugin_installed=obs_plugin_installed,
            native_drv_registered=native_driver_registered,
            mf_drv_registered=mf_driver_registered,
        )

    def retranslate_ui(
        self,
        lang: str,
        *,
        vcam_running: bool,
        obs_http_running: bool,
        obs_shm_running: bool,
        obs_plugin_installed: bool,
        native_drv_registered: bool,
        mf_drv_registered: bool,
    ) -> None:
        self.vcam_sec.set_title(tr("out.sec_vcam", lang))
        self._res_lbl.setText(tr("out.resolution", lang))
        self._custom_lbl.setText(tr("out.custom_label", lang))
        self.apply_custom_res_btn.setText(tr("out.apply", lang))
        self._fps_lbl.setText(tr("out.fps", lang))
        self._drv_lbl.setText(tr("out.driver", lang))

        # Refresh resolution preset labels in place (preserving selection)
        presets = output_presets_for_lang(lang)
        self.res_combo.blockSignals(True)
        for i, (label, _w, _h) in enumerate(presets):
            if i < self.res_combo.count():
                self.res_combo.setItemText(i, label)
        custom_idx = self.res_combo.findData(self._custom_res_tag)
        if custom_idx >= 0:
            self.res_combo.setItemText(custom_idx, tr("out.custom_option", lang))
        self.res_combo.blockSignals(False)

        # Refresh backend combo labels in place
        self.backend_combo.blockSignals(True)
        for i in range(self.backend_combo.count()):
            code = str(self.backend_combo.itemData(i) or "auto")
            if code == "auto":
                self.backend_combo.setItemText(i, tr("out.driver_auto", lang))
            else:
                self.backend_combo.setItemText(i, backend_label(code, lang))
        self.backend_combo.blockSignals(False)

        self.vcam_mirror_check.setText(tr("out.vcam_mirror", lang))
        self.vcam_mirror_check.setToolTip(tr("out.vcam_mirror_tip", lang))
        self.vcam_btn.setText(tr("out.vcam_stop" if vcam_running else "out.vcam_start", lang))
        if not vcam_running:
            self.vcam_status_lbl.setText(tr("out.vcam_idle", lang))
        if self.vcam_mf_uac_btn is not None:
            self.vcam_mf_uac_btn.setText(tr("out.vcam_uac", lang))
            self.vcam_mf_uac_btn.setToolTip(tr("out.vcam_uac_tip", lang))

        self.obs_sec.set_title(tr("out.sec_obs", lang))
        mode_keys = {
            "cropped_mjpg": "out.obs_mode_mjpg",
            "cropped_ts": "out.obs_mode_ts",
            "raw_ts": "out.obs_mode_raw",
            "browser_view": "out.obs_mode_view",
        }
        self.obs_mode_combo.blockSignals(True)
        for i in range(self.obs_mode_combo.count()):
            m = str(self.obs_mode_combo.itemData(i) or "")
            if m in mode_keys:
                self.obs_mode_combo.setItemText(i, tr(mode_keys[m], lang))
        self.obs_mode_combo.blockSignals(False)
        self.obs_mode_combo.setToolTip(tr("out.obs_mode_tip", lang))
        self.obs_port_spin.setToolTip(tr("out.obs_port_tip", lang))

        self.obs_stream_btn.setText(tr("out.obs_stream_stop" if obs_http_running else "out.obs_stream_start", lang))
        self.obs_stream_btn.setToolTip(tr("out.obs_stream_tip", lang))
        self.obs_copy_url_btn.setText(tr("out.obs_copy", lang))
        self.obs_copy_url_btn.setToolTip(tr("out.obs_copy_tip", lang))
        self.clean_feed_btn.setText(tr("out.clean_feed", lang))
        self.clean_feed_btn.setToolTip(tr("out.clean_feed_tip", lang))
        self.obs_shm_btn.setText(tr("out.obs_shm_stop" if obs_shm_running else "out.obs_shm_start", lang))
        self.obs_shm_btn.setToolTip(tr("out.obs_shm_tip", lang))
        self.obs_plugin_btn.setText(
            tr("out.obs_plugin_manage" if obs_plugin_installed else "out.obs_plugin_install", lang)
        )
        self.obs_plugin_btn.setToolTip(tr("out.obs_plugin_tip", lang))
        if not obs_http_running and not obs_shm_running:
            self.obs_status_lbl.setText(tr("out.obs_idle", lang))

        if self.driver_section is not None:
            self.driver_section.set_title(tr("out.sec_drivers", lang), tooltip=tr("out.sec_drivers_tip", lang))
        if self.vcam_drv_reg_btn is not None:
            self.vcam_drv_reg_btn.setText(
                tr("out.drv_remove_classic" if native_drv_registered else "out.drv_install_classic", lang)
            )
            self.vcam_drv_reg_btn.setToolTip(tr("out.drv_classic_tip", lang))
        if self.vcam_mf_reg_btn is not None:
            self.vcam_mf_reg_btn.setText(
                tr("out.drv_remove_mf" if mf_drv_registered else "out.drv_install_mf", lang)
            )
            self.vcam_mf_reg_btn.setToolTip(tr("out.drv_mf_tip", lang))
