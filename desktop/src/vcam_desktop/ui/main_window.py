"""Main desktop application window orchestrating server, decoder, ROI crop box, phone sync, and virtual camera."""

from __future__ import annotations

import logging
import math
import threading
import time

import numpy as np
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from vcam_desktop.config import AppConfig, load_config, save_config
from vcam_desktop.media import (
    CropRect,
    LatestFrameBuffer,
    TransformConfig,
    VirtualCamOutput,
    apply_transform,
    create_decoder,
    detect_available_backends,
)
from vcam_desktop.media.pipeline import orient_frame
from vcam_desktop.media.test_source import SyntheticH264Streamer
from vcam_desktop.net import ClientCallbacks, NetworkInterface, VcamTcpServer, get_network_interfaces
from vcam_desktop.protocol import ControlCommand, DeviceCapabilities, HelloMessage, StatusMessage
from vcam_desktop.ui.crop_canvas import CropCanvas
from vcam_desktop.ui.icons import icon_size, load_icon
from vcam_desktop.ui.qr_dialog import QrConnectDialog
from vcam_desktop.ui.theme import DARK_STYLESHEET

logger = logging.getLogger(__name__)

OUTPUT_PRESETS: list[tuple[str, int, int]] = [
    ("1280 x 720 (720p 推荐)", 1280, 720),
    ("1920 x 1080 (1080p)", 1920, 1080),
    ("960 x 540 (省流)", 960, 540),
    ("640 x 480 (4:3)", 640, 480),
]

ZOOM_SLIDER_MAX = 1000


def _format_res_label(w: int, h: int) -> str:
    long_edge = max(w, h)
    if long_edge >= 3800:
        tag = "4K"
    elif long_edge >= 2500:
        tag = "2K"
    elif long_edge >= 1900:
        tag = "1080p"
    elif long_edge >= 1200:
        tag = "720p"
    else:
        tag = "480p"
    return f"{tag} ({w}x{h})"


def _zoom_to_slider(ratio: float, z_min: float, z_max: float) -> int:
    if z_max <= z_min + 1e-4:
        return 0
    clamped = max(z_min, min(z_max, ratio))
    pos = math.log(clamped / z_min) / math.log(z_max / z_min)
    return max(0, min(ZOOM_SLIDER_MAX, int(round(pos * ZOOM_SLIDER_MAX))))


def _slider_to_zoom(pos: int, z_min: float, z_max: float) -> float:
    if z_max <= z_min + 1e-4:
        return z_min
    t = max(0.0, min(1.0, pos / float(ZOOM_SLIDER_MAX)))
    return round(z_min * ((z_max / z_min) ** t), 2)


