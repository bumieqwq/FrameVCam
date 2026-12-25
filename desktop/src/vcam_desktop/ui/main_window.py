"""Main desktop application window: HW-accelerated High-FPS, OBS Local Stream, USB Wired, Hybrid UDP/TCP."""

from __future__ import annotations

import logging
import math
import os
import sys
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
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSlider,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from vcam_desktop.config import AppConfig, load_config, save_config
from vcam_desktop.debug_telemetry import TelemetryRecorder
from vcam_desktop.rust_bridge import get_rust_core, rust_enabled
from vcam_desktop.media import (
    CropRect,
    DecodeWorker,
    FrameHub,
    HwScaleSpec,
    ManagedDecoder,
    TransformConfig,
    VCAM_DEFAULT_SHM_CHANNEL,
    VirtualCamOutput,
    apply_output_mirror_to_config,
    backend_resolution_warning,
    compute_nvdec_hw_scale_spec,
    convert_rgb_to_vcam_format,
    create_decoder,
    detect_available_backends,
    ensure_mf_global_shm_via_uac,
    is_vcam_mf_driver_registered,
    is_vcam_native_driver_registered,
    is_win11_mf_vcam_supported,
    normalize_decoder_engine,
    register_vcam_mf_driver,
    register_vcam_native_driver,
    unregister_vcam_mf_driver,
    unregister_vcam_native_driver,
)
from vcam_desktop.media.codec_probe import (
    build_codec_intersection,
    probe_desktop_codecs,
    select_auto_codec,
)
from vcam_desktop.media.standby_pattern import render_standby_frame
from vcam_desktop.media.test_source import SyntheticH264Streamer
from vcam_desktop.net import (
    AdbDevice,
    AdbDeviceMonitor,
    ClientCallbacks,
    NetworkInterface,
    VcamTcpServer,
    get_network_interfaces,
    list_adb_devices,
    setup_usb_reverse,
)
from vcam_desktop.net.obs_plugin_installer import (
    is_obs_plugin_installed,
)
from vcam_desktop.net.obs_stream_server import ObsStreamServer
from vcam_desktop.protocol import ControlCommand, DeviceCapabilities, HelloMessage, StatusMessage
from vcam_desktop.ui.clean_feed_window import CleanFeedWindow
from vcam_desktop.ui.crop_canvas import CropCanvas
from vcam_desktop.ui.icons import icon_size, load_icon
from vcam_desktop.ui.obs_plugin_dialog import ObsPluginDialog
from vcam_desktop.ui.qr_dialog import QrConnectDialog
from vcam_desktop.ui.theme import DARK_STYLESHEET

logger = logging.getLogger(__name__)

OUTPUT_PRESETS: list[tuple[str, int, int]] = [
    ("3840 x 2160 (4K 16:9)", 3840, 2160),
    ("2560 x 1440 (2K 16:9)", 2560, 1440),
    ("1920 x 1080 (1080p 16:9)", 1920, 1080),
    ("1600 x 900 (900p 16:9)", 1600, 900),
    ("1280 x 720 (720p 推荐)", 1280, 720),
    ("1024 x 768 (4:3)", 1024, 768),
    ("960 x 540 (540p 省流)", 960, 540),
    ("800 x 600 (4:3)", 800, 600),
    ("640 x 480 (VGA 4:3)", 640, 480),
    ("1080 x 1920 (竖屏 9:16)", 1080, 1920),
    ("720 x 1280 (竖屏 9:16)", 720, 1280),
    ("1080 x 1080 (方形 1:1)", 1080, 1080),
    ("720 x 720 (方形 1:1)", 720, 720),
]

CUSTOM_RES_TAG = "custom"
ZOOM_SLIDER_MAX = 1000


