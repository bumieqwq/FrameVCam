"""Inspector Tab 1: Virtual Camera Output, OBS Capture, and Collapsible Driver Maintenance."""

from __future__ import annotations

import sys

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from vcam_desktop.ui.icons import icon_size, load_icon
from vcam_desktop.ui.theme import PALETTE
from vcam_desktop.ui.widgets import CollapsibleSection, InspectorSection


class OutputPanel(QWidget):
    """Frameless inspector tab for virtual camera output and OBS capture paths."""

    def __init__(
        self,
        *,
        output_presets: list[tuple[str, int, int]],
        custom_res_tag: str,
        initial_out_width: int,
        initial_out_height: int,
        initial_obs_port: int,
        available_backends: list[tuple[str, str]],
        native_driver_registered: bool,
        win11_mf_supported: bool,
        mf_driver_registered: bool,
        obs_plugin_installed: bool,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # -------------------------------------------------------------- Section 1: Virtual Camera
        vcam_sec = InspectorSection("虚拟摄像头输出", icon_name="videocam-outline", top_divider=False, parent=self)
        v = vcam_sec.body_layout

        res_row = QHBoxLayout()
        res_row.setSpacing(8)
        res_row.addWidget(QLabel("分辨率"))
        self.res_combo = QComboBox(vcam_sec)
        self.res_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.res_combo.setMinimumContentsLength(12)
        for label, w, h in output_presets:
            self.res_combo.addItem(label, (w, h))
        self.res_combo.addItem("自定义分辨率...", custom_res_tag)
        res_row.addWidget(self.res_combo, 1)
        v.addLayout(res_row)

        # Inline Custom W x H Row
        self.custom_res_row_widget = QWidget(vcam_sec)
        crow = QHBoxLayout(self.custom_res_row_widget)
        crow.setContentsMargins(0, 0, 0, 0)
        crow.setSpacing(6)
        crow.addWidget(QLabel("自定义"))

        self.custom_w_spin = QSpinBox(self.custom_res_row_widget)
        self.custom_w_spin.setRange(160, 3840)
        self.custom_w_spin.setSingleStep(2)
        self.custom_w_spin.setValue(initial_out_width)
        crow.addWidget(self.custom_w_spin, 1)

        crow.addWidget(QLabel("x"))

        self.custom_h_spin = QSpinBox(self.custom_res_row_widget)
        self.custom_h_spin.setRange(160, 3840)
        self.custom_h_spin.setSingleStep(2)
        self.custom_h_spin.setValue(initial_out_height)
        crow.addWidget(self.custom_h_spin, 1)

        self.apply_custom_res_btn = QPushButton("应用", self.custom_res_row_widget)
        self.apply_custom_res_btn.setFixedWidth(52)
        crow.addWidget(self.apply_custom_res_btn)
        self.custom_res_row_widget.setVisible(False)
        v.addWidget(self.custom_res_row_widget)

        fps_row = QHBoxLayout()
        fps_row.setSpacing(6)
        fps_row.addWidget(QLabel("帧率"))
        self.fps_combo = QComboBox(vcam_sec)
        for fps in (240, 120, 90, 60, 30, 24, 15):
            self.fps_combo.addItem(f"{fps} FPS", fps)
        fps_row.addWidget(self.fps_combo, 1)

        fps_row.addWidget(QLabel("驱动"))
        self.backend_combo = QComboBox(vcam_sec)
        self.backend_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.backend_combo.setMinimumContentsLength(6)
        self.backend_combo.addItem("自动", "auto")
        for label, code in available_backends:
            self.backend_combo.addItem(label, code)
        fps_row.addWidget(self.backend_combo, 1)
        v.addLayout(fps_row)

        self.vcam_mirror_check = QCheckBox("仅虚拟摄像头输出镜像", vcam_sec)
        self.vcam_mirror_check.setToolTip(
            "仅对虚拟摄像头输出做水平镜像，不影响桌面端预览、纯净窗口与 OBS 捕获；"
            "可用于抵消微信/腾讯会议/Zoom/Windows 相机等本地预览自动镜像"
        )
        v.addWidget(self.vcam_mirror_check)

        self.vcam_btn = QPushButton("开启虚拟摄像头", vcam_sec)
        self.vcam_btn.setObjectName("SuccessBtn")
        self.vcam_btn.setIcon(load_icon("videocam-outline", "#FFFFFF", 16))
        self.vcam_btn.setIconSize(icon_size(16))
        v.addWidget(self.vcam_btn)

        self.vcam_status_lbl = QLabel("未开启输出", vcam_sec)
        self.vcam_status_lbl.setObjectName("MutedLabel")
        self.vcam_status_lbl.setWordWrap(True)
        v.addWidget(self.vcam_status_lbl)

        self.vcam_mf_uac_btn: QPushButton | None = None
        if sys.platform == "win32":
            self.vcam_mf_uac_btn = QPushButton("UAC 预建 MF 纯内存通道 (兜底)", vcam_sec)
            self.vcam_mf_uac_btn.setToolTip(
                "通常在打开系统相机/浏览器时会自动免 UAC 挂载纯内存通道；"
                "若目标环境限制了 FrameServer 创建全局内存，可点击此按钮通过一次性 UAC 预建纯内存通道（0 硬盘写入）"
            )
            self.vcam_mf_uac_btn.setVisible(False)
            v.addWidget(self.vcam_mf_uac_btn)

        root.addWidget(vcam_sec)

        # -------------------------------------------------------------- Section 2: OBS Capture
        obs_sec = InspectorSection("OBS 捕获 (零冲突)", icon_name="visibility-outline", top_divider=True, parent=self)
        ov = obs_sec.body_layout

        m_row = QHBoxLayout()
        m_row.setSpacing(6)
        self.obs_mode_combo = QComboBox(obs_sec)
        self.obs_mode_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.obs_mode_combo.setMinimumContentsLength(10)
        self.obs_mode_combo.addItem("裁剪 MJPEG (媒体/浏览器源)", "cropped_mjpg")
        self.obs_mode_combo.addItem("裁剪 H.264 TS (媒体源)", "cropped_ts")
        self.obs_mode_combo.addItem("原画直通 TS (零损耗高帧率)", "raw_ts")
        self.obs_mode_combo.addItem("网页包装 /view (浏览器源)", "browser_view")
        m_row.addWidget(self.obs_mode_combo, 1)

        self.obs_port_spin = QSpinBox(obs_sec)
        self.obs_port_spin.setRange(1024, 65535)
        self.obs_port_spin.setValue(int(initial_obs_port))
        self.obs_port_spin.setFixedWidth(74)
        self.obs_port_spin.setToolTip("本地 OBS HTTP 拉流服务端口")
        m_row.addWidget(self.obs_port_spin)
        ov.addLayout(m_row)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.obs_stream_btn = QPushButton("后台拉流", obs_sec)
        self.obs_stream_btn.setCheckable(True)
        self.obs_stream_btn.setToolTip("开启本机 HTTP 拉流服务，不弹出额外窗口，直接填入 OBS 媒体源或浏览器源")
        self.obs_stream_btn.setIcon(load_icon("link", PALETTE["text_primary"], 15))
        self.obs_stream_btn.setIconSize(icon_size(15))

        self.obs_copy_url_btn = QPushButton("复制地址", obs_sec)
        self.obs_copy_url_btn.setToolTip("复制当前 OBS 拉流 URL（若服务未启动会自动开启）")
        self.obs_copy_url_btn.setIcon(load_icon("content-copy", PALETTE["text_secondary"], 15))
        self.obs_copy_url_btn.setIconSize(icon_size(15))

        self.clean_feed_btn = QPushButton("纯净窗口", obs_sec)
        self.clean_feed_btn.setCheckable(True)
        self.clean_feed_btn.setToolTip("按需弹出无边框纯画面独立窗口，供 OBS 窗口采集零重编码抓取（默认关闭）")
        self.clean_feed_btn.setIcon(load_icon("visibility-outline", PALETTE["text_secondary"], 15))
        self.clean_feed_btn.setIconSize(icon_size(15))

        btn_row.addWidget(self.obs_stream_btn, 1)
        btn_row.addWidget(self.obs_copy_url_btn)
        btn_row.addWidget(self.clean_feed_btn)
        ov.addLayout(btn_row)

        shm_row = QHBoxLayout()
        shm_row.setSpacing(6)
        self.obs_shm_btn = QPushButton("共享内存直连", obs_sec)
        self.obs_shm_btn.setCheckable(True)
        self.obs_shm_btn.setToolTip(
            "通过无锁三缓冲共享内存直喂 OBS 原生插件（零二次编码、4K60/120fps 延迟 <3ms）"
        )
        self.obs_plugin_btn = QPushButton(
            "管理 OBS 插件" if obs_plugin_installed else "安装 OBS 插件",
            obs_sec,
        )
        self.obs_plugin_btn.setToolTip(
            "打开 OBS 原生共享内存插件安装向导：自动检测 OBS 位置、按需 UAC 提权安装，并提供手动安装指引"
        )
        shm_row.addWidget(self.obs_shm_btn, 1)
        shm_row.addWidget(self.obs_plugin_btn)
        ov.addLayout(shm_row)

        self.obs_status_lbl = QLabel(
            "未开启 · OBS 媒体源取消「本地文件」并设网络缓存 0 MB",
            obs_sec,
        )
        self.obs_status_lbl.setObjectName("MutedLabel")
        self.obs_status_lbl.setWordWrap(True)
        ov.addWidget(self.obs_status_lbl)

        root.addWidget(obs_sec)

        # -------------------------------------------------------------- Section 3: Collapsible Driver Maintenance
        self.driver_section: CollapsibleSection | None = None
        self.vcam_drv_reg_btn: QPushButton | None = None
        self.vcam_mf_reg_btn: QPushButton | None = None
        if sys.platform == "win32":
            self.driver_section = CollapsibleSection("驱动注册与维护", expanded=False, top_divider=True, parent=self)
            drv_row = QHBoxLayout()
            drv_row.setSpacing(6)
            self.vcam_drv_reg_btn = QPushButton(
                "卸载经典驱动" if native_driver_registered else "注册经典驱动",
                self.driver_section,
            )
            self.vcam_drv_reg_btn.setToolTip(
                "注册自带 64+32 位经典 DirectShow 独立驱动（设备名：FrameVCam；免装 OBS、支持 4K60/竖屏，兼容浏览器/微信/会议软件）"
            )
            drv_row.addWidget(self.vcam_drv_reg_btn, 1)

            if win11_mf_supported:
                self.vcam_mf_reg_btn = QPushButton(
                    "卸载 Win11 MF" if mf_driver_registered else "注册 Win11 MF",
                    self.driver_section,
                )
                self.vcam_mf_reg_btn.setToolTip(
                    "注册 Windows 11 原生常驻 Media Foundation 驱动（支持系统相机 UWP / 新版 Teams / 系统设置预览，可与经典驱动共存）"
                )
                drv_row.addWidget(self.vcam_mf_reg_btn, 1)

            self.driver_section.body_layout.addLayout(drv_row)
            drv_hint = QLabel("仅首次安装或切换系统驱动时需要操作，平时可保持收起。", self.driver_section)
            drv_hint.setObjectName("MutedLabel")
            drv_hint.setWordWrap(True)
            self.driver_section.body_layout.addWidget(drv_hint)
            root.addWidget(self.driver_section)

        root.addStretch(1)