class MainWindow(QMainWindow):
    """VCam Desktop primary window (Windows & macOS 12.7 x86_64)."""

    sig_client_connected = Signal(str)
    sig_client_disconnected = Signal(str)
    sig_hello = Signal(object)
    sig_status = Signal(object)
    sig_error = Signal(str)

    def __init__(self, config: AppConfig | None = None) -> None:
        super().__init__()
        self._cfg = config or load_config()

        self.setWindowTitle("VCam Desktop - 无线虚拟摄像头")
        self.setWindowIcon(load_icon("videocam-outline", "#38BDF8", 24))
        self.resize(1220, 780)
        self.setStyleSheet(DARK_STYLESHEET)

        # Runtime state
        self._interfaces: list[NetworkInterface] = []
        self._frame_buf = LatestFrameBuffer()
        self._transform_lock = threading.Lock()
        self._transform = TransformConfig(
            crop=CropRect(
                self._cfg.crop_x,
                self._cfg.crop_y,
                self._cfg.crop_w,
                self._cfg.crop_h,
            ).clamped(),
            rotation_deg=self._cfg.rotation_deg,
            mirror_h=self._cfg.mirror_h,
            fit_mode="stretch" if self._cfg.fit_mode == "stretch" else "letterbox",
            out_width=self._cfg.out_width,
            out_height=self._cfg.out_height,
        )

        self._decoder = create_decoder()
        self._server = VcamTcpServer(
            host="0.0.0.0",
            port=self._cfg.port,
            callbacks=ClientCallbacks(
                on_connected=self.sig_client_connected.emit,
                on_disconnected=self.sig_client_disconnected.emit,
                on_hello=self.sig_hello.emit,
                on_video_config=self._on_video_config,
                on_video_frame=self._on_video_frame,
                on_status=self.sig_status.emit,
                on_error=self.sig_error.emit,
            ),
        )
        self._vcam = VirtualCamOutput()
        self._vcam_running = False
        self._vcam_thread: threading.Thread | None = None
        self._synthetic: SyntheticH264Streamer | None = None

        self._torch_enabled = False
        self._connected_device = ""
        self._source_res_text = "-"
        self._last_source_size: tuple[int, int] = (0, 0)
        self._remote_rot_mode: str = "auto"
        self._remote_rot_deg: int = 0
        self._remote_zoom_min: float = 1.0
        self._remote_zoom_max: float = 4.0
        self._remote_zoom_val: float = 1.0
        self._pending_zoom_send: float | None = None
        self._dragging_zoom_slider = False
        self._syncing_remote_ui = False
        self._remote_edit_guard_until: dict[str, float] = {}

        self._rx_frame_count = 0
        self._rx_fps = 0.0
        self._last_fps_ts = time.monotonic()
        self._last_rendered_seq = -1

        self._build_ui()
        self._bind_signals()
        self._refresh_ips()
        self._apply_config_to_controls()

        self._zoom_throttle_timer = QTimer(self)
        self._zoom_throttle_timer.setInterval(75)
        self._zoom_throttle_timer.setSingleShot(True)
        self._zoom_throttle_timer.timeout.connect(self._flush_pending_zoom)

        self._ui_timer = QTimer(self)
        self._ui_timer.timeout.connect(self._on_ui_tick)
        self._update_preview_timer_interval()
        self._ui_timer.start()

    # ------------------------------------------------------------------ UI Construction
    def _build_ui(self) -> None:
        root = QWidget(self)
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Top Bar
        top_bar = QWidget()
        top_bar.setObjectName("TopBar")
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(14, 10, 14, 10)
        top_layout.setSpacing(10)

        self._wifi_icon_label = QLabel()
        self._wifi_icon_label.setPixmap(load_icon("wifi-off", "#94A3B8", 20).pixmap(20, 20))
        top_layout.addWidget(self._wifi_icon_label)

        top_layout.addWidget(QLabel("本机网卡:"))
        self._ip_combo = QComboBox()
        self._ip_combo.setMinimumWidth(235)
        self._ip_combo.setMaximumWidth(320)
        top_layout.addWidget(self._ip_combo)

        self._refresh_ip_btn = QPushButton()
        self._refresh_ip_btn.setToolTip("刷新本机网卡与 IP 列表")
        self._refresh_ip_btn.setIcon(load_icon("refresh", "#E2E8F0", 18))
        self._refresh_ip_btn.setIconSize(icon_size(18))
        self._refresh_ip_btn.setFixedWidth(36)
        top_layout.addWidget(self._refresh_ip_btn)

        top_layout.addWidget(QLabel("端口:"))
        self._port_spin = QSpinBox()
        self._port_spin.setRange(1024, 65535)
        self._port_spin.setValue(self._cfg.port)
        self._port_spin.setFixedWidth(82)
        top_layout.addWidget(self._port_spin)

        self._copy_btn = QPushButton("复制地址")
        self._copy_btn.setIcon(load_icon("content-copy", "#E2E8F0", 17))
        self._copy_btn.setIconSize(icon_size(17))
        top_layout.addWidget(self._copy_btn)

        self._qr_btn = QPushButton("扫码连接")
        self._qr_btn.setIcon(load_icon("qr-code-2", "#E2E8F0", 18))
        self._qr_btn.setIconSize(icon_size(18))
        top_layout.addWidget(self._qr_btn)

        top_layout.addStretch(1)

        self._conn_badge = QLabel("服务未启动")
        self._conn_badge.setObjectName("StatusBadgeIdle")
        top_layout.addWidget(self._conn_badge)

        # Color-coded link latency & loss metrics (units only, color encodes health)
        self._rtt_badge = QLabel("--ms")
        self._rtt_badge.setToolTip("无线链路往返延迟 (RTT)")
        self._rtt_badge.setStyleSheet("color: #64748B; font-weight: 700; font-family: Consolas, monospace;")
        top_layout.addWidget(self._rtt_badge)

        self._loss_badge = QLabel("--%")
        self._loss_badge.setToolTip("推流丢包/丢帧率")
        self._loss_badge.setStyleSheet("color: #64748B; font-weight: 700; font-family: Consolas, monospace;")
        top_layout.addWidget(self._loss_badge)

        self._server_btn = QPushButton("启动监听")
        self._server_btn.setObjectName("PrimaryBtn")
        self._server_btn.setIcon(load_icon("play-arrow", "#FFFFFF", 18))
        self._server_btn.setIconSize(icon_size(18))
        top_layout.addWidget(self._server_btn)

        outer.addWidget(top_bar)

        # Center Body
        body = QHBoxLayout()
        body.setContentsMargins(12, 12, 12, 12)
        body.setSpacing(12)

        # Left Canvas Area
        canvas_col = QVBoxLayout()
        canvas_col.setSpacing(8)

        mode_row = QHBoxLayout()
        self._edit_mode_btn = QPushButton("裁剪框编辑视图")
        self._edit_mode_btn.setCheckable(True)
        self._edit_mode_btn.setChecked(True)
        self._edit_mode_btn.setIcon(load_icon("crop", "#E2E8F0", 17))
        self._edit_mode_btn.setIconSize(icon_size(17))

        self._out_mode_btn = QPushButton("虚拟摄像头输出预览")
        self._out_mode_btn.setCheckable(True)
        self._out_mode_btn.setIcon(load_icon("visibility-outline", "#E2E8F0", 17))
        self._out_mode_btn.setIconSize(icon_size(17))

        mode_row.addWidget(self._edit_mode_btn)
        mode_row.addWidget(self._out_mode_btn)
        mode_row.addStretch(1)
        canvas_col.addLayout(mode_row)

        self._canvas = CropCanvas(self)
        self._canvas.set_output_target_size(self._cfg.out_width, self._cfg.out_height)
        canvas_col.addWidget(self._canvas, stretch=1)
        body.addLayout(canvas_col, stretch=1)

        # Right Control Sidebar
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFixedWidth(366)
        sidebar = QWidget()
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(0, 0, 6, 0)
        side_layout.setSpacing(10)

        side_layout.addWidget(self._build_vcam_card())
        side_layout.addWidget(self._build_remote_card())
        side_layout.addWidget(self._build_crop_card())
        side_layout.addWidget(self._build_debug_card())
        side_layout.addStretch(1)

        scroll.setWidget(sidebar)
        body.addWidget(scroll)
        outer.addLayout(body, stretch=1)

        # Status Bar
        self._status_left = QLabel("就绪 | 方案一 TCP + H.264")
        self._status_right = QLabel("来源: - | FPS: 0.0")
        self.statusBar().addWidget(self._status_left, 1)
        self.statusBar().addPermanentWidget(self._status_right)

    def _make_card(self, title: str, icon_name: str) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("Card")
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 12, 12, 12)
        v.setSpacing(9)

        header = QHBoxLayout()
        ic = QLabel()
        ic.setPixmap(load_icon(icon_name, "#94A3B8", 16).pixmap(16, 16))
        lbl = QLabel(title)
        lbl.setObjectName("CardTitle")
        header.addWidget(ic)
        header.addWidget(lbl)
        header.addStretch(1)
        v.addLayout(header)
        return card, v

    def _build_vcam_card(self) -> QFrame:
        card, v = self._make_card("虚拟摄像头输出", "videocam-outline")

        res_row = QHBoxLayout()
        res_row.addWidget(QLabel("输出分辨率"))
        self._res_combo = QComboBox()
        for label, w, h in OUTPUT_PRESETS:
            self._res_combo.addItem(label, (w, h))
        res_row.addWidget(self._res_combo, 1)
        v.addLayout(res_row)

        fps_row = QHBoxLayout()
        fps_row.addWidget(QLabel("输出帧率"))
        self._fps_combo = QComboBox()
        for fps in (60, 30, 24, 15):
            self._fps_combo.addItem(f"{fps} FPS", fps)
        fps_row.addWidget(self._fps_combo, 1)

        fps_row.addWidget(QLabel("驱动"))
        self._backend_combo = QComboBox()
        self._backend_combo.addItem("自动", "auto")
        for b in detect_available_backends():
            self._backend_combo.addItem(b, b)
        fps_row.addWidget(self._backend_combo, 1)
        v.addLayout(fps_row)

        self._vcam_btn = QPushButton("开启虚拟摄像头")
        self._vcam_btn.setObjectName("SuccessBtn")
        self._vcam_btn.setIcon(load_icon("videocam-outline", "#FFFFFF", 18))
        self._vcam_btn.setIconSize(icon_size(18))
        v.addWidget(self._vcam_btn)

        self._vcam_status_lbl = QLabel("未开启输出")
        self._vcam_status_lbl.setObjectName("MutedLabel")
        self._vcam_status_lbl.setWordWrap(True)
        v.addWidget(self._vcam_status_lbl)
        return card

    def _build_remote_card(self) -> QFrame:
        card, v = self._make_card("手机采集联动控制 (双向实时同步)", "tune")

        r1 = QHBoxLayout()
        r1.addWidget(QLabel("手机分辨率"))
        self._remote_res_combo = QComboBox()
        r1.addWidget(self._remote_res_combo, 1)
        v.addLayout(r1)

        r2 = QHBoxLayout()
        r2.addWidget(QLabel("帧率"))
        self._remote_fps_combo = QComboBox()
        r2.addWidget(self._remote_fps_combo, 1)

        r2.addWidget(QLabel("码率"))
        self._remote_br_combo = QComboBox()
        r2.addWidget(self._remote_br_combo, 1)
        v.addLayout(r2)

        r3 = QHBoxLayout()
        self._remote_rot_mode_btn = QPushButton("方向: 自动挡")
        self._remote_rot_mode_btn.setCheckable(True)
        self._remote_rot_mode_btn.setChecked(True)
        self._remote_rot_mode_btn.setIcon(load_icon("screen-rotation", "#FFFFFF", 16))
        self._remote_rot_mode_btn.setIconSize(icon_size(16))

        self._remote_rot_step_btn = QPushButton("当前 0°")
        self._remote_rot_step_btn.setToolTip("手动挡下切换手机输出旋转角 (0/90/180/270°)")
        self._remote_rot_step_btn.setIcon(load_icon("rotate-right", "#E2E8F0", 16))
        self._remote_rot_step_btn.setIconSize(icon_size(16))

        r3.addWidget(self._remote_rot_mode_btn, 1)
        r3.addWidget(self._remote_rot_step_btn)
        v.addLayout(r3)

        # Continuous logarithmic zoom slider + readout + quick preset buttons
        z_hdr = QHBoxLayout()
        z_hdr.addWidget(QLabel("连续变焦"))
        z_hdr.addStretch(1)
        self._remote_zoom_lbl = QLabel("1.0x")
        self._remote_zoom_lbl.setStyleSheet("color: #38BDF8; font-weight: 600;")
        z_hdr.addWidget(self._remote_zoom_lbl)
        v.addLayout(z_hdr)

        self._remote_zoom_slider = QSlider(Qt.Orientation.Horizontal)
        self._remote_zoom_slider.setRange(0, ZOOM_SLIDER_MAX)
        self._remote_zoom_slider.setValue(0)
        v.addWidget(self._remote_zoom_slider)

        self._zoom_preset_row = QHBoxLayout()
        self._zoom_preset_row.setSpacing(6)
        self._zoom_preset_buttons: list[QPushButton] = []
        v.addLayout(self._zoom_preset_row)

        row = QHBoxLayout()
        self._switch_cam_btn = QPushButton("切镜头")
        self._switch_cam_btn.setIcon(load_icon("cameraswitch-outline", "#E2E8F0", 17))
        self._switch_cam_btn.setIconSize(icon_size(17))

        self._torch_btn = QPushButton("补光灯")
        self._torch_btn.setCheckable(True)
        self._torch_btn.setIcon(load_icon("flash-off", "#E2E8F0", 17))
        self._torch_btn.setIconSize(icon_size(17))

        self._keyframe_btn = QPushButton("关键帧")
        self._keyframe_btn.setToolTip("花屏时请求手机立即发送关键帧")
        self._keyframe_btn.setIcon(load_icon("refresh", "#E2E8F0", 17))
        self._keyframe_btn.setIconSize(icon_size(17))

        row.addWidget(self._switch_cam_btn)
        row.addWidget(self._torch_btn)
        row.addWidget(self._keyframe_btn)
        v.addLayout(row)

        self._remote_info_lbl = QLabel("连接手机后自动识别该镜头支持的分辨率、帧率与连续变焦范围")
        self._remote_info_lbl.setObjectName("MutedLabel")
        self._remote_info_lbl.setWordWrap(True)
        v.addWidget(self._remote_info_lbl)

        self._set_remote_controls_enabled(False)
        return card

    def _build_crop_card(self) -> QFrame:
        card, v = self._make_card("裁剪框与本地画面微调", "crop")

        aspect_row = QHBoxLayout()
        aspect_row.addWidget(QLabel("选框比例"))
        self._aspect_combo = QComboBox()
        self._aspect_combo.addItem("锁定 16:9", "16:9")
        self._aspect_combo.addItem("锁定 4:3", "4:3")
        self._aspect_combo.addItem("锁定 1:1", "1:1")
        self._aspect_combo.addItem("自由比例", "free")
        aspect_row.addWidget(self._aspect_combo, 1)
        v.addLayout(aspect_row)

        fit_row = QHBoxLayout()
        fit_row.addWidget(QLabel("适配方式"))
        self._fit_combo = QComboBox()
        self._fit_combo.addItem("等比补黑边 (不变形)", "letterbox")
        self._fit_combo.addItem("拉伸填满输出", "stretch")
        fit_row.addWidget(self._fit_combo, 1)
        v.addLayout(fit_row)

        act_row1 = QHBoxLayout()
        self._reset_crop_btn = QPushButton("重置全屏")
        self._reset_crop_btn.setIcon(load_icon("restart-alt", "#E2E8F0", 17))
        self._reset_crop_btn.setIconSize(icon_size(17))

        self._center_crop_btn = QPushButton("居中选框")
        self._center_crop_btn.setIcon(load_icon("center-focus-strong-outline", "#E2E8F0", 17))
        self._center_crop_btn.setIconSize(icon_size(17))
        act_row1.addWidget(self._reset_crop_btn)
        act_row1.addWidget(self._center_crop_btn)
        v.addLayout(act_row1)

        act_row2 = QHBoxLayout()
        self._rotate_btn = QPushButton("本地旋转 90°")
        self._rotate_btn.setIcon(load_icon("rotate-right", "#E2E8F0", 17))
        self._rotate_btn.setIconSize(icon_size(17))

        self._mirror_btn = QPushButton("水平镜像")
        self._mirror_btn.setCheckable(True)
        self._mirror_btn.setIcon(load_icon("flip", "#E2E8F0", 17))
        self._mirror_btn.setIconSize(icon_size(17))
        act_row2.addWidget(self._rotate_btn)
        act_row2.addWidget(self._mirror_btn)
        v.addLayout(act_row2)

        self._eco_check = QCheckBox("省电预览 20fps (推荐老 Mac)")
        v.addWidget(self._eco_check)
        return card

    def _build_debug_card(self) -> QFrame:
        card, v = self._make_card("本地自测工具", "settings-outline")
        self._sim_btn = QPushButton("启动本地模拟 H.264 推流")
        self._sim_btn.setIcon(load_icon("play-arrow", "#E2E8F0", 17))
        self._sim_btn.setIconSize(icon_size(17))
        v.addWidget(self._sim_btn)

        tip = QLabel("无需手机即可测试 TCP+H.264 解码、规格/变焦双向联动、选框裁剪与虚拟摄像头输出。")
        tip.setObjectName("MutedLabel")
        tip.setWordWrap(True)
        v.addWidget(tip)
        return card

    # ------------------------------------------------------------------ Signals & Config
    def _bind_signals(self) -> None:
        self._ip_combo.currentIndexChanged.connect(self._on_ip_combo_changed)
        self._refresh_ip_btn.clicked.connect(self._refresh_ips)
        self._copy_btn.clicked.connect(self._copy_endpoint)
        self._qr_btn.clicked.connect(self._open_qr_dialog)
        self._server_btn.clicked.connect(self._toggle_server)

        self._edit_mode_btn.clicked.connect(lambda: self._set_view_mode(False))
        self._out_mode_btn.clicked.connect(lambda: self._set_view_mode(True))

        self._canvas.crop_changed.connect(self._on_crop_changed)
        self._aspect_combo.currentIndexChanged.connect(self._on_aspect_changed)
        self._fit_combo.currentIndexChanged.connect(self._on_fit_changed)
        self._reset_crop_btn.clicked.connect(self._canvas.reset_crop)
        self._center_crop_btn.clicked.connect(self._canvas.center_crop)
        self._rotate_btn.clicked.connect(self._on_rotate_clicked)
        self._mirror_btn.toggled.connect(self._on_mirror_toggled)
        self._eco_check.toggled.connect(self._on_eco_toggled)

        self._res_combo.currentIndexChanged.connect(self._on_output_preset_changed)
        self._vcam_btn.clicked.connect(self._toggle_vcam)

        # Remote phone sync controls
        self._remote_res_combo.currentIndexChanged.connect(self._on_remote_stream_config_changed)
        self._remote_fps_combo.currentIndexChanged.connect(self._on_remote_stream_config_changed)
        self._remote_br_combo.currentIndexChanged.connect(self._on_remote_stream_config_changed)
        self._remote_rot_mode_btn.clicked.connect(self._on_remote_rot_mode_toggled)
        self._remote_rot_step_btn.clicked.connect(self._on_remote_rot_step_clicked)

        self._remote_zoom_slider.sliderPressed.connect(self._on_zoom_slider_pressed)
        self._remote_zoom_slider.sliderReleased.connect(self._on_zoom_slider_released)
        self._remote_zoom_slider.valueChanged.connect(self._on_zoom_slider_changed)

        self._switch_cam_btn.clicked.connect(
            lambda: self._server.send_control(ControlCommand.switch_camera())
        )
        self._torch_btn.toggled.connect(self._on_torch_toggled)
        self._keyframe_btn.clicked.connect(
            lambda: self._server.send_control(ControlCommand.request_keyframe())
        )
        self._sim_btn.clicked.connect(self._toggle_synthetic_stream)

        self.sig_client_connected.connect(self._on_client_connected)
        self.sig_client_disconnected.connect(self._on_client_disconnected)
        self.sig_hello.connect(self._on_hello)
        self.sig_status.connect(self._on_status)
        self.sig_error.connect(self._on_error)

    def _apply_config_to_controls(self) -> None:
        idx = self._aspect_combo.findData(self._cfg.aspect_mode)
        if idx >= 0:
            self._aspect_combo.setCurrentIndex(idx)
        idx = self._fit_combo.findData(self._cfg.fit_mode)
        if idx >= 0:
            self._fit_combo.setCurrentIndex(idx)
        for i in range(self._res_combo.count()):
            if self._res_combo.itemData(i) == (self._cfg.out_width, self._cfg.out_height):
                self._res_combo.setCurrentIndex(i)
                break
        idx = self._fps_combo.findData(self._cfg.out_fps)
        if idx >= 0:
            self._fps_combo.setCurrentIndex(idx)
        idx = self._backend_combo.findData(self._cfg.preferred_backend)
        if idx >= 0:
            self._backend_combo.setCurrentIndex(idx)

        self._mirror_btn.setChecked(self._cfg.mirror_h)
        self._eco_check.setChecked(self._cfg.eco_preview_fps)
        self._canvas.set_aspect_mode(self._cfg.aspect_mode, adjust_now=False)
        self._canvas.set_crop_rect(self._transform.crop, emit_signal=False)

    def _selected_ip(self) -> str:
        ip = self._ip_combo.currentData()
        if ip:
            return str(ip)
        return self._interfaces[0].ip if self._interfaces else "127.0.0.1"

    def _select_ip(self, target_ip: str) -> None:
        for i in range(self._ip_combo.count()):
            if self._ip_combo.itemData(i) == target_ip:
                self._ip_combo.setCurrentIndex(i)
                self._cfg.last_host = target_ip
                return

    def _on_ip_combo_changed(self) -> None:
        ip = self._ip_combo.currentData()
        if ip:
            self._cfg.last_host = str(ip)

    def _refresh_ips(self) -> None:
        preferred = self._ip_combo.currentData() or self._cfg.last_host
        self._interfaces = get_network_interfaces()
        self._ip_combo.blockSignals(True)
        self._ip_combo.clear()
        for iface in self._interfaces:
            self._ip_combo.addItem(iface.display_label, iface.ip)
        if preferred:
            for i in range(self._ip_combo.count()):
                if self._ip_combo.itemData(i) == preferred:
                    self._ip_combo.setCurrentIndex(i)
                    break
        self._ip_combo.blockSignals(False)
        if self._ip_combo.currentData():
            self._cfg.last_host = str(self._ip_combo.currentData())

    def _copy_endpoint(self) -> None:
        endpoint = f"{self._selected_ip()}:{self._port_spin.value()}"
        QGuiApplication.clipboard().setText(endpoint)
        self._status_left.setText(f"已复制连接地址: {endpoint}")

    def _open_qr_dialog(self) -> None:
        if not self._server.is_running:
            self._toggle_server()
        self._refresh_ips()
        dlg = QrConnectDialog(
            host=self._selected_ip(),
            port=self._port_spin.value(),
            parent=self,
            interfaces=self._interfaces,
        )
        dlg.host_selected.connect(self._select_ip)
        dlg.exec()

    def _set_view_mode(self, output_only: bool) -> None:
        self._edit_mode_btn.setChecked(not output_only)
        self._out_mode_btn.setChecked(output_only)
        self._canvas.set_preview_output_only(output_only)
        self._last_rendered_seq = -1

    def _set_remote_controls_enabled(self, enabled: bool) -> None:
        for w in (
            self._remote_res_combo,
            self._remote_fps_combo,
            self._remote_br_combo,
            self._remote_rot_mode_btn,
            self._remote_rot_step_btn,
            self._remote_zoom_slider,
            self._switch_cam_btn,
            self._torch_btn,
            self._keyframe_btn,
        ):
            w.setEnabled(enabled)
        for btn in self._zoom_preset_buttons:
            btn.setEnabled(enabled)

    # ------------------------------------------------------------------ Server & Decoder
    def _toggle_server(self) -> None:
        if self._server.is_running:
            self._stop_synthetic_stream()
            self._server.stop()
            self._frame_buf.clear()
            self._canvas.set_frame(None)
            self._server_btn.setText("启动监听")
            self._server_btn.setObjectName("PrimaryBtn")
            self._server_btn.setIcon(load_icon("play-arrow", "#FFFFFF", 18))
            self._wifi_icon_label.setPixmap(load_icon("wifi-off", "#94A3B8", 20).pixmap(20, 20))
            self._conn_badge.setText("服务未启动")
            self._conn_badge.setObjectName("StatusBadgeIdle")
            self._port_spin.setEnabled(True)
            self._set_remote_controls_enabled(False)
            self._reset_link_metrics_ui()
            self._repolish(self._server_btn, self._conn_badge)
            self._status_left.setText("监听服务已停止")
            return

        port = int(self._port_spin.value())
        try:
            bound = self._server.start(port=port)
        except OSError as exc:
            QMessageBox.critical(self, "端口监听失败", f"无法监听端口 {port}：\n{exc}")
            return

        self._cfg.port = bound
        self._server_btn.setText("停止监听")
        self._server_btn.setObjectName("DangerBtn")
        self._server_btn.setIcon(load_icon("stop", "#FFFFFF", 18))
        self._wifi_icon_label.setPixmap(load_icon("wifi", "#38BDF8", 20).pixmap(20, 20))
        self._conn_badge.setText(f"等待连接 :{bound}")
        self._conn_badge.setObjectName("StatusBadgeWarn")
        self._port_spin.setEnabled(False)
        self._repolish(self._server_btn, self._conn_badge)
        self._status_left.setText(f"正在监听 {self._selected_ip()}:{bound}")

    def _on_video_config(self, sps_pps: bytes) -> None:
        self._decoder.configure(sps_pps)

    def _on_video_frame(self, data: bytes, rotation_deg: int, is_keyframe: bool) -> None:
        rgb = self._decoder.decode(data)
        if rgb is not None:
            self._frame_buf.put(rgb, stream_rotation=rotation_deg)
            self._rx_frame_count += 1

    def _on_client_connected(self, peer: str) -> None:
        self._decoder.reset()
        self._frame_buf.clear()
        self._last_source_size = (0, 0)
        self._connected_device = peer
        self._wifi_icon_label.setPixmap(load_icon("wifi", "#22C55E", 20).pixmap(20, 20))
        self._conn_badge.setText(f"已连接 {peer}")
        self._conn_badge.setObjectName("StatusBadgeOk")
        self._repolish(self._conn_badge)
        self._set_remote_controls_enabled(True)
        self._status_left.setText(f"手机已接入: {peer}")

    def _on_client_disconnected(self, peer: str) -> None:
        self._frame_buf.clear()
        self._canvas.set_frame(None)
        self._connected_device = ""
        self._source_res_text = "-"
        self._last_source_size = (0, 0)
        self._set_remote_controls_enabled(False)
        self._reset_link_metrics_ui()
        self._remote_info_lbl.setText("连接手机后自动识别该镜头支持的分辨率、帧率与连续变焦范围")
        if self._server.is_running:
            self._wifi_icon_label.setPixmap(load_icon("wifi", "#38BDF8", 20).pixmap(20, 20))
            self._conn_badge.setText(f"等待连接 :{self._server.bound_port}")
            self._conn_badge.setObjectName("StatusBadgeWarn")
            self._repolish(self._conn_badge)
            self._status_left.setText(f"客户端已断开: {peer}，等待重连")

    def _on_hello(self, msg: HelloMessage) -> None:
        self._remote_edit_guard_until.pop("stream_config", None)
        new_size = (msg.width, msg.height)
        if self._last_source_size != (0, 0) and self._last_source_size != new_size:
            self._decoder.reset()
        self._last_source_size = new_size

        self._connected_device = msg.device
        self._source_res_text = f"{msg.width}x{msg.height}"
        self._populate_remote_capabilities(msg)
        self._status_left.setText(
            f"已连接: {msg.device} ({msg.width}x{msg.height} @ {msg.fps}fps {msg.bitrate_kbps // 1000}M)"
        )

    def _select_combo_value(self, combo: QComboBox, target) -> None:
        for i in range(combo.count()):
            if combo.itemData(i) == target:
                combo.setCurrentIndex(i)
                return

    def _rebuild_zoom_preset_buttons(self, presets: list[float]) -> None:
        while self._zoom_preset_row.count():
            item = self._zoom_preset_row.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._zoom_preset_buttons.clear()

        for z in presets:
            btn = QPushButton(f"{z:g}x")
            btn.setFixedHeight(26)
            btn.setEnabled(bool(self._connected_device))
            btn.clicked.connect(lambda _checked=False, val=float(z): self._apply_quick_zoom(val))
            self._zoom_preset_row.addWidget(btn)
            self._zoom_preset_buttons.append(btn)

    def _populate_remote_capabilities(self, msg: HelloMessage) -> None:
        caps = msg.capabilities or DeviceCapabilities(
            resolutions=[(msg.width, msg.height)],
            fps=[msg.fps],
            bitrates_kbps=[max(2000, msg.bitrate_kbps)],
        )

        self._syncing_remote_ui = True
        try:
            self._remote_res_combo.clear()
            res_list = list(caps.resolutions)
            if (msg.width, msg.height) not in res_list:
                res_list.append((msg.width, msg.height))
            for w, h in res_list:
                self._remote_res_combo.addItem(_format_res_label(w, h), (w, h))
            self._select_combo_value(self._remote_res_combo, (msg.width, msg.height))

            self._remote_fps_combo.clear()
            fps_list = list(caps.fps)
            if msg.fps not in fps_list:
                fps_list.append(msg.fps)
                fps_list.sort()
            for fps in fps_list:
                self._remote_fps_combo.addItem(f"{fps} FPS", fps)
            self._select_combo_value(self._remote_fps_combo, msg.fps)

            self._remote_br_combo.clear()
            br_list = list(caps.bitrates_kbps)
            if msg.bitrate_kbps not in br_list:
                br_list.append(msg.bitrate_kbps)
                br_list.sort()
            for br in br_list:
                label = f"{br / 1000:.1f}M" if br % 1000 else f"{br // 1000}M"
                self._remote_br_combo.addItem(label, br)
            self._select_combo_value(self._remote_br_combo, msg.bitrate_kbps)

            self._remote_zoom_min = max(0.3, float(caps.zoom_min))
            self._remote_zoom_max = max(self._remote_zoom_min, float(caps.zoom_max))
            self._rebuild_zoom_preset_buttons(caps.zoom_presets)
            self._sync_zoom_ui(msg.zoom)

            self._update_remote_rot_ui(msg.rotation_mode, msg.rotation)

            self._torch_btn.setEnabled(caps.has_flash)
            self._torch_btn.setChecked(msg.torch)
            self._torch_btn.setIcon(
                load_icon("flash-on" if msg.torch else "flash-off", "#FFFFFF" if msg.torch else "#E2E8F0", 17)
            )

            lens_label = "后置摄像头" if msg.facing == "back" else "前置摄像头"
            self._remote_info_lbl.setText(
                f"当前镜头: {lens_label} | 连续变焦 {self._remote_zoom_min:g}x~{self._remote_zoom_max:g}x"
            )
        finally:
            self._syncing_remote_ui = False

    def _sync_zoom_ui(self, zoom_ratio: float) -> None:
        self._remote_zoom_val = max(self._remote_zoom_min, min(self._remote_zoom_max, float(zoom_ratio)))
        self._remote_zoom_lbl.setText(f"{self._remote_zoom_val:.1f}x")
        if not self._dragging_zoom_slider:
            pos = _zoom_to_slider(self._remote_zoom_val, self._remote_zoom_min, self._remote_zoom_max)
            self._remote_zoom_slider.setValue(pos)

    def _update_remote_rot_ui(self, mode: str, deg: int) -> None:
        self._remote_rot_mode = "manual" if mode == "manual" else "auto"
        self._remote_rot_deg = deg % 360
        is_auto = self._remote_rot_mode == "auto"
        self._remote_rot_mode_btn.setChecked(is_auto)
        if is_auto:
            self._remote_rot_mode_btn.setText("方向: 自动挡")
            self._remote_rot_mode_btn.setIcon(load_icon("screen-rotation", "#FFFFFF", 16))
            self._remote_rot_step_btn.setText(f"当前 {self._remote_rot_deg}°")
            self._remote_rot_step_btn.setEnabled(False)
        else:
            self._remote_rot_mode_btn.setText("方向: 手动挡")
            self._remote_rot_mode_btn.setIcon(load_icon("screen-lock-rotation", "#E2E8F0", 16))
            self._remote_rot_step_btn.setText(f"手动 {self._remote_rot_deg}°")
            self._remote_rot_step_btn.setEnabled(bool(self._connected_device))

    def _mark_remote_edit(self, key: str, duration: float = 0.85) -> None:
        self._remote_edit_guard_until[key] = time.monotonic() + duration

    def _is_remote_guarded(self, key: str) -> bool:
        return time.monotonic() < self._remote_edit_guard_until.get(key, 0.0)

    def _reset_link_metrics_ui(self) -> None:
        self._rtt_badge.setText("--ms")
        self._rtt_badge.setStyleSheet("color: #64748B; font-weight: 700; font-family: Consolas, monospace;")
        self._loss_badge.setText("--%")
        self._loss_badge.setStyleSheet("color: #64748B; font-weight: 700; font-family: Consolas, monospace;")

    def _update_link_metrics_ui(self, rtt_ms: int, loss_pct: float) -> None:
        if rtt_ms >= 0:
            if rtt_ms < 40:
                rtt_color = "#22C55E"
            elif rtt_ms <= 120:
                rtt_color = "#F59E0B"
            else:
                rtt_color = "#EF4444"
            self._rtt_badge.setText(f"{rtt_ms}ms")
            self._rtt_badge.setStyleSheet(f"color: {rtt_color}; font-weight: 700; font-family: Consolas, monospace;")

        if loss_pct >= 0.0:
            if loss_pct < 1.0:
                loss_color = "#22C55E"
            elif loss_pct <= 5.0:
                loss_color = "#F59E0B"
            else:
                loss_color = "#EF4444"
            self._loss_badge.setText(f"{loss_pct:.1f}%")
            self._loss_badge.setStyleSheet(f"color: {loss_color}; font-weight: 700; font-family: Consolas, monospace;")

    def _on_status(self, st: StatusMessage) -> None:
        """Full bidirectional sync whenever the phone modifies any parameter locally."""
        self._update_link_metrics_ui(st.rtt_ms, st.loss_pct)
        self._syncing_remote_ui = True
        try:
            if not self._is_remote_guarded("torch"):
                self._torch_btn.setChecked(st.torch)
                self._torch_btn.setIcon(
                    load_icon("flash-on" if st.torch else "flash-off", "#FFFFFF" if st.torch else "#E2E8F0", 17)
                )
            if not self._is_remote_guarded("rotation"):
                self._update_remote_rot_ui(st.rotation_mode, st.rotation)
            if not self._is_remote_guarded("zoom"):
                self._sync_zoom_ui(st.zoom)
            if not self._is_remote_guarded("stream_config"):
                if st.width > 0 and st.height > 0:
                    self._source_res_text = f"{st.width}x{st.height}"
                    self._select_combo_value(self._remote_res_combo, (st.width, st.height))
                if st.target_fps > 0:
                    self._select_combo_value(self._remote_fps_combo, st.target_fps)
                if st.bitrate_kbps > 0:
                    self._select_combo_value(self._remote_br_combo, st.bitrate_kbps)
        finally:
            self._syncing_remote_ui = False

    def _on_error(self, message: str) -> None:
        self._status_left.setText(f"流警告: {message}")

    # ------------------------------------------------------------------ Remote Phone Commands
    def _on_remote_stream_config_changed(self) -> None:
        if self._syncing_remote_ui or not self._connected_device:
            return
        res = self._remote_res_combo.currentData()
        fps = self._remote_fps_combo.currentData()
        br = self._remote_br_combo.currentData()
        if not res or not fps or not br:
            return
        w, h = res
        self._mark_remote_edit("stream_config", 1.2)
        cmd = ControlCommand.set_stream_config(width=w, height=h, fps=int(fps), bitrate_kbps=int(br))
        if self._server.send_control(cmd):
            self._status_left.setText(f"已下发手机规格切换: {w}x{h} @ {fps}fps ({int(br)//1000}M)")

    def _on_remote_rot_mode_toggled(self) -> None:
        if self._syncing_remote_ui or not self._connected_device:
            return
        new_mode = "auto" if self._remote_rot_mode_btn.isChecked() else "manual"
        self._mark_remote_edit("rotation", 0.9)
        self._update_remote_rot_ui(new_mode, self._remote_rot_deg)
        self._server.send_control(ControlCommand.set_rotation_mode(new_mode, self._remote_rot_deg))

    def _on_remote_rot_step_clicked(self) -> None:
        if self._syncing_remote_ui or not self._connected_device:
            return
        next_deg = (self._remote_rot_deg + 90) % 360
        self._mark_remote_edit("rotation", 0.9)
        self._update_remote_rot_ui("manual", next_deg)
        self._server.send_control(ControlCommand.set_rotation_mode("manual", next_deg))

    def _on_zoom_slider_pressed(self) -> None:
        self._dragging_zoom_slider = True

    def _on_zoom_slider_released(self) -> None:
        self._dragging_zoom_slider = False
        self._flush_pending_zoom()

    def _on_zoom_slider_changed(self, value: int) -> None:
        if self._syncing_remote_ui or not self._connected_device:
            return
        zoom = _slider_to_zoom(value, self._remote_zoom_min, self._remote_zoom_max)
        self._remote_zoom_val = zoom
        self._remote_zoom_lbl.setText(f"{zoom:.1f}x")
        self._pending_zoom_send = zoom
        if not self._zoom_throttle_timer.isActive():
            self._zoom_throttle_timer.start()

    def _flush_pending_zoom(self) -> None:
        if self._pending_zoom_send is not None and self._connected_device:
            val = self._pending_zoom_send
            self._pending_zoom_send = None
            self._mark_remote_edit("zoom", 0.85)
            self._server.send_control(ControlCommand.set_zoom(val))

    def _apply_quick_zoom(self, ratio: float) -> None:
        if not self._connected_device:
            return
        self._mark_remote_edit("zoom", 0.85)
        self._syncing_remote_ui = True
        try:
            self._sync_zoom_ui(ratio)
        finally:
            self._syncing_remote_ui = False
        self._pending_zoom_send = None
        self._server.send_control(ControlCommand.set_zoom(ratio))

    def _on_torch_toggled(self, checked: bool) -> None:
        if self._syncing_remote_ui:
            return
        self._mark_remote_edit("torch", 0.85)
        self._torch_enabled = checked
        self._torch_btn.setIcon(
            load_icon("flash-on" if checked else "flash-off", "#FFFFFF" if checked else "#E2E8F0", 17)
        )
        self._server.send_control(ControlCommand.set_torch(checked))

    # ------------------------------------------------------------------ Transform & Virtual Camera
    def _on_crop_changed(self, crop: CropRect) -> None:
        with self._transform_lock:
            self._transform.crop = crop
        self._cfg.crop_x, self._cfg.crop_y = crop.x, crop.y
        self._cfg.crop_w, self._cfg.crop_h = crop.w, crop.h
        self._last_rendered_seq = -1

    def _on_aspect_changed(self) -> None:
        mode = str(self._aspect_combo.currentData())
        self._cfg.aspect_mode = mode
        self._canvas.set_aspect_mode(mode, adjust_now=True)

    def _on_fit_changed(self) -> None:
        fit = str(self._fit_combo.currentData())
        self._cfg.fit_mode = fit
        with self._transform_lock:
            self._transform.fit_mode = "stretch" if fit == "stretch" else "letterbox"
        self._last_rendered_seq = -1

    def _on_rotate_clicked(self) -> None:
        with self._transform_lock:
            self._transform.rotation_deg = (self._transform.rotation_deg + 90) % 360
            rot = self._transform.rotation_deg
        self._cfg.rotation_deg = rot
        self._rotate_btn.setText(f"本地旋转 ({rot}°)" if rot else "本地旋转 90°")
        self._last_rendered_seq = -1

    def _on_mirror_toggled(self, checked: bool) -> None:
        self._cfg.mirror_h = checked
        with self._transform_lock:
            self._transform.mirror_h = checked
        self._last_rendered_seq = -1

    def _on_eco_toggled(self, checked: bool) -> None:
        self._cfg.eco_preview_fps = checked
        self._update_preview_timer_interval()

    def _update_preview_timer_interval(self) -> None:
        self._ui_timer.setInterval(50 if self._cfg.eco_preview_fps else 28)

    def _on_output_preset_changed(self) -> None:
        data = self._res_combo.currentData()
        if not data:
            return
        w, h = data
        self._cfg.out_width, self._cfg.out_height = w, h
        with self._transform_lock:
            self._transform.out_width = w
            self._transform.out_height = h
        self._canvas.set_output_target_size(w, h)

    def _toggle_vcam(self) -> None:
        if self._vcam_running:
            self._stop_vcam()
            return

        w, h = self._res_combo.currentData()
        fps = int(self._fps_combo.currentData())
        backend = str(self._backend_combo.currentData())

        self._cfg.out_width, self._cfg.out_height = w, h
        self._cfg.out_fps = fps
        self._cfg.preferred_backend = backend
        with self._transform_lock:
            self._transform.out_width = w
            self._transform.out_height = h

        try:
            dev_info = self._vcam.open(width=w, height=h, fps=fps, preferred_backend=backend)
        except RuntimeError as exc:
            QMessageBox.warning(self, "虚拟摄像头打开失败", str(exc))
            return

        self._vcam_running = True
        self._vcam_thread = threading.Thread(
            target=self._vcam_push_loop,
            args=(w, h, fps),
            name="vcam-output-worker",
            daemon=True,
        )
        self._vcam_thread.start()

        self._vcam_btn.setText("停止虚拟摄像头")
        self._vcam_btn.setObjectName("DangerBtn")
        self._vcam_btn.setIcon(load_icon("videocam-off-outline", "#FFFFFF", 18))
        self._repolish(self._vcam_btn)
        self._vcam_status_lbl.setText(f"输出中: {dev_info} | {w}x{h}@{fps}fps")
        self._res_combo.setEnabled(False)
        self._fps_combo.setEnabled(False)
        self._backend_combo.setEnabled(False)

    def _stop_vcam(self) -> None:
        self._vcam_running = False
        if self._vcam_thread is not None:
            self._vcam_thread.join(timeout=2.0)
            self._vcam_thread = None
        self._vcam.close()
        self._vcam_btn.setText("开启虚拟摄像头")
        self._vcam_btn.setObjectName("SuccessBtn")
        self._vcam_btn.setIcon(load_icon("videocam-outline", "#FFFFFF", 18))
        self._repolish(self._vcam_btn)
        self._vcam_status_lbl.setText("未开启输出")
        self._res_combo.setEnabled(True)
        self._fps_combo.setEnabled(True)
        self._backend_combo.setEnabled(True)

    def _vcam_push_loop(self, out_w: int, out_h: int, fps: int) -> None:
        standby = np.zeros((out_h, out_w, 3), dtype=np.uint8)
        while self._vcam_running and self._vcam.is_open:
            _, frame, stream_rot = self._frame_buf.get()
            if frame is None:
                out_frame = standby
            else:
                with self._transform_lock:
                    cfg = TransformConfig(
                        crop=self._transform.crop,
                        rotation_deg=(self._transform.rotation_deg + stream_rot) % 360,
                        mirror_h=self._transform.mirror_h,
                        fit_mode=self._transform.fit_mode,
                        out_width=out_w,
                        out_height=out_h,
                    )
                out_frame = apply_transform(frame, cfg)
            try:
                self._vcam.send(out_frame)
                self._vcam.sleep_until_next_frame()
            except Exception as exc:
                logger.warning("Virtual camera send loop error: %s", exc)
                time.sleep(1.0 / max(1, fps))

    # ------------------------------------------------------------------ Built-in Synthetic Test
    def _toggle_synthetic_stream(self) -> None:
        if self._synthetic is not None and self._synthetic.is_running:
            self._stop_synthetic_stream()
            return

        if not self._server.is_running:
            self._toggle_server()
            if not self._server.is_running:
                return

        self._synthetic = SyntheticH264Streamer(
            host="127.0.0.1",
            port=self._server.bound_port,
            width=1280,
            height=720,
            fps=30,
        )
        self._synthetic.start()
        self._sim_btn.setText("停止本地模拟推流")
        self._sim_btn.setIcon(load_icon("stop", "#E2E8F0", 17))

    def _stop_synthetic_stream(self) -> None:
        if self._synthetic is not None:
            self._synthetic.stop()
            self._synthetic = None
        self._sim_btn.setText("启动本地模拟 H.264 推流")
        self._sim_btn.setIcon(load_icon("play-arrow", "#E2E8F0", 17))

    # ------------------------------------------------------------------ Preview Timer & Shutdown
    def _on_ui_tick(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_fps_ts
        if elapsed >= 1.0:
            self._rx_fps = self._rx_frame_count / elapsed
            self._rx_frame_count = 0
            self._last_fps_ts = now
            self._status_right.setText(f"来源: {self._source_res_text} | FPS: {self._rx_fps:.1f}")

        seq, frame, stream_rot = self._frame_buf.get()
        if frame is None or seq == self._last_rendered_seq:
            return
        self._last_rendered_seq = seq

        with self._transform_lock:
            cfg = TransformConfig(
                crop=self._transform.crop,
                rotation_deg=(self._transform.rotation_deg + stream_rot) % 360,
                mirror_h=self._transform.mirror_h,
                fit_mode=self._transform.fit_mode,
                out_width=self._transform.out_width,
                out_height=self._transform.out_height,
            )

        if self._out_mode_btn.isChecked():
            display = apply_transform(frame, cfg)
        else:
            display = orient_frame(frame, rotation_deg=cfg.rotation_deg, mirror_h=cfg.mirror_h)

        self._canvas.set_frame(display)

    @staticmethod
    def _repolish(*widgets: QWidget) -> None:
        for w in widgets:
            w.style().unpolish(w)
            w.style().polish(w)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._ui_timer.stop()
        self._zoom_throttle_timer.stop()
        self._stop_synthetic_stream()
        self._stop_vcam()
        self._server.stop()
        self._decoder.close()
        try:
            save_config(self._cfg)
        except OSError:
            pass
        super().closeEvent(event)