def _align_even_res(val: int, lo: int = 160, hi: int = 3840) -> int:
    clamped = max(lo, min(hi, int(val)))
    return clamped - (clamped % 2)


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
    """VCam Desktop primary window (Windows & macOS 12.7 x86_64) with Zero-Scroll Dual-Tab Sidebar."""

    sig_client_connected = Signal(str)
    sig_client_disconnected = Signal(str)
    sig_hello = Signal(object)
    sig_status = Signal(object)
    sig_error = Signal(str)
    sig_usb_setup_done = Signal(bool, str, object, int)
    sig_usb_devices_for_picker = Signal(object, int)
    sig_usb_reverse_restored = Signal(object, int)
    sig_codec_fallback = Signal(str)
    sig_engine_fallback = Signal(str, str, str)

    def __init__(
        self,
        config: AppConfig | None = None,
        telemetry_recorder: TelemetryRecorder | None = None,
    ) -> None:
        super().__init__()
        self._cfg = config or load_config()
        self._telemetry = telemetry_recorder
        self._latest_rtt_ms = -1
        self._latest_loss_pct = 0.0
        self._latest_rx_mbps = 0.0

        self.setWindowTitle("FrameVCam - 无线虚拟摄像头")
        self.setWindowIcon(load_icon("videocam-outline", "#38BDF8", 24))
        self.resize(1240, 760)
        self.setStyleSheet(DARK_STYLESHEET)

        # Runtime state
        self._interfaces: list[NetworkInterface] = []
        self._frame_hub = FrameHub()
        self._frame_buf = self._frame_hub._buf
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
            out_width=_align_even_res(self._cfg.out_width),
            out_height=_align_even_res(self._cfg.out_height),
        )

        self._desktop_codecs = probe_desktop_codecs()
        self._rejected_codecs: set[str] = set()
        self._active_codec = "h264"
        self._auto_codec_negotiated_for_session = False

        env_decoder = os.environ.get("VCAM_DECODER", "").strip()
        initial_engine = normalize_decoder_engine(env_decoder if env_decoder else self._cfg.decoder_engine)
        self._decoder = ManagedDecoder(engine=initial_engine, codec_name="h264")
        self._decode_worker = DecodeWorker(
            decoder=self._decoder,
            frame_hub=self._frame_hub,
            on_frame_decoded=self._on_frame_decoded,
            on_decode_error_streak=self._on_decode_error_streak,
            on_engine_fallback=self._on_engine_fallback_from_worker,
        )
        self._decode_worker.start()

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
        self._server.set_rx_fps_provider(lambda: self._rx_fps)

        self._adb_monitor = AdbDeviceMonitor(
            on_reverse_restored=lambda dev, p: self.sig_usb_reverse_restored.emit(dev, p),
        )
        self._usb_setup_busy = False
        self._selected_usb_serial: str | None = None

        self._vcam = VirtualCamOutput()
        self._vcam_mirror_h = bool(self._cfg.vcam_mirror_h)
        self._vcam_running = False
        self._vcam_thread: threading.Thread | None = None
        self._synthetic: SyntheticH264Streamer | None = None

        self._obs_server = ObsStreamServer(
            get_cropped_frame=self._render_current_output_frame,
            get_target_fps=lambda: int(self._cfg.out_fps),
            on_raw_subscriber_connected=self._on_obs_raw_subscriber_connected,
            wait_for_frame=self._frame_hub.wait_for_frame,
            get_cropped_frame_with_seq=self._render_current_output_frame_with_seq,
            get_cropped_nv12_with_seq=self._render_current_output_nv12_with_seq,
        )
        self._obs_shm_running = False
        self._obs_shm_writer = None
        self._obs_shm_thread: threading.Thread | None = None
        self._clean_feed_win: CleanFeedWindow | None = None
        self._remote_caps: DeviceCapabilities | None = None

        self._connected_device = ""
        self._camera_preempted = False
        self._active_transport = "tcp"
        self._remote_active_br_kbps = 6000
        self._source_res_text = "-"
        self._last_source_size: tuple[int, int] = (0, 0)
        self._stream_source_size: tuple[int, int] = (0, 0)
        self._last_stream_rotation: int = 0
        self._active_hw_scale_spec: HwScaleSpec | None = None
        self._source_target_fps: int = 0
        self._remote_rot_mode: str = "auto"
        self._remote_rot_deg: int = 0
        self._remote_zoom_min: float = 1.0
        self._remote_zoom_max: float = 4.0
        self._remote_zoom_val: float = 1.0
        self._pending_zoom_send: float | None = None
        self._dragging_zoom_slider = False
        self._syncing_remote_ui = False
        self._syncing_res_ui = False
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

        self._hw_scale_debounce_timer = QTimer(self)
        self._hw_scale_debounce_timer.setInterval(1200)
        self._hw_scale_debounce_timer.setSingleShot(True)
        self._hw_scale_debounce_timer.timeout.connect(self._apply_nvdec_hw_scale_if_eligible)

        self._ui_timer = QTimer(self)
        self._ui_timer.timeout.connect(self._on_ui_tick)
        self._update_preview_timer_interval()
        self._ui_timer.start()

    # ------------------------------------------------------------------ UI Construction (Scheme 2 Dual-Tab)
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
        top_layout.setContentsMargins(14, 9, 14, 9)
        top_layout.setSpacing(9)

        self._wifi_icon_label = QLabel()
        self._wifi_icon_label.setPixmap(load_icon("wifi-off", "#94A3B8", 20).pixmap(20, 20))
        top_layout.addWidget(self._wifi_icon_label)

        top_layout.addWidget(QLabel("本机网卡:"))
        self._ip_combo = QComboBox()
        self._ip_combo.setMinimumWidth(220)
        self._ip_combo.setMaximumWidth(300)
        top_layout.addWidget(self._ip_combo)

        self._refresh_ip_btn = QPushButton()
        self._refresh_ip_btn.setToolTip("刷新本机网卡与 IP 列表")
        self._refresh_ip_btn.setIcon(load_icon("refresh", "#E2E8F0", 18))
        self._refresh_ip_btn.setIconSize(icon_size(18))
        self._refresh_ip_btn.setFixedWidth(34)
        top_layout.addWidget(self._refresh_ip_btn)

        top_layout.addWidget(QLabel("端口:"))
        self._port_spin = QSpinBox()
        self._port_spin.setRange(1024, 65535)
        self._port_spin.setValue(self._cfg.port)
        self._port_spin.setFixedWidth(86)
        top_layout.addWidget(self._port_spin)

        self._copy_btn = QPushButton("复制")
        self._copy_btn.setToolTip("复制 IP:端口")
        self._copy_btn.setIcon(load_icon("content-copy", "#E2E8F0", 16))
        self._copy_btn.setIconSize(icon_size(16))
        top_layout.addWidget(self._copy_btn)

        self._qr_btn = QPushButton("扫码连接")
        self._qr_btn.setIcon(load_icon("qr-code-2", "#E2E8F0", 17))
        self._qr_btn.setIconSize(icon_size(17))
        top_layout.addWidget(self._qr_btn)

        self._usb_btn = QPushButton("USB 有线")
        self._usb_btn.setToolTip("一键配置 ADB USB 有线反向通道（多设备时自动优先真机，低延迟且不受 Wi-Fi 隔离限制）")
        self._usb_btn.setIcon(load_icon("usb", "#38BDF8", 17))
        self._usb_btn.setIconSize(icon_size(17))
        top_layout.addWidget(self._usb_btn)

        top_layout.addStretch(1)

        self._conn_badge = QLabel("服务未启动")
        self._conn_badge.setObjectName("StatusBadgeIdle")
        top_layout.addWidget(self._conn_badge)

        self._proto_badge = QLabel("TCP")
        self._proto_badge.setObjectName("ProtoBadgeIdle")
        self._proto_badge.setToolTip("当前视频流传输协议 (支持自动/UDP/TCP)")
        top_layout.addWidget(self._proto_badge)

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
        body.setContentsMargins(12, 10, 12, 10)
        body.setSpacing(12)

        # Left Canvas Area + Quick Aspect/Sync Toolbar
        canvas_col = QVBoxLayout()
        canvas_col.setSpacing(8)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(6)
        self._edit_mode_btn = QPushButton("裁剪框编辑")
        self._edit_mode_btn.setCheckable(True)
        self._edit_mode_btn.setChecked(True)
        self._edit_mode_btn.setIcon(load_icon("crop", "#E2E8F0", 16))
        self._edit_mode_btn.setIconSize(icon_size(16))

        self._out_mode_btn = QPushButton("输出预览")
        self._out_mode_btn.setCheckable(True)
        self._out_mode_btn.setIcon(load_icon("visibility-outline", "#E2E8F0", 16))
        self._out_mode_btn.setIconSize(icon_size(16))

        mode_row.addWidget(self._edit_mode_btn)
        mode_row.addWidget(self._out_mode_btn)
        mode_row.addStretch(1)

        # Quick aspect ratio chips directly above canvas
        self._aspect_chips: dict[str, QPushButton] = {}
        aspect_tooltips = {
            "match_input": "选框 100% 全选输入画面，并自动将输出分辨率与帧率同步跟随输入（横竖屏/切分辨率/切帧率自动联动）",
            "match_output": "固定虚拟摄像头输出分辨率与帧率，选框按输出比例居中最大化框选（无黑边不变形）",
        }
        for mode_key, label in (
            ("match_input", "跟随输入"),
            ("match_output", "跟随输出"),
            ("16:9", "16:9"),
            ("9:16", "9:16"),
            ("4:3", "4:3"),
            ("1:1", "1:1"),
            ("free", "自由"),
        ):
            chip = QPushButton(label)
            chip.setObjectName("ChipBtn")
            chip.setCheckable(True)
            if mode_key in aspect_tooltips:
                chip.setToolTip(aspect_tooltips[mode_key])
            chip.clicked.connect(lambda _c=False, k=mode_key: self._select_aspect_mode(k))
            mode_row.addWidget(chip)
            self._aspect_chips[mode_key] = chip

        self._sync_crop_res_btn = QPushButton("同步选框分辨率")
        self._sync_crop_res_btn.setToolTip("将当前裁剪选框像素宽高同步设为虚拟摄像头自定义输出分辨率")
        self._sync_crop_res_btn.setIcon(load_icon("aspect-ratio", "#38BDF8", 16))
        self._sync_crop_res_btn.setIconSize(icon_size(16))
        mode_row.addWidget(self._sync_crop_res_btn)

        canvas_col.addLayout(mode_row)

        self._canvas = CropCanvas(self)
        self._canvas.set_output_target_size(self._transform.out_width, self._transform.out_height)
        canvas_col.addWidget(self._canvas, stretch=1)
        body.addLayout(canvas_col, stretch=1)

        # Right Zero-Scroll Dual-Tab Sidebar (Scheme 2)
        self._side_tabs = QTabWidget()
        self._side_tabs.setObjectName("SideTabs")
        self._side_tabs.setFixedWidth(374)

        tab_out = QWidget()
        tab_out_l = QVBoxLayout(tab_out)
        tab_out_l.setContentsMargins(0, 2, 0, 0)
        tab_out_l.setSpacing(8)
        tab_out_l.addWidget(self._build_vcam_card())
        tab_out_l.addWidget(self._build_obs_capture_card())
        tab_out_l.addWidget(self._build_crop_card())
        tab_out_l.addStretch(1)

        tab_remote = QWidget()
        tab_remote_l = QVBoxLayout(tab_remote)
        tab_remote_l.setContentsMargins(0, 2, 0, 0)
        tab_remote_l.setSpacing(10)
        tab_remote_l.addWidget(self._build_remote_card())
        tab_remote_l.addWidget(self._build_network_card())
        self._set_remote_controls_enabled(False)
        tab_remote_l.addStretch(1)

        self._side_tabs.addTab(tab_out, load_icon("videocam-outline", "#E2E8F0", 16), "输出与裁剪")
        self._side_tabs.addTab(tab_remote, load_icon("tune", "#E2E8F0", 16), "手机联动与网络")

        body.addWidget(self._side_tabs)
        outer.addLayout(body, stretch=1)

        # Status Bar
        self._status_left = QLabel("就绪 | 混合 TCP+UDP & 动态码率")
        self._status_right = QLabel("来源: - | FPS: 0.0")
        self.statusBar().addWidget(self._status_left, 1)
        self.statusBar().addPermanentWidget(self._status_right)

    def _make_card(self, title: str, icon_name: str) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("Card")
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 11, 12, 11)
        v.setSpacing(8)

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
        self._res_combo.addItem("自定义分辨率...", CUSTOM_RES_TAG)
        res_row.addWidget(self._res_combo, 1)
        v.addLayout(res_row)

        # Inline Custom W x H Row (auto-even aligned for OBS / UnityCapture)
        self._custom_res_row_widget = QWidget()
        crow = QHBoxLayout(self._custom_res_row_widget)
        crow.setContentsMargins(0, 0, 0, 0)
        crow.setSpacing(6)
        crow.addWidget(QLabel("自定义:"))

        self._custom_w_spin = QSpinBox()
        self._custom_w_spin.setRange(160, 3840)
        self._custom_w_spin.setSingleStep(2)
        self._custom_w_spin.setValue(self._transform.out_width)
        self._custom_w_spin.setSuffix("px")
        crow.addWidget(self._custom_w_spin, 1)

        crow.addWidget(QLabel("x"))

        self._custom_h_spin = QSpinBox()
        self._custom_h_spin.setRange(160, 3840)
        self._custom_h_spin.setSingleStep(2)
        self._custom_h_spin.setValue(self._transform.out_height)
        self._custom_h_spin.setSuffix("px")
        crow.addWidget(self._custom_h_spin, 1)

        self._apply_custom_res_btn = QPushButton("应用")
        self._apply_custom_res_btn.setFixedWidth(54)
        crow.addWidget(self._apply_custom_res_btn)
        self._custom_res_row_widget.setVisible(False)
        v.addWidget(self._custom_res_row_widget)

        fps_row = QHBoxLayout()
        fps_row.addWidget(QLabel("帧率"))
        self._fps_combo = QComboBox()
        for fps in (240, 120, 90, 60, 30, 24, 15):
            self._fps_combo.addItem(f"{fps} FPS", fps)
        fps_row.addWidget(self._fps_combo, 1)

        fps_row.addWidget(QLabel("驱动"))
        self._backend_combo = QComboBox()
        self._backend_combo.addItem("自动", "auto")
        for b in detect_available_backends():
            self._backend_combo.addItem(self._backend_display_label(b), b)
        fps_row.addWidget(self._backend_combo, 1)
        v.addLayout(fps_row)

        self._vcam_mirror_check = QCheckBox("虚拟摄像头输出镜像 (仅虚拟摄像头)")
        self._vcam_mirror_check.setToolTip(
            "仅对虚拟摄像头输出做水平镜像，不影响桌面端预览、纯净窗口与 OBS 捕获；"
            "可用于抵消微信/腾讯会议/Zoom/Windows 相机等本地预览自动镜像"
        )
        v.addWidget(self._vcam_mirror_check)

        self._vcam_btn = QPushButton("开启虚拟摄像头")
        self._vcam_btn.setObjectName("SuccessBtn")
        self._vcam_btn.setIcon(load_icon("videocam-outline", "#FFFFFF", 18))
        self._vcam_btn.setIconSize(icon_size(18))
        v.addWidget(self._vcam_btn)

        if sys.platform == "win32":
            drv_row = QHBoxLayout()
            self._vcam_drv_reg_btn = QPushButton(
                "卸载经典驱动" if is_vcam_native_driver_registered() else "注册经典驱动 (DirectShow)"
            )
            self._vcam_drv_reg_btn.setToolTip(
                "注册自带 64+32 位经典 DirectShow 独立驱动（设备名: FrameVCam；免装 OBS、零冲突、支持 4K60/竖屏，兼容浏览器/微信/QQ/会议软件/旧版32位客户端）"
            )
            drv_row.addWidget(self._vcam_drv_reg_btn, 1)

            if is_win11_mf_vcam_supported():
                self._vcam_mf_reg_btn = QPushButton(
                    "卸载 Win11 MF" if is_vcam_mf_driver_registered() else "注册 Win11 原生驱动 (MF)"
                )
                self._vcam_mf_reg_btn.setToolTip(
                    "注册 Windows 11 原生常驻 Media Foundation 驱动（设备名: FrameVCam (MF) Windows Virtual Camera；"
                    "支持系统自带相机 UWP / 新版 MSIX Teams / 设置预览，可与经典 FrameVCam 共存）"
                )
                drv_row.addWidget(self._vcam_mf_reg_btn, 1)
            else:
                self._vcam_mf_reg_btn = None
            v.addLayout(drv_row)
        else:
            self._vcam_drv_reg_btn = None
            self._vcam_mf_reg_btn = None

        self._vcam_status_lbl = QLabel("未开启输出")
        self._vcam_status_lbl.setObjectName("MutedLabel")
        self._vcam_status_lbl.setWordWrap(True)
        v.addWidget(self._vcam_status_lbl)

        self._vcam_mf_uac_btn: QPushButton | None = None
        if sys.platform == "win32":
            self._vcam_mf_uac_btn = QPushButton("UAC 预建 MF 纯内存通道 (兜底)")
            self._vcam_mf_uac_btn.setToolTip(
                "通常在打开系统相机/浏览器时会自动免 UAC 挂载纯内存通道；"
                "若目标环境限制了 FrameServer 创建全局内存，可点击此按钮通过一次性 UAC 预建纯内存通道（0 硬盘写入）"
            )
            self._vcam_mf_uac_btn.setVisible(False)
            v.addWidget(self._vcam_mf_uac_btn)
        return card

    def _build_obs_capture_card(self) -> QFrame:
        card, v = self._make_card("OBS 直播/录制捕获 (零冲突)", "visibility-outline")

        m_row = QHBoxLayout()
        self._obs_mode_combo = QComboBox()
        self._obs_mode_combo.addItem("裁剪 MJPEG (媒体/浏览器源)", "cropped_mjpg")
        self._obs_mode_combo.addItem("裁剪 H.264 TS (媒体源)", "cropped_ts")
        self._obs_mode_combo.addItem("原画直通 TS (零损耗高帧率)", "raw_ts")
        self._obs_mode_combo.addItem("网页包装 /view (浏览器源)", "browser_view")
        m_row.addWidget(self._obs_mode_combo, 1)

        self._obs_port_spin = QSpinBox()
        self._obs_port_spin.setRange(1024, 65535)
        self._obs_port_spin.setValue(self._cfg.obs_stream_port)
        self._obs_port_spin.setFixedWidth(88)
        self._obs_port_spin.setToolTip("本地 OBS 拉流服务端口")
        m_row.addWidget(self._obs_port_spin)
        v.addLayout(m_row)

        btn_row = QHBoxLayout()
        self._obs_stream_btn = QPushButton("后台拉流(不弹窗)")
        self._obs_stream_btn.setCheckable(True)
        self._obs_stream_btn.setToolTip("开启本机 HTTP 拉流服务，不弹出任何额外窗口，直接填入 OBS 媒体源或浏览器源")
        self._obs_stream_btn.setIcon(load_icon("link", "#E2E8F0", 15))
        self._obs_stream_btn.setIconSize(icon_size(15))

        self._obs_copy_url_btn = QPushButton("复制URL")
        self._obs_copy_url_btn.setToolTip("复制当前 OBS 拉流地址")
        self._obs_copy_url_btn.setIcon(load_icon("content-copy", "#E2E8F0", 15))
        self._obs_copy_url_btn.setIconSize(icon_size(15))

        self._clean_feed_btn = QPushButton("纯净窗口")
        self._clean_feed_btn.setCheckable(True)
        self._clean_feed_btn.setToolTip("按需弹出无边框纯画面独立窗口，供 OBS 窗口采集零重编码抓取（默认关闭）")
        self._clean_feed_btn.setIcon(load_icon("visibility-outline", "#E2E8F0", 15))
        self._clean_feed_btn.setIconSize(icon_size(15))

        btn_row.addWidget(self._obs_stream_btn, 1)
        btn_row.addWidget(self._obs_copy_url_btn)
        btn_row.addWidget(self._clean_feed_btn)
        v.addLayout(btn_row)

        shm_row = QHBoxLayout()
        self._obs_shm_btn = QPushButton("插件直连 (共享内存 <3ms)")
        self._obs_shm_btn.setCheckable(True)
        self._obs_shm_btn.setToolTip(
            "通过无锁三缓冲共享内存直喂 OBS 原生插件（零二次编码、4K60/120fps 仅 1-3ms 延迟）"
        )
        self._obs_plugin_btn = QPushButton(
            "管理 OBS 插件 (已装)" if is_obs_plugin_installed() else "安装 OBS 插件"
        )
        self._obs_plugin_btn.setToolTip(
            "打开 OBS 原生共享内存插件安装向导：自动检测 OBS 位置、确认或自选目录、按需 UAC 提权安装，并提供手动安装指引"
        )
        shm_row.addWidget(self._obs_shm_btn, 1)
        shm_row.addWidget(self._obs_plugin_btn)
        v.addLayout(shm_row)

        self._obs_status_lbl = QLabel("未开启 | OBS 媒体源请取消「本地文件」并将「网络缓存」设为 0 MB")
        self._obs_status_lbl.setObjectName("MutedLabel")
        self._obs_status_lbl.setWordWrap(True)
        v.addWidget(self._obs_status_lbl)
        return card

    def _build_crop_card(self) -> QFrame:
        card, v = self._make_card("裁剪框与本地画面微调", "crop")

        aspect_row = QHBoxLayout()
        aspect_row.addWidget(QLabel("选框比例"))
        self._aspect_combo = QComboBox()
        self._aspect_combo.addItem("跟随输入 (选框/分辨率/帧率同步)", "match_input")
        self._aspect_combo.addItem("跟随输出分辨率比例", "match_output")
        self._aspect_combo.addItem("锁定 16:9", "16:9")
        self._aspect_combo.addItem("锁定 9:16 (竖屏)", "9:16")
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
        self._reset_crop_btn.setIcon(load_icon("restart-alt", "#E2E8F0", 16))
        self._reset_crop_btn.setIconSize(icon_size(16))

        self._center_crop_btn = QPushButton("居中选框")
        self._center_crop_btn.setIcon(load_icon("center-focus-strong-outline", "#E2E8F0", 16))
        self._center_crop_btn.setIconSize(icon_size(16))
        act_row1.addWidget(self._reset_crop_btn)
        act_row1.addWidget(self._center_crop_btn)
        v.addLayout(act_row1)

        act_row2 = QHBoxLayout()
        self._rotate_btn = QPushButton("本地旋转 90°")
        self._rotate_btn.setIcon(load_icon("rotate-right", "#E2E8F0", 16))
        self._rotate_btn.setIconSize(icon_size(16))

        self._mirror_btn = QPushButton("水平镜像")
        self._mirror_btn.setCheckable(True)
        self._mirror_btn.setIcon(load_icon("flip", "#E2E8F0", 16))
        self._mirror_btn.setIconSize(icon_size(16))
        act_row2.addWidget(self._rotate_btn)
        act_row2.addWidget(self._mirror_btn)
        v.addLayout(act_row2)

        foot_row = QHBoxLayout()
        self._eco_check = QCheckBox("省电预览 20fps")
        self._eco_check.setToolTip("仅降低本窗口预览刷新率，不影响 OBS / 虚拟摄像头高帧率输出")
        foot_row.addWidget(self._eco_check, 1)

        self._sim_btn = QPushButton("本地模拟推流")
        self._sim_btn.setIcon(load_icon("play-arrow", "#E2E8F0", 15))
        self._sim_btn.setIconSize(icon_size(15))
        foot_row.addWidget(self._sim_btn)
        v.addLayout(foot_row)
        return card

    def _build_remote_card(self) -> QFrame:
        card, v = self._make_card("手机镜头与规格控制", "tune")

        r1 = QHBoxLayout()
        r1.addWidget(QLabel("采集分辨率"))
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
        self._remote_rot_step_btn.setIcon(load_icon("rotate-right", "#E2E8F0", 16))
        self._remote_rot_step_btn.setIconSize(icon_size(16))

        r3.addWidget(self._remote_rot_mode_btn, 1)
        r3.addWidget(self._remote_rot_step_btn)
        v.addLayout(r3)

        # Continuous logarithmic zoom slider + quick preset buttons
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
        self._switch_cam_btn.setIcon(load_icon("cameraswitch-outline", "#E2E8F0", 16))
        self._switch_cam_btn.setIconSize(icon_size(16))

        self._torch_btn = QPushButton("补光灯")
        self._torch_btn.setCheckable(True)
        self._torch_btn.setIcon(load_icon("flash-off", "#E2E8F0", 16))
        self._torch_btn.setIconSize(icon_size(16))

        self._keyframe_btn = QPushButton("关键帧")
        self._keyframe_btn.setIcon(load_icon("refresh", "#E2E8F0", 16))
        self._keyframe_btn.setIconSize(icon_size(16))

        row.addWidget(self._switch_cam_btn)
        row.addWidget(self._torch_btn)
        row.addWidget(self._keyframe_btn)
        v.addLayout(row)

        self._reacquire_cam_btn = QPushButton("通知手机重新获取摄像头")
        self._reacquire_cam_btn.setIcon(load_icon("videocam-outline", "#F59E0B", 16))
        self._reacquire_cam_btn.setIconSize(icon_size(16))
        self._reacquire_cam_btn.setVisible(False)
        v.addWidget(self._reacquire_cam_btn)

        self._remote_info_lbl = QLabel("连接手机后自动识别该镜头支持的分辨率、帧率与变焦范围")
        self._remote_info_lbl.setObjectName("MutedLabel")
        self._remote_info_lbl.setWordWrap(True)
        v.addWidget(self._remote_info_lbl)
        return card

    def _build_network_card(self) -> QFrame:
        card, v = self._make_card("低延迟传输与动态码率", "wifi")

        t_row = QHBoxLayout()
        t_row.addWidget(QLabel("传输协议"))
        self._transport_combo = QComboBox()
        self._transport_combo.addItem("自动 (优先 UDP 低延迟)", "auto")
        self._transport_combo.addItem("UDP (强制超低延迟)", "udp")
        self._transport_combo.addItem("TCP (稳定兼容 / USB)", "tcp")
        t_row.addWidget(self._transport_combo, 1)
        v.addLayout(t_row)

        c_row = QHBoxLayout()
        c_row.addWidget(QLabel("编码格式"))
        self._codec_combo = QComboBox()
        self._codec_combo.addItem("自动 (按设备硬编硬解优选)", ("auto", "h264"))
        self._codec_combo.addItem("H.264 (AVC)", ("manual", "h264"))
        c_row.addWidget(self._codec_combo, 1)
        v.addLayout(c_row)

        e_row = QHBoxLayout()
        e_row.addWidget(QLabel("解码引擎"))
        self._engine_combo = QComboBox()
        self._engine_combo.addItem("高性能 · Rust 内核 (默认)", "rust_native")
        self._engine_combo.addItem("Rust 软解模式 (防驱动异常)", "rust_sw")
        self._engine_combo.addItem("兼容模式 (PyAV)", "compat_pyav")
        self._engine_combo.setToolTip(
            "默认采用高性能 Rust 内核（优先硬解），遇驱动异常或解码失败时自动降级至 Rust 软解或 PyAV 兼容模式"
        )
        e_row.addWidget(self._engine_combo, 1)
        v.addLayout(e_row)

        self._decoder_backend_lbl = QLabel(self._format_decoder_backend_text())
        self._decoder_backend_lbl.setObjectName("MutedLabel")
        v.addWidget(self._decoder_backend_lbl)

        self._nvdec_hw_scale_check = QCheckBox("NVIDIA NVDEC 硬件裁缩快路径 (自动)")
        self._nvdec_hw_scale_check.setToolTip(
            "检测到 NVIDIA CUVID 硬解且画面稳定 1.2 秒后，将降采样/裁剪下沉至 GPU 硅片执行，显著降低 4K 显存拷贝带宽；"
            "切回裁剪框编辑或拖动选框时立即无感退回全帧模式"
        )
        v.addWidget(self._nvdec_hw_scale_check)

        b_row = QHBoxLayout()
        self._abr_check = QCheckBox("开启自动动态码率 (ABR)")
        self._abr_check.setChecked(True)
        b_row.addWidget(self._abr_check)
        b_row.addStretch(1)
        self._live_br_lbl = QLabel("-- Mbps")
        self._live_br_lbl.setStyleSheet("color: #38BDF8; font-weight: 600; font-family: Consolas, monospace;")
        b_row.addWidget(self._live_br_lbl)
        v.addLayout(b_row)

        hint = QLabel("自动模式下先探测 UDP 连通性，遇防火墙或 USB 转发自动无感回落 TCP；拥塞时动态调节编码码率不卡顿。")
        hint.setObjectName("MutedLabel")
        hint.setWordWrap(True)
        v.addWidget(hint)
        return card

    # ------------------------------------------------------------------ Signals & Config
    def _bind_signals(self) -> None:
        self._ip_combo.currentIndexChanged.connect(self._on_ip_combo_changed)
        self._refresh_ip_btn.clicked.connect(self._refresh_ips)
        self._copy_btn.clicked.connect(self._copy_endpoint)
        self._qr_btn.clicked.connect(self._open_qr_dialog)
        self._usb_btn.clicked.connect(self._setup_usb_wired)
        self._server_btn.clicked.connect(self._toggle_server)

        self._edit_mode_btn.clicked.connect(lambda: self._set_view_mode(False))
        self._out_mode_btn.clicked.connect(lambda: self._set_view_mode(True))
        self._sync_crop_res_btn.clicked.connect(self._sync_crop_size_to_output)

        self._canvas.crop_changed.connect(self._on_crop_changed)
        self._aspect_combo.currentIndexChanged.connect(self._on_aspect_combo_changed)
        self._fit_combo.currentIndexChanged.connect(self._on_fit_changed)
        self._reset_crop_btn.clicked.connect(self._canvas.reset_crop)
        self._center_crop_btn.clicked.connect(self._canvas.center_crop)
        self._rotate_btn.clicked.connect(self._on_rotate_clicked)
        self._mirror_btn.toggled.connect(self._on_mirror_toggled)
        self._eco_check.toggled.connect(self._on_eco_toggled)

        self._res_combo.currentIndexChanged.connect(self._on_output_preset_changed)
        self._apply_custom_res_btn.clicked.connect(self._on_apply_custom_resolution)
        self._fps_combo.currentIndexChanged.connect(self._on_output_fps_changed)
        self._vcam_mirror_check.toggled.connect(self._on_vcam_mirror_toggled)
        self._vcam_btn.clicked.connect(self._toggle_vcam)
        if self._vcam_drv_reg_btn is not None:
            self._vcam_drv_reg_btn.clicked.connect(self._on_toggle_vcam_native_driver)
        if self._vcam_mf_reg_btn is not None:
            self._vcam_mf_reg_btn.clicked.connect(self._on_toggle_vcam_mf_driver)
        if self._vcam_mf_uac_btn is not None:
            self._vcam_mf_uac_btn.clicked.connect(self._on_vcam_mf_uac_fallback)

        self._obs_mode_combo.currentIndexChanged.connect(self._on_obs_mode_changed)
        self._obs_stream_btn.clicked.connect(self._toggle_obs_stream_server)
        self._obs_copy_url_btn.clicked.connect(self._copy_obs_stream_url)
        self._clean_feed_btn.clicked.connect(self._toggle_clean_feed_window)
        self._obs_shm_btn.clicked.connect(self._toggle_obs_shm_direct)
        self._obs_plugin_btn.clicked.connect(self._on_toggle_obs_plugin_install)

        # Remote phone & network sync controls
        self._remote_res_combo.currentIndexChanged.connect(self._on_remote_res_changed)
        self._remote_fps_combo.currentIndexChanged.connect(self._on_remote_stream_config_changed)
        self._remote_br_combo.currentIndexChanged.connect(self._on_remote_stream_config_changed)
        self._remote_rot_mode_btn.clicked.connect(self._on_remote_rot_mode_toggled)
        self._remote_rot_step_btn.clicked.connect(self._on_remote_rot_step_clicked)
        self._transport_combo.currentIndexChanged.connect(self._on_transport_mode_changed)
        self._codec_combo.currentIndexChanged.connect(self._on_codec_combo_changed)
        self._engine_combo.currentIndexChanged.connect(self._on_engine_combo_changed)
        self._nvdec_hw_scale_check.toggled.connect(self._on_nvdec_hw_scale_toggled)
        self._abr_check.toggled.connect(self._on_abr_toggled)
        self._reacquire_cam_btn.clicked.connect(
            lambda: self._server.send_control(ControlCommand.reacquire_camera())
        )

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
        self.sig_usb_setup_done.connect(self._on_usb_setup_done)
        self.sig_usb_devices_for_picker.connect(self._on_usb_devices_for_picker)
        self.sig_usb_reverse_restored.connect(self._on_usb_reverse_restored)
        self.sig_codec_fallback.connect(self._on_codec_fallback_triggered)
        self.sig_engine_fallback.connect(self._on_engine_fallback_triggered)

    def _apply_config_to_controls(self) -> None:
        self._select_aspect_mode(self._cfg.aspect_mode, adjust_now=False)

        idx = self._fit_combo.findData(self._cfg.fit_mode)
        if idx >= 0:
            self._fit_combo.setCurrentIndex(idx)

        self._apply_output_resolution_ui(self._transform.out_width, self._transform.out_height)

        idx = self._fps_combo.findData(self._cfg.out_fps)
        if idx >= 0:
            self._fps_combo.setCurrentIndex(idx)
        idx = self._backend_combo.findData(self._cfg.preferred_backend)
        if idx >= 0:
            self._backend_combo.setCurrentIndex(idx)
        idx = self._transport_combo.findData(self._cfg.transport_mode)
        if idx >= 0:
            self._transport_combo.setCurrentIndex(idx)
        self._sync_engine_combo_ui(self._decoder.active_engine)
        self._nvdec_hw_scale_check.blockSignals(True)
        self._nvdec_hw_scale_check.setChecked(self._cfg.nvdec_hw_scale != "off")
        self._nvdec_hw_scale_check.blockSignals(False)
        idx = self._obs_mode_combo.findData(self._cfg.obs_stream_mode)
        if idx >= 0:
            self._obs_mode_combo.setCurrentIndex(idx)

        self._mirror_btn.setChecked(self._cfg.mirror_h)
        self._vcam_mirror_check.blockSignals(True)
        self._vcam_mirror_check.setChecked(bool(self._cfg.vcam_mirror_h))
        self._vcam_mirror_check.blockSignals(False)
        self._vcam_mirror_h = bool(self._cfg.vcam_mirror_h)
        self._eco_check.setChecked(self._cfg.eco_preview_fps)
        self._canvas.set_crop_rect(self._transform.crop, emit_signal=False)

    def _apply_output_resolution_ui(self, w: int, h: int) -> None:
        w = _align_even_res(w)
        h = _align_even_res(h)
        self._syncing_res_ui = True
        try:
            matched_idx = -1
            for i in range(self._res_combo.count()):
                if self._res_combo.itemData(i) == (w, h):
                    matched_idx = i
                    break
            if matched_idx >= 0:
                self._res_combo.setCurrentIndex(matched_idx)
                self._custom_res_row_widget.setVisible(False)
            else:
                custom_idx = self._res_combo.findData(CUSTOM_RES_TAG)
                if custom_idx >= 0:
                    self._res_combo.setCurrentIndex(custom_idx)
                self._custom_res_row_widget.setVisible(True)
            self._custom_w_spin.setValue(w)
            self._custom_h_spin.setValue(h)
        finally:
            self._syncing_res_ui = False

    def _commit_output_resolution(
        self,
        w: int,
        h: int,
        reopen_if_running: bool = False,
        maximize_crop: bool = True,
    ) -> None:
        w = _align_even_res(w)
        h = _align_even_res(h)
        self._cfg.out_width, self._cfg.out_height = w, h
        with self._transform_lock:
            self._transform.out_width = w
            self._transform.out_height = h
        self._canvas.set_output_target_size(w, h, maximize_crop=maximize_crop)
        self._last_rendered_seq = -1
        self._schedule_hw_scale_reeval(immediate_clear_if_ineligible=True)

        if reopen_if_running and self._vcam_running:
            self._stop_vcam()
            self._toggle_vcam()

    def _sync_crop_size_to_output(self) -> None:
        px = self._canvas.get_crop_pixel_size()
        if px is None:
            self._status_left.setText("当前无画面帧，连接手机或开启模拟推流后即可同步选框分辨率")
            return
        cw, ch = _align_even_res(px[0]), _align_even_res(px[1])
        self._apply_output_resolution_ui(cw, ch)
        self._commit_output_resolution(cw, ch, reopen_if_running=True, maximize_crop=False)
        self._status_left.setText(f"已同步选框分辨率至虚拟摄像头输出: {cw}x{ch}")

    def _select_aspect_mode(self, mode: str, adjust_now: bool = True) -> None:
        if mode not in self._aspect_chips:
            mode = "match_output"
        self._cfg.aspect_mode = mode
        for k, chip in self._aspect_chips.items():
            chip.blockSignals(True)
            chip.setChecked(k == mode)
            chip.blockSignals(False)
        self._aspect_combo.blockSignals(True)
        idx = self._aspect_combo.findData(mode)
        if idx >= 0:
            self._aspect_combo.setCurrentIndex(idx)
        self._aspect_combo.blockSignals(False)
        self._canvas.set_aspect_mode(mode, adjust_now=adjust_now)
        if adjust_now and mode == "match_input":
            src = self._canvas._active_source_size()
            self._sync_output_to_input(
                src_w=src[0] if src is not None else None,
                src_h=src[1] if src is not None else None,
                input_fps=self._source_target_fps or None,
            )

    def _apply_output_fps_ui(self, fps: int) -> int:
        clamped = max(15, min(240, int(fps)))
        self._fps_combo.blockSignals(True)
        try:
            idx = self._fps_combo.findData(clamped)
            if idx < 0:
                insert_at = 0
                for i in range(self._fps_combo.count()):
                    val = self._fps_combo.itemData(i)
                    if isinstance(val, int) and val > clamped:
                        insert_at = i + 1
                self._fps_combo.insertItem(insert_at, f"{clamped} FPS", clamped)
                idx = insert_at
            self._fps_combo.setCurrentIndex(idx)
        finally:
            self._fps_combo.blockSignals(False)
        return clamped

    def _on_output_fps_changed(self) -> None:
        data = self._fps_combo.currentData()
        if isinstance(data, int) and data > 0:
            self._cfg.out_fps = data

    def _sync_output_to_input(
        self,
        src_w: int | None = None,
        src_h: int | None = None,
        input_fps: int | None = None,
    ) -> None:
        if self._cfg.aspect_mode != "match_input":
            return
        res_changed = False
        fps_changed = False
        tw, th = self._cfg.out_width, self._cfg.out_height
        tfps = self._cfg.out_fps

        if src_w is not None and src_h is not None and src_w > 0 and src_h > 0:
            cw, ch = _align_even_res(src_w), _align_even_res(src_h)
            if (cw, ch) != (tw, th):
                tw, th = cw, ch
                res_changed = True

        if input_fps is not None and input_fps > 0:
            cfps = max(15, min(240, int(input_fps)))
            if cfps != tfps or self._fps_combo.currentData() != cfps:
                tfps = cfps
                fps_changed = True

        if not res_changed and not fps_changed:
            return

        if res_changed:
            self._apply_output_resolution_ui(tw, th)
            self._commit_output_resolution(tw, th, reopen_if_running=False, maximize_crop=False)
        if fps_changed:
            tfps = self._apply_output_fps_ui(tfps)
            self._cfg.out_fps = tfps

        if self._vcam_running:
            self._stop_vcam()
            self._toggle_vcam()

        self._status_left.setText(f"跟随输入: 输出已自动同步为 {tw}x{th} @ {tfps}fps")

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

    def _setup_usb_wired(self) -> None:
        if self._usb_setup_busy:
            return
        if not self._server.is_running:
            self._toggle_server()
            if not self._server.is_running:
                return
        port = int(self._port_spin.value())
        self._usb_setup_busy = True
        self._usb_btn.setEnabled(False)
        self._status_left.setText("正在检测 USB 安卓设备并配置反向通道...")

        def _probe_and_setup() -> None:
            ok, devices, err = list_adb_devices(enrich_names=True)
            if not ok:
                self.sig_usb_setup_done.emit(False, err, None, port)
                return
            usb_online = [d for d in devices if d.state == "device" and d.is_usb_physical]
            if len(usb_online) > 1:
                self.sig_usb_devices_for_picker.emit(usb_online, port)
                return
            chosen_serial = usb_online[0].serial if usb_online else None
            res_ok, msg, dev = setup_usb_reverse(port, serial=chosen_serial)
            self.sig_usb_setup_done.emit(res_ok, msg, dev, port)

        threading.Thread(target=_probe_and_setup, name="vcam-usb-setup", daemon=True).start()

    def _on_usb_devices_for_picker(self, usb_devices: list[AdbDevice], port: int) -> None:
        labels = [d.display_name for d in usb_devices]
        default_idx = 0
        if self._selected_usb_serial:
            for i, d in enumerate(usb_devices):
                if d.serial == self._selected_usb_serial:
                    default_idx = i
                    break
        chosen_label, accepted = QInputDialog.getItem(
            self,
            "选择 USB 安卓设备",
            "检测到多台已连接的物理 USB 手机，请选择目标设备：",
            labels,
            default_idx,
            False,
        )
        if not accepted or chosen_label not in labels:
            self._usb_setup_busy = False
            self._usb_btn.setEnabled(True)
            self._status_left.setText("已取消 USB 有线通道配置")
            return
        target_serial = usb_devices[labels.index(chosen_label)].serial
        self._selected_usb_serial = target_serial

        def _apply() -> None:
            res_ok, msg, dev = setup_usb_reverse(port, serial=target_serial)
            self.sig_usb_setup_done.emit(res_ok, msg, dev, port)

        threading.Thread(target=_apply, name="vcam-usb-apply", daemon=True).start()

    def _on_usb_setup_done(self, ok: bool, msg: str, device: AdbDevice | None, port: int) -> None:
        self._usb_setup_busy = False
        self._usb_btn.setEnabled(True)
        if ok:
            if device is not None:
                self._selected_usb_serial = device.serial
                self._adb_monitor.set_auto_reverse(device.serial, port)
                self._adb_monitor.start()
            endpoint = f"127.0.0.1:{port}"
            QGuiApplication.clipboard().setText(endpoint)
            self._status_left.setText(f"{msg} (已复制 {endpoint})")
            dev_label = device.display_name if device else f"USB:{port}"
            QMessageBox.information(
                self,
                "USB 有线通道已就绪",
                f"已为设备 {dev_label} 建立 USB 有线高速通道：\n\n"
                f"  手机端 IP：127.0.0.1\n"
                f"  手机端端口：{port}\n\n"
                f"（地址 {endpoint} 已复制到剪贴板；USB 闪断重连时会自动恢复转发规则）",
            )
        else:
            self._status_left.setText(msg)
            QMessageBox.warning(self, "USB 有线配置失败", msg)

    def _on_usb_reverse_restored(self, device: AdbDevice, port: int) -> None:
        self._status_left.setText(f"USB 设备重连，已自动恢复 {device.display_name} 转发规则 tcp:{port}")

    def _set_view_mode(self, output_only: bool) -> None:
        self._edit_mode_btn.setChecked(not output_only)
        self._out_mode_btn.setChecked(output_only)
        self._canvas.set_preview_output_only(output_only)
        self._last_rendered_seq = -1
        self._schedule_hw_scale_reeval(immediate_clear_if_ineligible=True)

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
            self._transport_combo,
            self._codec_combo,
            self._abr_check,
        ):
            w.setEnabled(enabled)
        for btn in self._zoom_preset_buttons:
            btn.setEnabled(enabled)

    # ------------------------------------------------------------------ Server & Decoder
    def _clear_active_input_display(self) -> None:
        """Atomically clear FrameHub/DecodeWorker (generation fence), preview canvas, and Clean Feed."""
        if hasattr(self, "_hw_scale_debounce_timer"):
            self._hw_scale_debounce_timer.stop()
        self._active_hw_scale_spec = None
        self._obs_server.clear_raw_cache()
        if self._obs_shm_writer is not None:
            try:
                self._obs_shm_writer.set_inactive()
            except Exception:
                pass
        self._vcam.set_inactive()
        self._decode_worker.submit_reset()
        self._frame_hub.clear()
        self._canvas.set_frame(None)
        if self._clean_feed_win is not None:
            self._clean_feed_win.set_frame(None)
        self._last_rendered_seq = -1
        self._rx_frame_count = 0
        self._rx_fps = 0.0
        self._latest_rx_mbps = 0.0
        self._source_res_text = "-"
        self._status_right.setText("来源: - | FPS: 0.0")

    def _toggle_server(self) -> None:
        if self._server.is_running:
            self._stop_synthetic_stream()
            self._server.stop()
            self._connected_device = ""
            self._last_source_size = (0, 0)
            self._stream_source_size = (0, 0)
            self._last_stream_rotation = 0
            self._source_target_fps = 0
            self._clear_active_input_display()
            self._camera_preempted = False
            self._reacquire_cam_btn.setVisible(False)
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
        udp_hint = f" (UDP:{self._server.udp_port})" if self._server.udp_port else ""
        self._status_left.setText(f"正在监听 {self._selected_ip()}:{bound}{udp_hint}")

    def _on_video_config(self, sps_pps: bytes) -> None:
        if not self._server.connected_peer:
            return
        self._obs_server.push_raw_config(sps_pps)
        self._decode_worker.submit_config(sps_pps)

    def _on_video_frame(self, data: bytes, rotation_deg: int, is_keyframe: bool) -> None:
        if not self._server.connected_peer:
            return
        self._obs_server.push_raw_frame(data, is_keyframe)
        self._decode_worker.submit_frame(data, rotation_deg, is_keyframe)

    def _on_frame_decoded(self, _seq: int) -> None:
        self._camera_preempted = False
        self._rx_frame_count += 1

    def _on_decode_error_streak(self, failed_codec: str, streak: int) -> None:
        if failed_codec != "h264" and streak == 3:
            self.sig_codec_fallback.emit(failed_codec)

    def _on_codec_fallback_triggered(self, failed_codec: str) -> None:
        if failed_codec in self._rejected_codecs or failed_codec == "h264":
            return
        self._rejected_codecs.add(failed_codec)
        self._active_codec = "h264"
        self._hw_scale_debounce_timer.stop()
        self._active_hw_scale_spec = None
        self._obs_server.set_raw_codec("h264")
        self._decode_worker.submit_codec("h264")
        self._server.send_control(ControlCommand.set_codec("manual", "h264"))
        if self._remote_caps is not None:
            self._rebuild_codec_combo(self._remote_caps, "manual", "h264")
        self._status_left.setText(
            f"{failed_codec.upper()} 连续关键帧解码失败，已自动熔断回退至 H.264"
        )

    def _on_client_connected(self, peer: str) -> None:
        self._rejected_codecs.clear()
        self._auto_codec_negotiated_for_session = False
        self._hw_scale_debounce_timer.stop()
        self._active_hw_scale_spec = None
        self._decode_worker.submit_reset()
        self._frame_hub.clear()
        self._last_source_size = (0, 0)
        self._stream_source_size = (0, 0)
        self._last_stream_rotation = 0
        self._connected_device = peer
        self._camera_preempted = False
        self._reacquire_cam_btn.setVisible(False)
        self._wifi_icon_label.setPixmap(load_icon("wifi", "#22C55E", 20).pixmap(20, 20))
        self._conn_badge.setText(f"已连接 {peer}")
        self._conn_badge.setObjectName("StatusBadgeOk")
        self._repolish(self._conn_badge)
        self._set_remote_controls_enabled(True)
        self._update_proto_badge("tcp")
        self._status_left.setText(f"手机已接入: {peer}")

    def _on_client_disconnected(self, peer: str) -> None:
        self._connected_device = ""
        self._camera_preempted = False
        self._reacquire_cam_btn.setVisible(False)
        self._last_source_size = (0, 0)
        self._stream_source_size = (0, 0)
        self._last_stream_rotation = 0
        self._source_target_fps = 0
        self._clear_active_input_display()
        self._set_remote_controls_enabled(False)
        self._reset_link_metrics_ui()
        self._remote_info_lbl.setText("连接手机后自动识别该镜头支持的分辨率、帧率与变焦范围")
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
            self._hw_scale_debounce_timer.stop()
            self._active_hw_scale_spec = None
            self._decode_worker.submit_reset()
        self._last_source_size = new_size
        if msg.width > 0 and msg.height > 0:
            self._stream_source_size = new_size
            self._schedule_hw_scale_reeval(immediate_clear_if_ineligible=False)
        if msg.codec:
            self._active_codec = msg.codec.lower()
            self._obs_server.set_raw_codec(self._active_codec)
            if self._active_codec != self._decoder.codec_name:
                self._hw_scale_debounce_timer.stop()
                self._active_hw_scale_spec = None
                self._decode_worker.submit_codec(self._active_codec)
            self._decoder_backend_lbl.setText(f"解码后端: {self._decoder.active_backend}")
        self._connected_device = msg.device
        self._source_res_text = f"{msg.width}x{msg.height}"
        if msg.fps > 0:
            self._source_target_fps = int(msg.fps)
        self._apply_camera_preempted_ui(msg.camera_state == "preempted")
        self._update_proto_badge(msg.active_transport)
        self._populate_remote_capabilities(msg)
        if (
            not self._auto_codec_negotiated_for_session
            and self._cfg.codec_mode == "auto"
            and msg.codec_mode == "auto"
            and msg.capabilities is not None
        ):
            self._auto_codec_negotiated_for_session = True
            optimal = select_auto_codec(
                msg.capabilities.codecs,
                self._desktop_codecs,
                width=msg.width,
                height=msg.height,
                fps=msg.fps,
                active_transport=msg.active_transport,
                rejected_codecs=self._rejected_codecs,
            )
            if optimal != self._active_codec:
                self._server.send_control(ControlCommand.set_codec("auto", optimal))
        if self._cfg.aspect_mode == "match_input" and msg.fps > 0:
            src = self._canvas._active_source_size()
            self._sync_output_to_input(
                src_w=src[0] if src is not None else None,
                src_h=src[1] if src is not None else None,
                input_fps=msg.fps,
            )
        self._status_left.setText(
            f"已连接: {msg.device} ({msg.width}x{msg.height} @ {msg.fps}fps {msg.active_transport.upper()})"
        )
        logger.info(
            "[FIELD] HELLO device=%s res=%dx%d@%dfps codec=%s(%s) transport=%s(%s) br=%dkbps caps_codecs=%s decoder=%s",
            msg.device,
            msg.width,
            msg.height,
            msg.fps,
            self._active_codec,
            msg.codec_mode,
            msg.active_transport,
            msg.transport_mode,
            msg.bitrate_kbps,
            msg.capabilities.codecs if msg.capabilities else [],
            self._decoder.active_backend,
        )

    def _apply_camera_preempted_ui(self, preempted: bool) -> None:
        self._camera_preempted = preempted
        self._reacquire_cam_btn.setVisible(preempted)
        if not self._connected_device:
            return
        if preempted:
            self._conn_badge.setText("摄像头被占用 (待机测试图)")
            self._conn_badge.setObjectName("StatusBadgeWarn")
            self._status_left.setText("手机摄像头被其他应用占用，连接保持中，已自动切换至待机测试图")
        else:
            self._conn_badge.setText(f"已连接 {self._connected_device}")
            self._conn_badge.setObjectName("StatusBadgeOk")
        self._repolish(self._conn_badge)

    def _update_proto_badge(self, active_transport: str) -> None:
        self._active_transport = "udp" if active_transport == "udp" else "tcp"
        if not self._connected_device:
            self._proto_badge.setText("TCP")
            self._proto_badge.setObjectName("ProtoBadgeIdle")
        elif self._active_transport == "udp":
            self._proto_badge.setText("UDP")
            self._proto_badge.setObjectName("ProtoBadgeUdp")
        else:
            self._proto_badge.setText("TCP")
            self._proto_badge.setObjectName("ProtoBadgeTcp")
        self._repolish(self._proto_badge)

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
        self._remote_caps = caps

        self._syncing_remote_ui = True
        try:
            self._remote_res_combo.clear()
            res_list = list(caps.resolutions)
            if (msg.width, msg.height) not in res_list:
                res_list.append((msg.width, msg.height))
            for w, h in res_list:
                self._remote_res_combo.addItem(_format_res_label(w, h), (w, h))
            self._select_combo_value(self._remote_res_combo, (msg.width, msg.height))

            self._refresh_remote_fps_combo(msg.width, msg.height, msg.fps)

            self._remote_br_combo.clear()
            br_list = list(caps.bitrates_kbps)
            if msg.bitrate_kbps not in br_list:
                br_list.append(msg.bitrate_kbps)
                br_list.sort()
            for br in br_list:
                label = f"{br / 1000:.1f}M" if br % 1000 else f"{br // 1000}M"
                self._remote_br_combo.addItem(label, br)
            self._select_combo_value(self._remote_br_combo, msg.bitrate_kbps)

            self._select_combo_value(self._transport_combo, msg.transport_mode)
            self._rebuild_codec_combo(caps, msg.codec_mode, msg.codec)
            self._abr_check.setChecked(msg.bitrate_mode == "auto")
            self._remote_active_br_kbps = msg.active_bitrate_kbps or msg.bitrate_kbps
            self._live_br_lbl.setText(f"{self._remote_active_br_kbps / 1000:.1f} Mbps")

            self._remote_zoom_min = max(0.3, float(caps.zoom_min))
            self._remote_zoom_max = max(self._remote_zoom_min, float(caps.zoom_max))
            self._rebuild_zoom_preset_buttons(caps.zoom_presets)
            self._sync_zoom_ui(msg.zoom)
            self._update_remote_rot_ui(msg.rotation_mode, msg.rotation)

            self._torch_btn.setEnabled(caps.has_flash)
            self._torch_btn.setChecked(msg.torch)
            self._torch_btn.setIcon(
                load_icon("flash-on" if msg.torch else "flash-off", "#FFFFFF" if msg.torch else "#E2E8F0", 16)
            )

            lens_label = "后置摄像头" if msg.facing == "back" else "前置摄像头"
            self._remote_info_lbl.setText(
                f"当前镜头: {lens_label} | 变焦 {self._remote_zoom_min:g}x~{self._remote_zoom_max:g}x"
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
        self._proto_badge.setText("TCP")
        self._proto_badge.setObjectName("ProtoBadgeIdle")
        self._repolish(self._proto_badge)
        self._rtt_badge.setText("--ms")
        self._rtt_badge.setStyleSheet("color: #64748B; font-weight: 700; font-family: Consolas, monospace;")
        self._loss_badge.setText("--%")
        self._loss_badge.setStyleSheet("color: #64748B; font-weight: 700; font-family: Consolas, monospace;")
        self._live_br_lbl.setText("-- Mbps")

    def _update_link_metrics_ui(self, rtt_ms: int, loss_pct: float) -> None:
        if rtt_ms >= 0:
            rtt_color = "#22C55E" if rtt_ms < 40 else ("#F59E0B" if rtt_ms <= 120 else "#EF4444")
            self._rtt_badge.setText(f"{rtt_ms}ms")
            self._rtt_badge.setStyleSheet(f"color: {rtt_color}; font-weight: 700; font-family: Consolas, monospace;")

        # Combine sender congestion drop rate with real UDP receiver loss when on UDP
        eff_loss = max(loss_pct, self._server.udp_loss_pct) if self._active_transport == "udp" else loss_pct
        if eff_loss >= 0.0:
            loss_color = "#22C55E" if eff_loss < 1.0 else ("#F59E0B" if eff_loss <= 5.0 else "#EF4444")
            self._loss_badge.setText(f"{eff_loss:.1f}%")
            self._loss_badge.setStyleSheet(f"color: {loss_color}; font-weight: 700; font-family: Consolas, monospace;")

    def _on_status(self, st: StatusMessage) -> None:
        self._latest_rtt_ms = st.rtt_ms
        self._latest_loss_pct = st.loss_pct
        self._update_proto_badge(st.active_transport)
        self._update_link_metrics_ui(st.rtt_ms, st.loss_pct)
        self._apply_camera_preempted_ui(st.camera_state == "preempted")

        if st.active_bitrate_kbps > 0:
            self._remote_active_br_kbps = st.active_bitrate_kbps
            prefix = "ABR " if st.bitrate_mode == "auto" else ""
            self._live_br_lbl.setText(f"{prefix}{st.active_bitrate_kbps / 1000:.1f} Mbps")

        self._syncing_remote_ui = True
        try:
            if not self._is_remote_guarded("torch"):
                self._torch_btn.setChecked(st.torch)
                self._torch_btn.setIcon(
                    load_icon("flash-on" if st.torch else "flash-off", "#FFFFFF" if st.torch else "#E2E8F0", 16)
                )
            if not self._is_remote_guarded("rotation"):
                self._update_remote_rot_ui(st.rotation_mode, st.rotation)
            if not self._is_remote_guarded("zoom"):
                self._sync_zoom_ui(st.zoom)
            if not self._is_remote_guarded("transport"):
                self._select_combo_value(self._transport_combo, st.transport_mode)
            if not self._is_remote_guarded("bitrate_mode"):
                self._abr_check.setChecked(st.bitrate_mode == "auto")
            if not self._is_remote_guarded("stream_config"):
                if st.width > 0 and st.height > 0:
                    self._source_res_text = f"{st.width}x{st.height}"
                    self._select_combo_value(self._remote_res_combo, (st.width, st.height))
                if st.target_fps > 0:
                    self._source_target_fps = int(st.target_fps)
                    self._select_combo_value(self._remote_fps_combo, st.target_fps)
                if st.bitrate_kbps > 0:
                    self._select_combo_value(self._remote_br_combo, st.bitrate_kbps)
        finally:
            self._syncing_remote_ui = False

        if st.target_fps > 0 and self._cfg.aspect_mode == "match_input":
            self._sync_output_to_input(input_fps=st.target_fps)

    def _on_error(self, message: str) -> None:
        logger.warning("[FIELD] Stream error: %s", message)
        self._status_left.setText(f"流警告: {message}")

    # ------------------------------------------------------------------ Remote Phone Commands
    def _refresh_remote_fps_combo(self, width: int, height: int, preferred_fps: int) -> None:
        caps = self._remote_caps
        fps_list = caps.fps_for_resolution(width, height) if caps else [preferred_fps]
        if preferred_fps not in fps_list and preferred_fps > 0:
            # Clamp to highest valid <= preferred when user switched resolution; include if reported by phone
            if self._syncing_remote_ui:
                fps_list = sorted({*fps_list, preferred_fps})
            else:
                lower = [f for f in fps_list if f <= preferred_fps]
                preferred_fps = max(lower) if lower else fps_list[-1]
        self._remote_fps_combo.blockSignals(True)
        self._remote_fps_combo.clear()
        for fps in fps_list:
            suffix = " (高速)" if fps > 60 else ""
            self._remote_fps_combo.addItem(f"{fps} FPS{suffix}", fps)
        self._select_combo_value(self._remote_fps_combo, preferred_fps)
        self._remote_fps_combo.blockSignals(False)

    def _on_remote_res_changed(self) -> None:
        if self._syncing_remote_ui or not self._connected_device:
            return
        res = self._remote_res_combo.currentData()
        if not res:
            return
        cur_fps = int(self._remote_fps_combo.currentData() or 30)
        self._refresh_remote_fps_combo(res[0], res[1], cur_fps)
        self._on_remote_stream_config_changed()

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

    def _rebuild_codec_combo(self, caps: DeviceCapabilities, codec_mode: str, active_codec: str) -> None:
        options = build_codec_intersection(
            caps.codecs,
            self._desktop_codecs,
            rejected_codecs=self._rejected_codecs,
        )
        auto_choice = select_auto_codec(
            caps.codecs,
            self._desktop_codecs,
            rejected_codecs=self._rejected_codecs,
        )
        self._codec_combo.blockSignals(True)
        try:
            self._codec_combo.clear()
            self._codec_combo.addItem(f"自动 (优选 {auto_choice.upper()})", ("auto", auto_choice))
            model = self._codec_combo.model()
            for opt in options:
                self._codec_combo.addItem(opt.label, ("manual", opt.name))
                row_idx = self._codec_combo.count() - 1
                if hasattr(model, "item"):
                    item = model.item(row_idx)
                    if item is not None:
                        item.setEnabled(opt.enabled)
                        if opt.reason:
                            item.setToolTip(opt.reason)
            if codec_mode == "auto":
                self._codec_combo.setCurrentIndex(0)
            else:
                self._select_combo_value(self._codec_combo, ("manual", active_codec))
        finally:
            self._codec_combo.blockSignals(False)

    def _on_codec_combo_changed(self) -> None:
        if self._syncing_remote_ui:
            return
        data = self._codec_combo.currentData()
        if not isinstance(data, tuple) or len(data) != 2:
            return
        mode, codec = str(data[0]), str(data[1])
        self._cfg.codec_mode = mode
        self._cfg.preferred_codec = codec
        if not self._connected_device:
            return
        self._mark_remote_edit("codec", 1.2)
        self._server.send_control(ControlCommand.set_codec(mode, codec))
        self._status_left.setText(f"已下发编码格式切换: {mode.upper()} -> {codec.upper()}")

    def _format_decoder_backend_text(self) -> str:
        eng_labels = {
            "rust_native": "Rust 高性能",
            "rust_sw": "Rust 软解",
            "compat_pyav": "PyAV 兼容",
        }
        eng = getattr(self._decoder, "active_engine", "rust_native")
        return f"解码后端: {eng_labels.get(eng, eng)} [{self._decoder.active_backend}]"

    def _sync_engine_combo_ui(self, engine: str) -> None:
        self._engine_combo.blockSignals(True)
        try:
            idx = self._engine_combo.findData(normalize_decoder_engine(engine))
            if idx >= 0:
                self._engine_combo.setCurrentIndex(idx)
        finally:
            self._engine_combo.blockSignals(False)

    def _on_engine_combo_changed(self) -> None:
        engine = str(self._engine_combo.currentData() or "rust_native")
        self._cfg.decoder_engine = engine
        self._hw_scale_debounce_timer.stop()
        self._active_hw_scale_spec = None
        logger.info("[FIELD] User switched decoder engine -> %s", engine)
        self._decode_worker.submit_engine(engine)
        if self._connected_device:
            self._server.send_control(ControlCommand.request_keyframe())
        self._schedule_hw_scale_reeval(immediate_clear_if_ineligible=False)
        self._status_left.setText(f"正在切换解码引擎: {self._engine_combo.currentText()}...")

    def _on_nvdec_hw_scale_toggled(self, checked: bool) -> None:
        self._cfg.nvdec_hw_scale = "auto" if checked else "off"
        if not checked:
            self._clear_hw_scale_immediately(request_kf=True)
            self._status_left.setText("已关闭 NVIDIA NVDEC 硬件裁缩快路径，使用 Rust 全帧多核渲染")
        else:
            self._schedule_hw_scale_reeval(immediate_clear_if_ineligible=True)
            self._status_left.setText("已启用 NVIDIA NVDEC 硬件裁缩快路径 (画面稳定 1.2s 自动介入)")

    def _compute_desired_hw_scale_spec(self) -> HwScaleSpec | None:
        src_w, src_h = self._stream_source_size
        if src_w < 64 or src_h < 64:
            return None
        with self._transform_lock:
            cfg_copy = TransformConfig(
                crop=self._transform.crop,
                rotation_deg=self._transform.rotation_deg,
                mirror_h=self._transform.mirror_h,
                fit_mode=self._transform.fit_mode,
                out_width=self._transform.out_width,
                out_height=self._transform.out_height,
            )
        return compute_nvdec_hw_scale_spec(
            src_w,
            src_h,
            cfg_copy,
            stream_rotation=self._last_stream_rotation,
            in_edit_view=not self._out_mode_btn.isChecked(),
            nvdec_hw_scale_pref=str(self._cfg.nvdec_hw_scale or "auto"),
            supports_hw_scale=bool(getattr(self._decoder, "supports_hw_crop_resize", False)),
        )

    def _clear_hw_scale_immediately(self, request_kf: bool = True) -> None:
        if hasattr(self, "_hw_scale_debounce_timer"):
            self._hw_scale_debounce_timer.stop()
        was_active = self._active_hw_scale_spec is not None or bool(
            getattr(self._decoder, "is_hw_scale_active", False)
        )
        self._active_hw_scale_spec = None
        if was_active:
            self._decode_worker.submit_hw_scale(None)
            if request_kf and self._connected_device:
                self._server.send_control(ControlCommand.request_keyframe())
            logger.info("[FIELD] NVDEC hw_scale cleared immediately -> Phase 1 full-frame")

    def _schedule_hw_scale_reeval(self, *, immediate_clear_if_ineligible: bool = True) -> None:
        if not hasattr(self, "_hw_scale_debounce_timer"):
            return
        desired = self._compute_desired_hw_scale_spec()
        if desired is None:
            if immediate_clear_if_ineligible:
                self._clear_hw_scale_immediately(request_kf=True)
            else:
                self._hw_scale_debounce_timer.stop()
            return
        if desired == self._active_hw_scale_spec:
            self._hw_scale_debounce_timer.stop()
            return
        self._hw_scale_debounce_timer.start()

    def _apply_nvdec_hw_scale_if_eligible(self) -> None:
        desired = self._compute_desired_hw_scale_spec()
        if desired == self._active_hw_scale_spec:
            return
        self._active_hw_scale_spec = desired
        self._decode_worker.submit_hw_scale(desired)
        if self._connected_device:
            self._server.send_control(ControlCommand.request_keyframe())
        logger.info("[FIELD] NVDEC hw_scale debounced apply -> %s", desired)

    def _on_engine_fallback_from_worker(self, prev_engine: str, next_engine: str, reason: str) -> None:
        self.sig_engine_fallback.emit(prev_engine, next_engine, reason)

    def _on_engine_fallback_triggered(self, prev_engine: str, next_engine: str, reason: str) -> None:
        self._sync_engine_combo_ui(next_engine)
        self._decoder_backend_lbl.setText(self._format_decoder_backend_text())
        if self._connected_device:
            self._server.send_control(ControlCommand.request_keyframe())
        self._status_left.setText(f"解码引擎 {prev_engine} 异常，已自动降级为 {next_engine} ({reason})")

    def _on_transport_mode_changed(self) -> None:
        if self._syncing_remote_ui:
            return
        mode = str(self._transport_combo.currentData() or "auto")
        self._cfg.transport_mode = mode
        if not self._connected_device:
            return
        self._mark_remote_edit("transport", 1.0)
        self._server.send_control(ControlCommand.set_transport_mode(mode))
        self._status_left.setText(f"已切换传输协议模式: {mode.upper()}")

    def _on_abr_toggled(self, checked: bool) -> None:
        if self._syncing_remote_ui or not self._connected_device:
            return
        br = int(self._remote_br_combo.currentData() or 6000)
        mode = "auto" if checked else "manual"
        self._mark_remote_edit("bitrate_mode", 1.0)
        self._server.send_control(ControlCommand.set_bitrate_mode(mode, br))
        self._status_left.setText("已开启自动动态码率 (ABR)" if checked else f"已切换为固定码率 {br // 1000}M")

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
        self._torch_btn.setIcon(
            load_icon("flash-on" if checked else "flash-off", "#FFFFFF" if checked else "#E2E8F0", 16)
        )
        self._server.send_control(ControlCommand.set_torch(checked))

    # ------------------------------------------------------------------ Transform & Virtual Camera
    def _on_crop_changed(self, crop: CropRect) -> None:
        with self._transform_lock:
            self._transform.crop = crop
        self._cfg.crop_x, self._cfg.crop_y = crop.x, crop.y
        self._cfg.crop_w, self._cfg.crop_h = crop.w, crop.h
        self._last_rendered_seq = -1
        self._schedule_hw_scale_reeval(immediate_clear_if_ineligible=True)

    def _on_aspect_combo_changed(self) -> None:
        mode = str(self._aspect_combo.currentData())
        self._select_aspect_mode(mode, adjust_now=True)

    def _on_fit_changed(self) -> None:
        fit = str(self._fit_combo.currentData())
        self._cfg.fit_mode = fit
        with self._transform_lock:
            self._transform.fit_mode = "stretch" if fit == "stretch" else "letterbox"
        self._last_rendered_seq = -1
        self._schedule_hw_scale_reeval(immediate_clear_if_ineligible=True)

    def _on_rotate_clicked(self) -> None:
        with self._transform_lock:
            self._transform.rotation_deg = (self._transform.rotation_deg + 90) % 360
            rot = self._transform.rotation_deg
        self._cfg.rotation_deg = rot
        self._rotate_btn.setText(f"本地旋转 ({rot}°)" if rot else "本地旋转 90°")
        self._last_rendered_seq = -1
        self._schedule_hw_scale_reeval(immediate_clear_if_ineligible=True)

    def _on_mirror_toggled(self, checked: bool) -> None:
        self._cfg.mirror_h = checked
        with self._transform_lock:
            self._transform.mirror_h = checked
        self._last_rendered_seq = -1
        self._schedule_hw_scale_reeval(immediate_clear_if_ineligible=True)

    def _on_vcam_mirror_toggled(self, checked: bool) -> None:
        self._cfg.vcam_mirror_h = bool(checked)
        with self._transform_lock:
            self._vcam_mirror_h = bool(checked)
        self._status_left.setText(
            "已开启虚拟摄像头独立镜像（仅虚拟摄像头输出镜像，预览与 OBS 保持正常）"
            if checked
            else "已关闭虚拟摄像头独立镜像（输出与桌面端预览方向一致）"
        )

    def _on_eco_toggled(self, checked: bool) -> None:
        self._cfg.eco_preview_fps = checked
        self._update_preview_timer_interval()

    def _update_preview_timer_interval(self) -> None:
        self._ui_timer.setInterval(50 if self._cfg.eco_preview_fps else 28)

    def _on_output_preset_changed(self) -> None:
        if self._syncing_res_ui:
            return
        data = self._res_combo.currentData()
        if data == CUSTOM_RES_TAG:
            self._custom_res_row_widget.setVisible(True)
            return
        if not data:
            return
        self._custom_res_row_widget.setVisible(False)
        w, h = data
        self._custom_w_spin.setValue(w)
        self._custom_h_spin.setValue(h)
        self._commit_output_resolution(w, h, reopen_if_running=False)

    def _on_apply_custom_resolution(self) -> None:
        w = _align_even_res(self._custom_w_spin.value())
        h = _align_even_res(self._custom_h_spin.value())
        self._custom_w_spin.setValue(w)
        self._custom_h_spin.setValue(h)
        self._commit_output_resolution(w, h, reopen_if_running=True)
        self._status_left.setText(f"已应用自定义虚拟摄像头分辨率: {w}x{h}")

    def _current_target_output_size(self) -> tuple[int, int]:
        data = self._res_combo.currentData()
        if data == CUSTOM_RES_TAG or not isinstance(data, tuple):
            return _align_even_res(self._custom_w_spin.value()), _align_even_res(self._custom_h_spin.value())
        return _align_even_res(data[0]), _align_even_res(data[1])

    def _toggle_vcam(self) -> None:
        if self._vcam_running:
            self._stop_vcam()
            return

        w, h = self._current_target_output_size()
        fps = int(self._fps_combo.currentData())
        backend = str(self._backend_combo.currentData())

        self._commit_output_resolution(w, h, reopen_if_running=False)
        self._cfg.out_fps = fps
        self._cfg.preferred_backend = backend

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
        res_warn = backend_resolution_warning(self._vcam._backend_name or backend, w, h)
        if res_warn:
            self._vcam_status_lbl.setText(f"输出中: {dev_info} | {w}x{h}@{fps}fps\n提示: {res_warn}")
            self._status_left.setText(res_warn)
        else:
            self._vcam_status_lbl.setText(f"输出中: {dev_info} | {w}x{h}@{fps}fps")
        if self._vcam_mf_uac_btn is not None:
            self._vcam_mf_uac_btn.setVisible(self._vcam.uses_mf_channel and not self._vcam.is_mf_attached)
        self._res_combo.setEnabled(False)
        self._custom_w_spin.setEnabled(False)
        self._custom_h_spin.setEnabled(False)
        self._apply_custom_res_btn.setEnabled(False)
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
        if self._vcam_mf_uac_btn is not None:
            self._vcam_mf_uac_btn.setVisible(False)
        self._res_combo.setEnabled(True)
        self._custom_w_spin.setEnabled(True)
        self._custom_h_spin.setEnabled(True)
        self._apply_custom_res_btn.setEnabled(True)
        self._fps_combo.setEnabled(True)
        self._backend_combo.setEnabled(True)

    def _vcam_push_loop(self, out_w: int, out_h: int, fps: int) -> None:
        idle_black_rgb = np.zeros((out_h, out_w, 3), dtype=np.uint8)
        idle_frame = convert_rgb_to_vcam_format(idle_black_rgb, self._vcam.pixel_format)
        while self._vcam_running and self._vcam.is_open:
            if self._camera_preempted:
                out_frame = render_standby_frame(out_w, out_h)
            else:
                with self._transform_lock:
                    cfg = TransformConfig(
                        crop=self._transform.crop,
                        rotation_deg=self._transform.rotation_deg,
                        mirror_h=self._transform.mirror_h,
                        fit_mode=self._transform.fit_mode,
                        out_width=out_w,
                        out_height=out_h,
                    )
                    vcam_mirror = self._vcam_mirror_h
                vcam_cfg = apply_output_mirror_to_config(cfg, vcam_mirror)
                _, out_frame = self._frame_hub.get_output_for_vcam(vcam_cfg, self._vcam.pixel_format)
                if out_frame is None:
                    out_frame = idle_frame
            try:
                self._vcam.send(out_frame)
                self._vcam.sleep_until_next_frame()
            except Exception as exc:
                logger.warning("Virtual camera send loop error: %s", exc)
                time.sleep(1.0 / max(1, fps))

    # ------------------------------------------------------------------ OBS Capture (Windowless Stream & Opt-In Clean Feed)
    def _on_obs_raw_subscriber_connected(self) -> None:
        if self._server.connected_peer:
            self._server.send_control(ControlCommand.request_keyframe())

    def _snapshot_output_transform(self) -> TransformConfig:
        with self._transform_lock:
            return TransformConfig(
                crop=self._transform.crop,
                rotation_deg=self._transform.rotation_deg,
                mirror_h=self._transform.mirror_h,
                fit_mode=self._transform.fit_mode,
                out_width=self._transform.out_width,
                out_height=self._transform.out_height,
            )

    def _render_current_output_frame_with_seq(self) -> tuple[int, np.ndarray | None]:
        base_cfg = self._snapshot_output_transform()
        if self._camera_preempted:
            return -2, render_standby_frame(base_cfg.out_width, base_cfg.out_height)
        return self._frame_hub.get_output_rgb(base_cfg)

    def _render_current_output_nv12_with_seq(self) -> tuple[int, tuple[int, int], np.ndarray | None]:
        base_cfg = self._snapshot_output_transform()
        dims = (base_cfg.out_width, base_cfg.out_height)
        if self._camera_preempted:
            standby = render_standby_frame(dims[0], dims[1])
            return -2, dims, convert_rgb_to_vcam_format(standby, "nv12")
        seq, nv12 = self._frame_hub.get_output_for_vcam(base_cfg, "nv12")
        return seq, dims, nv12

    def _render_current_output_frame(self) -> np.ndarray | None:
        _, out_rgb = self._render_current_output_frame_with_seq()
        return out_rgb

    def _on_obs_mode_changed(self) -> None:
        mode = str(self._obs_mode_combo.currentData() or "cropped_mjpg")
        self._cfg.obs_stream_mode = mode
        if self._obs_server.is_running:
            url = self._obs_server.url_for(mode)
            hint = " | OBS媒体源请设网络缓存=0MB" if mode in ("raw_ts", "cropped_ts") else ""
            self._obs_status_lbl.setText(f"拉流就绪: {url}{hint}")

    def _toggle_obs_stream_server(self) -> None:
        if self._obs_server.is_running:
            self._obs_server.stop()
            self._obs_stream_btn.setChecked(False)
            self._obs_stream_btn.setText("后台拉流(不弹窗)")
            self._obs_port_spin.setEnabled(True)
            self._obs_status_lbl.setText("未开启 | OBS 媒体源请取消「本地文件」并将「网络缓存」设为 0 MB")
            return

        port = int(self._obs_port_spin.value())
        try:
            bound = self._obs_server.start(port=port)
        except OSError as exc:
            self._obs_stream_btn.setChecked(False)
            QMessageBox.warning(self, "OBS 拉流端口占用", f"无法监听 127.0.0.1:{port}：\n{exc}")
            return

        self._cfg.obs_stream_port = bound
        mode = str(self._obs_mode_combo.currentData() or "cropped_mjpg")
        url = self._obs_server.url_for(mode)
        hint = " | OBS媒体源请设网络缓存=0MB" if mode in ("raw_ts", "cropped_ts") else ""
        self._obs_stream_btn.setChecked(True)
        self._obs_stream_btn.setText("停止后台拉流")
        self._obs_port_spin.setEnabled(False)
        self._obs_status_lbl.setText(f"拉流就绪: {url}{hint}")
        self._status_left.setText(f"OBS 后台拉流已启动（无额外窗口）: {url}")

    def _copy_obs_stream_url(self) -> None:
        if not self._obs_server.is_running:
            self._toggle_obs_stream_server()
            if not self._obs_server.is_running:
                return
        mode = str(self._obs_mode_combo.currentData() or "cropped_mjpg")
        url = self._obs_server.url_for(mode)
        QGuiApplication.clipboard().setText(url)
        self._status_left.setText(f"已复制 OBS 拉流地址: {url}")

    @staticmethod
    def _backend_display_label(code: str) -> str:
        if code == "vcam":
            return "vcam (经典 FrameVCam)"
        if code == "vcam_mf":
            return "vcam_mf (Win11 MF)"
        return code

    def _refresh_backend_combo(self) -> None:
        current = str(self._backend_combo.currentData() or self._cfg.preferred_backend or "auto")
        self._backend_combo.blockSignals(True)
        try:
            self._backend_combo.clear()
            self._backend_combo.addItem("自动", "auto")
            for b in detect_available_backends():
                self._backend_combo.addItem(self._backend_display_label(b), b)
            idx = self._backend_combo.findData(current)
            self._backend_combo.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self._backend_combo.blockSignals(False)

    def _on_toggle_vcam_native_driver(self) -> None:
        if is_vcam_native_driver_registered():
            ok, msg = unregister_vcam_native_driver(elevated=True)
        else:
            ok, msg = register_vcam_native_driver(elevated=True)
        self._status_left.setText(msg.splitlines()[0])
        self._refresh_backend_combo()
        if self._vcam_drv_reg_btn is not None:
            self._vcam_drv_reg_btn.setText(
                "卸载经典驱动" if is_vcam_native_driver_registered() else "注册经典驱动 (DirectShow)"
            )
        if not ok:
            QMessageBox.warning(self, "FrameVCam 经典驱动操作失败", msg)
        else:
            QMessageBox.information(self, "FrameVCam 经典驱动", msg)

    def _on_toggle_vcam_mf_driver(self) -> None:
        if is_vcam_mf_driver_registered():
            ok, msg = unregister_vcam_mf_driver(elevated=True)
        else:
            ok, msg = register_vcam_mf_driver(elevated=True)
        self._status_left.setText(msg.splitlines()[0])
        self._refresh_backend_combo()
        if self._vcam_mf_reg_btn is not None:
            self._vcam_mf_reg_btn.setText(
                "卸载 Win11 MF" if is_vcam_mf_driver_registered() else "注册 Win11 原生驱动 (MF)"
            )
        if not ok:
            QMessageBox.warning(self, "Windows 11 原生驱动 (MF) 操作失败", msg)
        else:
            QMessageBox.information(self, "Windows 11 原生驱动 (MF)", msg)

    def _on_vcam_mf_uac_fallback(self) -> None:
        if not self._vcam_running or not self._vcam.uses_mf_channel:
            return
        ok, msg = ensure_mf_global_shm_via_uac(on_ready=self._vcam.attach_mf_now)
        self._status_left.setText(msg.splitlines()[0])
        if self._vcam_mf_uac_btn is not None:
            self._vcam_mf_uac_btn.setVisible(self._vcam_running and self._vcam.uses_mf_channel and not self._vcam.is_mf_attached)
        if not ok:
            QMessageBox.warning(self, "UAC 预建 MF 纯内存通道失败", msg)

    def _on_toggle_obs_plugin_install(self) -> None:
        dlg = ObsPluginDialog(self)
        dlg.exec()
        if dlg.last_message:
            self._status_left.setText(dlg.last_message.splitlines()[0])
        self._obs_plugin_btn.setText(
            "管理 OBS 插件 (已装)" if is_obs_plugin_installed() else "安装 OBS 插件"
        )

    def _toggle_obs_shm_direct(self) -> None:
        if self._obs_shm_running:
            self._stop_obs_shm_direct()
            return
        rc = get_rust_core()
        if rc is None or not hasattr(rc, "RustShmVideoWriter"):
            self._obs_shm_btn.setChecked(False)
            QMessageBox.warning(self, "OBS 插件直连不可用", "当前环境未加载 Rust 共享内存内核 (vcam_core)。")
            return
        try:
            self._obs_shm_writer = rc.RustShmVideoWriter(VCAM_DEFAULT_SHM_CHANNEL)
        except Exception as exc:
            self._obs_shm_btn.setChecked(False)
            QMessageBox.warning(self, "共享内存初始化失败", str(exc))
            return

        self._obs_shm_running = True
        self._obs_shm_thread = threading.Thread(
            target=self._obs_shm_push_loop,
            name="vcam-obs-shm-writer",
            daemon=True,
        )
        self._obs_shm_thread.start()
        self._obs_shm_btn.setChecked(True)
        self._obs_shm_btn.setText("停止插件直连")
        self._obs_status_lbl.setText(
            f"共享内存直连运行中 ({VCAM_DEFAULT_SHM_CHANNEL}) | 请在 OBS 来源中添加「FrameVCam Direct (Shared Memory)」"
        )
        self._status_left.setText(f"OBS 共享内存直连已启动 ({VCAM_DEFAULT_SHM_CHANNEL})")

    def _stop_obs_shm_direct(self) -> None:
        self._obs_shm_running = False
        if self._obs_shm_thread is not None:
            self._obs_shm_thread.join(timeout=1.5)
            self._obs_shm_thread = None
        if self._obs_shm_writer is not None:
            try:
                self._obs_shm_writer.set_inactive()
            except Exception:
                pass
            self._obs_shm_writer = None
        self._obs_shm_btn.setChecked(False)
        self._obs_shm_btn.setText("插件直连 (共享内存 <3ms)")
        if not self._obs_server.is_running:
            self._obs_status_lbl.setText("未开启 | OBS 媒体源请取消「本地文件」并将「网络缓存」设为 0 MB")

    def _obs_shm_push_loop(self) -> None:
        last_seq = -1
        while self._obs_shm_running and self._obs_shm_writer is not None:
            cur_seq, has_frame = self._frame_hub.wait_for_frame(last_seq, 0.15)
            if not self._obs_shm_running:
                break
            if not has_frame and not self._camera_preempted:
                if last_seq >= 0:
                    try:
                        self._obs_shm_writer.set_inactive()
                    except Exception:
                        pass
                    last_seq = -1
                continue
            if cur_seq == last_seq and not self._camera_preempted:
                continue
            seq, dims, nv12 = self._render_current_output_nv12_with_seq()
            if nv12 is None or dims[0] < 16 or dims[1] < 16:
                continue
            try:
                flat = np.ascontiguousarray(nv12, dtype=np.uint8).reshape(-1)
                self._obs_shm_writer.write_frame(
                    flat,
                    int(dims[0]),
                    int(dims[1]),
                    max(15, int(self._cfg.out_fps)),
                    1,
                    "nv12",
                    0,
                    False,
                    time.monotonic_ns(),
                )
                last_seq = seq
            except Exception as exc:
                logger.debug("OBS SHM push warning: %s", exc)
                time.sleep(0.02)

    def _toggle_clean_feed_window(self) -> None:
        if self._clean_feed_win is not None and self._clean_feed_win.isVisible():
            self._clean_feed_win.close()
            return
        with self._transform_lock:
            ow, oh = self._transform.out_width, self._transform.out_height
        win = CleanFeedWindow(width=ow, height=oh)
        win.window_closed.connect(self._on_clean_feed_closed)
        self._clean_feed_win = win
        win.show()
        self._clean_feed_btn.setChecked(True)
        self._last_rendered_seq = -1
        self._status_left.setText("已打开纯净输出窗口 (FrameVCam Clean Feed)，双击可切换无边框")

    def _on_clean_feed_closed(self) -> None:
        self._clean_feed_win = None
        self._clean_feed_btn.setChecked(False)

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
        self._sim_btn.setText("停止本地模拟")
        self._sim_btn.setIcon(load_icon("stop", "#E2E8F0", 15))

    def _stop_synthetic_stream(self) -> None:
        if self._synthetic is not None:
            self._synthetic.stop()
            self._synthetic = None
        self._sim_btn.setText("本地模拟推流")
        self._sim_btn.setIcon(load_icon("play-arrow", "#E2E8F0", 15))

    # ------------------------------------------------------------------ Preview Timer & Shutdown
    def _on_ui_tick(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_fps_ts
        if elapsed >= 1.0:
            self._rx_fps = self._rx_frame_count / elapsed
            self._rx_frame_count = 0
            self._last_fps_ts = now
            self._latest_rx_mbps = self._server.pop_rx_bitrate_mbps(elapsed)
            proto = self._active_transport.upper() if self._connected_device else "-"
            self._decoder_backend_lbl.setText(self._format_decoder_backend_text())
            if self._vcam_mf_uac_btn is not None:
                self._vcam_mf_uac_btn.setVisible(
                    self._vcam_running and self._vcam.uses_mf_channel and not self._vcam.is_mf_attached
                )
            self._status_right.setText(
                f"来源: {self._source_res_text} | {proto} {self._active_codec.upper()} | "
                f"{self._latest_rx_mbps:.1f}Mbps | FPS: {self._rx_fps:.1f}"
            )
            if self._telemetry is not None:
                dec_snap = self._decode_worker.perf_snapshot()
                hub_snap = self._frame_hub.perf_snapshot()
                with self._transform_lock:
                    out_res = f"{self._transform.out_width}x{self._transform.out_height}"
                self._telemetry.record(
                    {
                        "device": self._connected_device,
                        "transport": self._active_transport,
                        "codec": self._active_codec,
                        "decoder_engine": getattr(self._decoder, "active_engine", "rust_native"),
                        "decoder_backend": self._decoder.active_backend,
                        "nvdec_hw_scale_active": bool(getattr(self._decoder, "is_hw_scale_active", False)),
                        "rust_enabled": rust_enabled(),
                        "source_res": self._source_res_text,
                        "source_target_fps": self._source_target_fps,
                        "out_res": out_res,
                        "rx_fps": round(self._rx_fps, 2),
                        "rx_bitrate_mbps": self._latest_rx_mbps,
                        "rtt_ms": self._latest_rtt_ms,
                        "sender_loss_pct": self._latest_loss_pct,
                        "udp_loss_pct": self._server.udp_loss_pct,
                        "vcam_open": self._vcam.is_open,
                        "vcam_pix_fmt": self._vcam.pixel_format if self._vcam.is_open else "",
                        **dec_snap,
                        **hub_snap,
                    }
                )

        if self._camera_preempted:
            with self._transform_lock:
                ow, oh = self._transform.out_width, self._transform.out_height
            standby = render_standby_frame(ow, oh, phase_sec=now)
            self._canvas.set_frame(standby, is_source_frame=False)
            if self._clean_feed_win is not None and self._clean_feed_win.isVisible():
                self._clean_feed_win.set_frame(standby)
            return

        seq, raw_size, stream_rot, _hw_pre_cropped, hw_pre_resized = self._frame_hub.latest_meta_ext()
        if not self._connected_device and raw_size is None:
            if self._canvas.has_frame:
                self._canvas.set_frame(None)
            if self._clean_feed_win is not None and self._clean_feed_win._qimage is not None:
                self._clean_feed_win.set_frame(None)
            self._last_rendered_seq = -1
            return
        if raw_size is None or seq == self._last_rendered_seq:
            return
        self._last_rendered_seq = seq

        if not hw_pre_resized and raw_size != self._stream_source_size:
            self._stream_source_size = raw_size
            self._schedule_hw_scale_reeval(immediate_clear_if_ineligible=False)
        if stream_rot != self._last_stream_rotation:
            self._last_stream_rotation = stream_rot
            self._schedule_hw_scale_reeval(immediate_clear_if_ineligible=True)

        true_src_w, true_src_h = (
            self._stream_source_size
            if (hw_pre_resized and self._stream_source_size != (0, 0))
            else raw_size
        )
        with self._transform_lock:
            local_rot = self._transform.rotation_deg
            mirror_h = self._transform.mirror_h
            base_cfg = TransformConfig(
                crop=self._transform.crop,
                rotation_deg=local_rot,
                mirror_h=mirror_h,
                fit_mode=self._transform.fit_mode,
                out_width=self._transform.out_width,
                out_height=self._transform.out_height,
            )

        total_rot = (local_rot + stream_rot) % 360
        eff_w, eff_h = (true_src_h, true_src_w) if ((total_rot // 90) % 2 == 1) else (true_src_w, true_src_h)
        if self._cfg.aspect_mode == "match_input":
            self._sync_output_to_input(eff_w, eff_h, self._source_target_fps or None)

        need_clean_feed = self._clean_feed_win is not None and self._clean_feed_win.isVisible()
        out_img = None
        if self._out_mode_btn.isChecked() or need_clean_feed:
            _, out_img = self._frame_hub.get_output_rgb(base_cfg)
        if need_clean_feed and out_img is not None:
            self._clean_feed_win.set_frame(out_img)

        if self._out_mode_btn.isChecked() and out_img is not None:
            self._canvas.set_frame(out_img, is_source_frame=False)
        else:
            _, display = self._frame_hub.get_oriented_preview(local_rot, mirror_h)
            if display is not None:
                self._canvas.set_frame(
                    display,
                    is_source_frame=True,
                    logical_source_size=(eff_w, eff_h),
                )

    @staticmethod
    def _repolish(*widgets: QWidget) -> None:
        for w in widgets:
            w.style().unpolish(w)
            w.style().polish(w)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._ui_timer.stop()
        self._zoom_throttle_timer.stop()
        self._hw_scale_debounce_timer.stop()
        if self._clean_feed_win is not None:
            self._clean_feed_win.close()
            self._clean_feed_win = None
        self._adb_monitor.stop()
        self._stop_obs_shm_direct()
        self._obs_server.stop()
        self._stop_synthetic_stream()
        self._stop_vcam()
        self._server.stop()
        self._decode_worker.stop()
        self._decoder.close()
        try:
            save_config(self._cfg)
        except OSError:
            pass
        super().closeEvent(event)
