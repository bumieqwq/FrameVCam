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
from PySide6.QtGui import QCloseEvent, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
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
    PendingApproval,
    SecurityManager,
    VcamTcpServer,
    allow_port_windows_uac,
    diagnose_firewall,
    generate_ephemeral_client_identity,
    get_network_interfaces,
    list_adb_devices,
    setup_usb_reverse,
)
from vcam_desktop.net.obs_plugin_installer import (
    is_obs_plugin_installed,
)
from vcam_desktop.net.obs_stream_server import ObsStreamServer
from vcam_desktop.protocol import (
    ControlCommand,
    DeviceCapabilities,
    HelloMessage,
    StatusMessage,
    format_host_port,
)
from vcam_desktop.ui.clean_feed_window import CleanFeedWindow
from vcam_desktop.ui.crop_canvas import CropCanvas
from vcam_desktop.ui.i18n import (
    backend_label,
    codec_option_short_label,
    codec_short_name,
    decoder_backend_text,
    normalize_lang,
    tr,
)
from vcam_desktop.ui.icons import load_app_icon, load_icon
from vcam_desktop.ui.obs_plugin_dialog import ObsPluginDialog
from vcam_desktop.ui.panels import (
    AdvancedPanel,
    CanvasToolbar,
    InspectorPanel,
    LensPanel,
    OutputPanel,
    TopBar,
)
from vcam_desktop.ui.qr_dialog import QrConnectDialog
from vcam_desktop.ui.theme import DARK_STYLESHEET, PALETTE, apply_windows_dark_titlebar
from vcam_desktop.ui.widgets import repolish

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
    sig_security_changed = Signal(object)
    sig_approval_requested = Signal(object)
    sig_pairing_state_changed = Signal()

    def __init__(
        self,
        config: AppConfig | None = None,
        telemetry_recorder: TelemetryRecorder | None = None,
    ) -> None:
        super().__init__()
        self._cfg = config or load_config()
        self._lang = normalize_lang(self._cfg.language)
        self._cfg.language = self._lang
        self._telemetry = telemetry_recorder
        self._latest_rtt_ms = -1
        self._latest_loss_pct = 0.0
        self._latest_rx_mbps = 0.0
        self._remote_facing = "back"
        self._vcam_dev_info = ""

        self.setWindowTitle(tr("app.window_title", self._lang))
        self.setWindowIcon(load_app_icon())
        self.setMinimumSize(960, 620)
        self.resize(1240, 760)
        self.setStyleSheet(DARK_STYLESHEET)
        self._theater_mode = False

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

        self._security: SecurityManager | None = None
        try:
            self._security = SecurityManager(
                on_approval_requested=self._on_approval_requested_from_server,
                on_pairing_state_changed=self.sig_pairing_state_changed.emit,
            )
        except Exception as exc:
            logger.warning("SecurityManager unavailable (vcam_core security bindings missing): %s", exc)
        self._active_security_info: dict[str, object] = {}
        self._pending_approval_queue: list[PendingApproval] = []
        self._current_approval: PendingApproval | None = None
        self._synthetic_client_spki_hex: str = ""

        self._server = VcamTcpServer(
            host="::",
            port=self._cfg.port,
            callbacks=ClientCallbacks(
                on_connected=self.sig_client_connected.emit,
                on_disconnected=self.sig_client_disconnected.emit,
                on_hello=self.sig_hello.emit,
                on_video_config=self._on_video_config,
                on_video_frame=self._on_video_frame,
                on_status=self.sig_status.emit,
                on_error=self.sig_error.emit,
                on_security_changed=self.sig_security_changed.emit,
            ),
            security_manager=self._security,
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
        self._qr_dialog: QrConnectDialog | None = None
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
        apply_windows_dark_titlebar(self)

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

    # ------------------------------------------------------------------ UI Construction (Modular Obsidian Studio)
    def _build_ui(self) -> None:
        root = QWidget(self)
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # 1. Global Top Bar
        self._top_bar = TopBar(initial_port=self._cfg.port, lang=self._lang, parent=root)
        outer.addWidget(self._top_bar)

        self._wifi_icon_label = self._top_bar.wifi_icon_label
        self._ip_combo = self._top_bar.ip_combo
        self._refresh_ip_btn = self._top_bar.refresh_ip_btn
        self._port_spin = self._top_bar.port_spin
        self._copy_btn = self._top_bar.copy_btn
        self._qr_btn = self._top_bar.qr_btn
        self._usb_btn = self._top_bar.usb_btn
        self._conn_badge = self._top_bar.conn_badge
        self._metrics_pill = self._top_bar.metrics_pill
        self._sec_badge_btn = self._top_bar.sec_badge_btn
        self._proto_badge = self._metrics_pill.proto_badge
        self._rtt_badge = self._metrics_pill.rtt_label
        self._loss_badge = self._metrics_pill.loss_label
        self._lang_btn = self._top_bar.lang_btn
        self._theater_btn = self._top_bar.theater_btn
        self._server_btn = self._top_bar.server_btn

        # 2. Main Split Body: Left Preview Stage + Right Frameless 3-Tab Inspector
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        stage = QWidget(root)
        canvas_col = QVBoxLayout(stage)
        canvas_col.setContentsMargins(0, 0, 0, 0)
        canvas_col.setSpacing(0)

        self._canvas_toolbar = CanvasToolbar(lang=self._lang, parent=stage)
        self._edit_mode_btn = self._canvas_toolbar.edit_mode_btn
        self._out_mode_btn = self._canvas_toolbar.out_mode_btn
        self._aspect_chips = self._canvas_toolbar.aspect_chips
        self._sync_crop_res_btn = self._canvas_toolbar.sync_crop_res_btn
        for mode_key, chip in self._aspect_chips.items():
            chip.clicked.connect(lambda _c=False, k=mode_key: self._select_aspect_mode(k))
        canvas_col.addWidget(self._canvas_toolbar)

        # Non-blocking Click-to-Approve verification banner (hidden unless a phone knocks)
        self._approval_banner = QFrame(stage)
        self._approval_banner.setObjectName("Card")
        ab_layout = QHBoxLayout(self._approval_banner)
        ab_layout.setContentsMargins(12, 8, 12, 8)
        ab_layout.setSpacing(10)
        self._approve_icon_lbl = QLabel(self._approval_banner)
        self._approve_icon_lbl.setPixmap(load_icon("verified-user-outline", PALETTE["warn_text"], 20).pixmap(20, 20))
        ab_layout.addWidget(self._approve_icon_lbl)
        ab_text_col = QVBoxLayout()
        ab_text_col.setSpacing(2)
        self._approve_title_lbl = QLabel(self._approval_banner)
        self._approve_title_lbl.setObjectName("DialogTitle")
        self._approve_sub_lbl = QLabel(self._approval_banner)
        self._approve_sub_lbl.setObjectName("MonoValue")
        self._approve_warn_lbl = QLabel(self._approval_banner)
        self._approve_warn_lbl.setObjectName("StatusBadgeWarn")
        self._approve_warn_lbl.setVisible(False)
        ab_text_col.addWidget(self._approve_title_lbl)
        ab_text_col.addWidget(self._approve_sub_lbl)
        ab_text_col.addWidget(self._approve_warn_lbl)
        ab_layout.addLayout(ab_text_col, 1)
        self._approve_reject_btn = QPushButton(self._approval_banner)
        self._approve_reject_btn.setObjectName("DangerBtn")
        self._approve_once_btn = QPushButton(self._approval_banner)
        self._approve_trust_btn = QPushButton(self._approval_banner)
        self._approve_trust_btn.setObjectName("SuccessBtn")
        ab_layout.addWidget(self._approve_reject_btn)
        ab_layout.addWidget(self._approve_once_btn)
        ab_layout.addWidget(self._approve_trust_btn)
        self._approval_banner.setVisible(False)
        canvas_col.addWidget(self._approval_banner)

        self._canvas = CropCanvas(stage)
        self._canvas.set_language(self._lang)
        self._canvas.set_output_target_size(self._transform.out_width, self._transform.out_height)
        canvas_col.addWidget(self._canvas, stretch=1)
        body.addWidget(stage, stretch=1)

        # Right Collapsible Frameless 3-Tab Inspector (Output / Lens / Advanced)
        self._side_tabs = InspectorPanel(width=368, parent=root)

        self._output_panel = OutputPanel(
            custom_res_tag=CUSTOM_RES_TAG,
            initial_out_width=self._transform.out_width,
            initial_out_height=self._transform.out_height,
            initial_obs_port=self._cfg.obs_stream_port,
            available_backend_codes=detect_available_backends(),
            native_driver_registered=is_vcam_native_driver_registered() if sys.platform == "win32" else False,
            win11_mf_supported=is_win11_mf_vcam_supported() if sys.platform == "win32" else False,
            mf_driver_registered=is_vcam_mf_driver_registered() if sys.platform == "win32" else False,
            obs_plugin_installed=is_obs_plugin_installed(),
            lang=self._lang,
        )
        self._lens_panel = LensPanel(zoom_slider_max=ZOOM_SLIDER_MAX, lang=self._lang)
        self._advanced_panel = AdvancedPanel(
            initial_backend_text=self._format_decoder_backend_text(),
            lang=self._lang,
        )

        self._side_tabs.add_panel("output", tr("tab.output", self._lang), self._output_panel, icon_name="videocam-outline")
        self._side_tabs.add_panel("lens", tr("tab.lens", self._lang), self._lens_panel, icon_name="crop")
        self._side_tabs.add_panel("advanced", tr("tab.advanced", self._lang), self._advanced_panel, icon_name="tune")

        # Bind panel widget references for signal wiring & backward-compatible test contracts
        self._res_combo = self._output_panel.res_combo
        self._custom_res_row_widget = self._output_panel.custom_res_row_widget
        self._custom_w_spin = self._output_panel.custom_w_spin
        self._custom_h_spin = self._output_panel.custom_h_spin
        self._apply_custom_res_btn = self._output_panel.apply_custom_res_btn
        self._fps_combo = self._output_panel.fps_combo
        self._backend_combo = self._output_panel.backend_combo
        self._vcam_mirror_check = self._output_panel.vcam_mirror_check
        self._vcam_btn = self._output_panel.vcam_btn
        self._vcam_status_lbl = self._output_panel.vcam_status_lbl
        self._vcam_mf_uac_btn = self._output_panel.vcam_mf_uac_btn
        self._vcam_drv_reg_btn = self._output_panel.vcam_drv_reg_btn
        self._vcam_mf_reg_btn = self._output_panel.vcam_mf_reg_btn
        self._obs_mode_combo = self._output_panel.obs_mode_combo
        self._obs_port_spin = self._output_panel.obs_port_spin
        self._obs_stream_btn = self._output_panel.obs_stream_btn
        self._obs_copy_url_btn = self._output_panel.obs_copy_url_btn
        self._clean_feed_btn = self._output_panel.clean_feed_btn
        self._obs_shm_btn = self._output_panel.obs_shm_btn
        self._obs_plugin_btn = self._output_panel.obs_plugin_btn
        self._obs_status_lbl = self._output_panel.obs_status_lbl

        self._fit_combo = self._lens_panel.fit_combo
        self._reset_crop_btn = self._lens_panel.reset_crop_btn
        self._center_crop_btn = self._lens_panel.center_crop_btn
        self._rotate_btn = self._lens_panel.rotate_btn
        self._mirror_btn = self._lens_panel.mirror_btn
        self._remote_res_combo = self._lens_panel.remote_res_combo
        self._remote_fps_combo = self._lens_panel.remote_fps_combo
        self._remote_br_combo = self._lens_panel.remote_br_combo
        self._remote_rot_mode_btn = self._lens_panel.remote_rot_mode_btn
        self._remote_rot_step_btn = self._lens_panel.remote_rot_step_btn
        self._remote_zoom_lbl = self._lens_panel.remote_zoom_lbl
        self._remote_zoom_slider = self._lens_panel.remote_zoom_slider
        self._zoom_preset_row = self._lens_panel.zoom_preset_row
        self._zoom_preset_buttons = self._lens_panel.zoom_preset_buttons
        self._switch_cam_btn = self._lens_panel.switch_cam_btn
        self._torch_btn = self._lens_panel.torch_btn
        self._keyframe_btn = self._lens_panel.keyframe_btn
        self._reacquire_cam_btn = self._lens_panel.reacquire_cam_btn
        self._remote_info_lbl = self._lens_panel.remote_info_lbl

        self._transport_combo = self._advanced_panel.transport_combo
        self._codec_combo = self._advanced_panel.codec_combo
        self._engine_combo = self._advanced_panel.engine_combo
        self._decoder_backend_lbl = self._advanced_panel.decoder_backend_lbl
        self._nvdec_hw_scale_check = self._advanced_panel.nvdec_hw_scale_check
        self._abr_check = self._advanced_panel.abr_check
        self._live_br_lbl = self._advanced_panel.live_br_lbl
        self._enc_check = self._advanced_panel.enc_check
        self._loopback_plain_check = self._advanced_panel.loopback_plain_check
        self._bind_combo = self._advanced_panel.bind_combo
        self._trusted_btn = self._advanced_panel.trusted_btn
        self._fw_btn = self._advanced_panel.fw_btn
        self._sec_status_lbl = self._advanced_panel.sec_status_lbl
        self._eco_check = self._advanced_panel.eco_check
        self._sim_btn = self._advanced_panel.sim_btn

        self._set_remote_controls_enabled(False)
        self._refresh_security_ui()

        body.addWidget(self._side_tabs)
        outer.addLayout(body, stretch=1)

        # 3. Status Bar
        self._status_left = QLabel(tr("status.ready", self._lang))
        self._status_right = QLabel(tr("status.right_idle", self._lang))
        self.statusBar().addWidget(self._status_left, 1)
        self.statusBar().addPermanentWidget(self._status_right)
        self._refresh_conn_badge()

        # Keyboard shortcuts for Theater / Focus Mode (F toggles, Esc exits)
        self._shortcut_theater = QShortcut(QKeySequence("F"), self)
        self._shortcut_theater.activated.connect(self._on_shortcut_theater)
        self._shortcut_escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._shortcut_escape.activated.connect(self._on_shortcut_escape)

    # ------------------------------------------------------------------ Signals & Config
    def _bind_signals(self) -> None:
        self._ip_combo.about_to_show_popup.connect(self._refresh_ips)
        self._ip_combo.currentIndexChanged.connect(self._on_ip_combo_changed)
        self._refresh_ip_btn.clicked.connect(self._refresh_ips)
        self._port_spin.valueChanged.connect(self._on_port_changed)
        self._copy_btn.clicked.connect(self._copy_endpoint)
        self._qr_btn.clicked.connect(self._open_qr_dialog)
        self._usb_btn.clicked.connect(self._setup_usb_wired)
        self._sec_badge_btn.clicked.connect(self._on_security_badge_clicked)
        self._lang_btn.clicked.connect(self.toggle_language)
        self._theater_btn.toggled.connect(self.toggle_theater_mode)
        self._server_btn.clicked.connect(self._toggle_server)

        self._edit_mode_btn.clicked.connect(lambda: self._set_view_mode(False))
        self._out_mode_btn.clicked.connect(lambda: self._set_view_mode(True))
        self._sync_crop_res_btn.clicked.connect(self._sync_crop_size_to_output)

        self._canvas.crop_changed.connect(self._on_crop_changed)
        self._fit_combo.currentIndexChanged.connect(self._on_fit_changed)
        self._reset_crop_btn.clicked.connect(self._canvas.reset_crop)
        self._center_crop_btn.clicked.connect(self._canvas.center_crop)
        self._rotate_btn.clicked.connect(self._on_rotate_clicked)
        self._mirror_btn.toggled.connect(self._on_mirror_toggled)
        self._eco_check.toggled.connect(self._on_eco_toggled)

        self._res_combo.currentIndexChanged.connect(self._on_output_preset_changed)
        self._apply_custom_res_btn.clicked.connect(self._on_apply_custom_resolution)
        self._fps_combo.currentIndexChanged.connect(self._on_output_fps_changed)
        self._backend_combo.currentIndexChanged.connect(self._on_backend_changed)
        self._vcam_mirror_check.toggled.connect(self._on_vcam_mirror_toggled)
        self._vcam_btn.clicked.connect(self._toggle_vcam)
        if self._vcam_drv_reg_btn is not None:
            self._vcam_drv_reg_btn.clicked.connect(self._on_toggle_vcam_native_driver)
        if self._vcam_mf_reg_btn is not None:
            self._vcam_mf_reg_btn.clicked.connect(self._on_toggle_vcam_mf_driver)
        if self._vcam_mf_uac_btn is not None:
            self._vcam_mf_uac_btn.clicked.connect(self._on_vcam_mf_uac_fallback)

        self._obs_mode_combo.currentIndexChanged.connect(self._on_obs_mode_changed)
        self._obs_port_spin.valueChanged.connect(self._on_obs_port_changed)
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
        self._enc_check.clicked.connect(self._on_enc_check_clicked)
        self._loopback_plain_check.clicked.connect(self._on_loopback_plain_clicked)
        self._trusted_btn.clicked.connect(self._open_trusted_devices_dialog)
        self._fw_btn.clicked.connect(self._open_firewall_diagnostics)
        self._approve_reject_btn.clicked.connect(lambda: self._resolve_current_approval("reject"))
        self._approve_once_btn.clicked.connect(lambda: self._resolve_current_approval("once"))
        self._approve_trust_btn.clicked.connect(lambda: self._resolve_current_approval("trust"))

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
        self.sig_security_changed.connect(self._on_security_changed)
        self.sig_approval_requested.connect(self._on_approval_requested)
        self.sig_pairing_state_changed.connect(self._on_pairing_state_changed)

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

        rot = int(self._cfg.rotation_deg) % 360
        self._rotate_btn.setText(
            tr("lens.rotate_deg", self._lang, deg=rot) if rot else tr("lens.rotate", self._lang)
        )
        self._mirror_btn.setChecked(self._cfg.mirror_h)
        self._vcam_mirror_check.blockSignals(True)
        self._vcam_mirror_check.setChecked(bool(self._cfg.vcam_mirror_h))
        self._vcam_mirror_check.blockSignals(False)
        self._vcam_mirror_h = bool(self._cfg.vcam_mirror_h)
        self._eco_check.setChecked(self._cfg.eco_preview_fps)
        self._canvas.set_crop_rect(self._transform.crop, emit_signal=False)

    def _on_port_changed(self, value: int) -> None:
        self._cfg.port = int(value)

    def _on_obs_port_changed(self, value: int) -> None:
        self._cfg.obs_stream_port = int(value)

    def _on_backend_changed(self) -> None:
        code = self._backend_combo.currentData()
        if code:
            self._cfg.preferred_backend = str(code)

    def toggle_theater_mode(self, enabled: bool | None = None) -> None:
        """Collapse or restore the right inspector panel for distraction-free monitoring."""
        target = (not self._theater_mode) if enabled is None else bool(enabled)
        self._theater_mode = target
        self._side_tabs.setVisible(not target)
        self._theater_btn.blockSignals(True)
        self._theater_btn.setChecked(target)
        self._theater_btn.blockSignals(False)
        self._update_canvas_hud()

    def _on_shortcut_theater(self) -> None:
        focus = QApplication.focusWidget()
        if isinstance(focus, (QLineEdit, QAbstractSpinBox, QComboBox)):
            return
        self.toggle_theater_mode()

    def _on_shortcut_escape(self) -> None:
        if self._theater_mode:
            self.toggle_theater_mode(False)

    def toggle_language(self) -> None:
        self.set_language("en" if self._lang == "zh" else "zh")

    def set_language(self, lang: str) -> None:
        """Hot-switch UI language between Chinese (zh) and English (en) while preserving all widget state."""
        norm = normalize_lang(lang)
        self._lang = norm
        self._cfg.language = norm

        self.setWindowTitle(tr("app.window_title", norm))
        self._top_bar.retranslate_ui(norm, server_running=self._server.is_running)
        self._canvas_toolbar.retranslate_ui(norm)
        self._canvas.set_language(norm)
        self._side_tabs.set_panel_title("output", tr("tab.output", norm))
        self._side_tabs.set_panel_title("lens", tr("tab.lens", norm))
        self._side_tabs.set_panel_title("advanced", tr("tab.advanced", norm))

        self._output_panel.retranslate_ui(
            norm,
            vcam_running=self._vcam_running,
            obs_http_running=self._obs_server.is_running,
            obs_shm_running=self._obs_shm_running,
            obs_plugin_installed=is_obs_plugin_installed(),
            native_drv_registered=is_vcam_native_driver_registered() if sys.platform == "win32" else False,
            mf_drv_registered=is_vcam_mf_driver_registered() if sys.platform == "win32" else False,
        )
        with self._transform_lock:
            local_rot = self._transform.rotation_deg
        self._lens_panel.retranslate_ui(
            norm,
            local_rot_deg=local_rot,
            remote_rot_mode=self._remote_rot_mode,
            remote_rot_deg=self._remote_rot_deg,
            connected=bool(self._connected_device),
        )
        sim_running = bool(self._synthetic is not None and self._synthetic.is_running)
        self._advanced_panel.retranslate_ui(
            norm,
            sim_running=sim_running,
            trusted_count=len(self._security.list_trusted_clients()) if self._security else 0,
            encryption_enabled=self._security.encryption_enabled if self._security else False,
            loopback_plaintext=self._security.loopback_plaintext_allowed if self._security else False,
            cipher_label=self._format_security_cipher_label(),
        )
        self._refresh_security_ui()
        self._refresh_approval_banner_texts()

        self._refresh_conn_badge()
        self._relabel_ip_combo()
        self._refresh_obs_status_text()
        self._decoder_backend_lbl.setText(self._format_decoder_backend_text())
        if self._vcam_running and self._vcam_dev_info:
            w, h = self._cfg.out_width, self._cfg.out_height
            self._vcam_status_lbl.setText(
                tr("out.vcam_running", norm, dev=self._vcam_dev_info, w=w, h=h, fps=self._cfg.out_fps)
            )
        if self._connected_device:
            self._refresh_remote_info_label()
            if self._remote_caps is not None:
                cur_codec_data = self._codec_combo.currentData()
                cur_mode = str(cur_codec_data[0]) if isinstance(cur_codec_data, tuple) else self._cfg.codec_mode
                self._rebuild_codec_combo(self._remote_caps, cur_mode, self._active_codec)
                cur_res = self._remote_res_combo.currentData()
                cur_fps = int(self._remote_fps_combo.currentData() or 30)
                if isinstance(cur_res, tuple) and len(cur_res) == 2:
                    self._refresh_remote_fps_combo(cur_res[0], cur_res[1], cur_fps)
        else:
            self._codec_combo.blockSignals(True)
            if self._codec_combo.count() >= 1:
                self._codec_combo.setItemText(0, tr("adv.codec_auto", norm))
            self._codec_combo.blockSignals(False)
            self._status_left.setText(tr("status.ready", norm))

        if self._connected_device:
            self._update_status_right_text()
        else:
            self._status_right.setText(tr("status.right_idle", norm))
        self._update_canvas_hud()
        if self._qr_dialog is not None:
            try:
                port = self._server.bound_port if (self._server.is_running and self._server.bound_port > 0) else int(self._port_spin.value())
                self._qr_dialog.update_connection(
                    host=self._selected_ip(),
                    port=port,
                    interfaces=self._interfaces,
                    lang=norm,
                )
            except RuntimeError:
                self._qr_dialog = None

    def _refresh_conn_badge(self) -> None:
        if self._connected_device:
            if self._camera_preempted:
                self._conn_badge.setText(tr("top.status_preempted", self._lang))
                self._conn_badge.setObjectName("StatusBadgeWarn")
            else:
                self._conn_badge.setText(self._connected_device)
                self._conn_badge.setToolTip(tr("top.connected_tip", self._lang, device=self._connected_device))
                self._conn_badge.setObjectName("StatusBadgeOk")
        elif self._server.is_running:
            self._conn_badge.setText(tr("top.status_wait", self._lang, port=self._server.bound_port))
            self._conn_badge.setObjectName("StatusBadgeWarn")
        else:
            self._conn_badge.setText(tr("top.status_idle", self._lang))
            self._conn_badge.setObjectName("StatusBadgeIdle")
        self._repolish(self._conn_badge)

    def _refresh_remote_info_label(self) -> None:
        if not self._connected_device:
            self._remote_info_lbl.setText(tr("lens.info_idle", self._lang))
            return
        facing = tr("lens.facing_back" if self._remote_facing == "back" else "lens.facing_front", self._lang)
        self._remote_info_lbl.setText(
            tr("lens.info_active", self._lang, facing=facing, zmin=self._remote_zoom_min, zmax=self._remote_zoom_max)
        )

    def _update_canvas_hud(self) -> None:
        if not self._theater_mode:
            self._canvas.set_hud_overlay(False)
            return
        if self._connected_device:
            if self._camera_preempted:
                self._canvas.set_hud_overlay(True, tr("canvas.hud_preempted", self._lang), level="warn")
            else:
                proto = self._active_transport.upper()
                self._canvas.set_hud_overlay(
                    True,
                    tr(
                        "canvas.hud_live",
                        self._lang,
                        res=self._source_res_text,
                        proto=proto,
                        fps=self._rx_fps,
                    ),
                    level="ok",
                )
        elif self._server.is_running:
            self._canvas.set_hud_overlay(
                True,
                tr("canvas.hud_wait", self._lang, port=self._server.bound_port),
                level="warn",
            )
        else:
            self._canvas.set_hud_overlay(True, tr("canvas.hud_idle", self._lang), level="idle")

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
            self._status_left.setText(tr("status.no_frame_sync", self._lang))
            return
        cw, ch = _align_even_res(px[0]), _align_even_res(px[1])
        self._apply_output_resolution_ui(cw, ch)
        self._commit_output_resolution(cw, ch, reopen_if_running=True, maximize_crop=False)
        self._status_left.setText(tr("status.synced_crop", self._lang, w=cw, h=ch))

    def _select_aspect_mode(self, mode: str, adjust_now: bool = True) -> None:
        if mode not in self._aspect_chips:
            mode = "match_output"
        self._cfg.aspect_mode = mode
        for k, chip in self._aspect_chips.items():
            chip.blockSignals(True)
            chip.setChecked(k == mode)
            chip.blockSignals(False)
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

        self._status_left.setText(tr("status.match_input_synced", self._lang, w=tw, h=th, fps=tfps))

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
            if self._server.is_running and not self._connected_device:
                udp_hint = f" · UDP:{self._server.udp_port}" if self._server.udp_port else ""
                self._status_left.setText(
                    tr("status.listening", self._lang, ip=str(ip), port=self._server.bound_port, udp=udp_hint)
                )

    def _relabel_ip_combo(self) -> None:
        if not self._interfaces:
            return
        self._ip_combo.blockSignals(True)
        for i, iface in enumerate(self._interfaces):
            if i < self._ip_combo.count():
                self._ip_combo.setItemText(i, iface.format_label(self._lang))
        self._ip_combo.blockSignals(False)

    def _refresh_ips(self) -> None:
        preferred = self._ip_combo.currentData() or self._cfg.last_host
        self._interfaces = get_network_interfaces()
        self._ip_combo.blockSignals(True)
        self._ip_combo.clear()
        for iface in self._interfaces:
            self._ip_combo.addItem(iface.format_label(self._lang), iface.ip)
        if preferred:
            for i in range(self._ip_combo.count()):
                if self._ip_combo.itemData(i) == preferred:
                    self._ip_combo.setCurrentIndex(i)
                    break
        self._ip_combo.blockSignals(False)
        if self._ip_combo.currentData():
            self._cfg.last_host = str(self._ip_combo.currentData())

    def _copy_endpoint(self) -> None:
        endpoint = format_host_port(self._selected_ip(), int(self._port_spin.value()))
        QGuiApplication.clipboard().setText(endpoint)
        self._status_left.setText(tr("status.copied", self._lang, endpoint=endpoint))

    def _open_qr_dialog(self) -> None:
        if not self._server.is_running:
            self._toggle_server()
        self._refresh_ips()
        host = self._selected_ip()
        port = self._server.bound_port if (self._server.is_running and self._server.bound_port > 0) else int(self._port_spin.value())
        if self._qr_dialog is not None:
            try:
                self._qr_dialog.update_connection(
                    host=host,
                    port=port,
                    interfaces=self._interfaces,
                    lang=self._lang,
                )
                self._qr_dialog.show()
                self._qr_dialog.raise_()
                self._qr_dialog.activateWindow()
                return
            except RuntimeError:
                self._qr_dialog = None

        dlg = QrConnectDialog(
            host=host,
            port=port,
            parent=self,
            interfaces=self._interfaces,
            lang=self._lang,
            security_manager=self._security,
        )
        self._qr_dialog = dlg
        dlg.host_selected.connect(self._select_ip)
        dlg.finished.connect(lambda _code, d=dlg: self._on_qr_dialog_finished(d))
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _close_qr_dialog(self) -> None:
        dlg = self._qr_dialog
        if dlg is None:
            return
        self._qr_dialog = None
        try:
            dlg.close()
            dlg.deleteLater()
        except RuntimeError:
            pass

    def _on_qr_dialog_finished(self, dlg: QrConnectDialog) -> None:
        if self._qr_dialog is dlg:
            self._qr_dialog = None
        try:
            dlg.deleteLater()
        except RuntimeError:
            pass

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
        self._status_left.setText(tr("status.usb_detecting", self._lang))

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
            self._status_left.setText(tr("status.usb_cancelled", self._lang))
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
            if not any(self._ip_combo.itemData(i) == "127.0.0.1" for i in range(self._ip_combo.count())):
                self._refresh_ips()
            self._select_ip("127.0.0.1")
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
        self._status_left.setText(tr("status.usb_restored", self._lang, name=device.display_name, port=port))

    def _set_view_mode(self, output_only: bool) -> None:
        self._canvas_toolbar.mode_bar.set_current_key("output" if output_only else "edit", emit_signal=False)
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
        self._status_right.setText(tr("status.right_idle", self._lang))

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
            self._server_btn.setText(tr("top.start", self._lang))
            self._server_btn.setObjectName("PrimaryBtn")
            self._server_btn.setIcon(load_icon("play-arrow", "#FFFFFF", 16))
            self._wifi_icon_label.setPixmap(load_icon("wifi-off", PALETTE["text_muted"], 18).pixmap(18, 18))
            self._port_spin.setEnabled(True)
            self._clear_remote_capabilities_ui()
            self._set_remote_controls_enabled(False)
            self._reset_link_metrics_ui()
            self._repolish(self._server_btn)
            self._refresh_conn_badge()
            self._update_canvas_hud()
            self._status_left.setText(tr("status.stopped", self._lang))
            return

        port = int(self._port_spin.value())
        bind_mode = str(self._bind_combo.currentData() or "all")
        bind_host = self._selected_ip() if bind_mode == "nic" else "::"
        try:
            bound = self._server.start(port=port, host=bind_host)
        except OSError as exc:
            QMessageBox.critical(
                self,
                tr("err.listen_title", self._lang),
                tr("err.listen_body", self._lang, port=port, exc=exc),
            )
            return

        self._cfg.port = bound
        self._server_btn.setText(tr("top.stop", self._lang))
        self._server_btn.setObjectName("DangerBtn")
        self._server_btn.setIcon(load_icon("stop", "#FFFFFF", 16))
        self._wifi_icon_label.setPixmap(load_icon("wifi", PALETTE["accent"], 18).pixmap(18, 18))
        self._port_spin.setEnabled(False)
        self._repolish(self._server_btn)
        self._refresh_conn_badge()
        self._update_canvas_hud()
        udp_hint = f" · UDP:{self._server.udp_port}" if self._server.udp_port else ""
        self._status_left.setText(
            tr("status.listening", self._lang, ip=self._selected_ip(), port=bound, udp=udp_hint)
        )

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
        self._status_left.setText(tr("status.codec_fallback", self._lang, codec=failed_codec.upper()))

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
        self._wifi_icon_label.setPixmap(load_icon("wifi", PALETTE["live_text"], 18).pixmap(18, 18))
        self._refresh_conn_badge()
        self._set_remote_controls_enabled(True)
        self._update_proto_badge("tcp")
        self._update_canvas_hud()
        self._status_left.setText(tr("status.connected", self._lang, peer=peer))

    def _clear_remote_capabilities_ui(self) -> None:
        """Reset remote device combos and zoom presets on disconnect so stale device data never lingers."""
        self._remote_caps = None
        self._syncing_remote_ui = True
        try:
            self._remote_res_combo.clear()
            self._remote_fps_combo.clear()
            self._remote_br_combo.clear()
            self._codec_combo.clear()
            self._codec_combo.addItem(tr("adv.codec_auto", self._lang), ("auto", "h264"))
            self._codec_combo.addItem("H.264", ("manual", "h264"))
            self._rebuild_zoom_preset_buttons([])
            self._remote_zoom_min = 1.0
            self._remote_zoom_max = 4.0
            self._remote_zoom_val = 1.0
            self._remote_zoom_lbl.setText("1.0x")
            self._remote_zoom_slider.setValue(0)
            self._torch_btn.setChecked(False)
            self._torch_btn.setIcon(load_icon("flash-off", PALETTE["text_secondary"], 15))
            self._update_remote_rot_ui("auto", 0)
            self._remote_info_lbl.setText(tr("lens.info_idle", self._lang))
        finally:
            self._syncing_remote_ui = False

    def _on_client_disconnected(self, peer: str) -> None:
        self._connected_device = ""
        self._camera_preempted = False
        self._reacquire_cam_btn.setVisible(False)
        self._last_source_size = (0, 0)
        self._stream_source_size = (0, 0)
        self._last_stream_rotation = 0
        self._source_target_fps = 0
        self._clear_active_input_display()
        self._clear_remote_capabilities_ui()
        self._set_remote_controls_enabled(False)
        self._reset_link_metrics_ui()
        if self._server.is_running:
            self._wifi_icon_label.setPixmap(load_icon("wifi", PALETTE["accent"], 18).pixmap(18, 18))
            self._status_left.setText(tr("status.disconnected", self._lang, peer=peer))
        self._refresh_conn_badge()
        self._update_canvas_hud()

    def _update_status_right_text(self) -> None:
        proto = self._active_transport.upper() if self._connected_device else "-"
        self._status_right.setText(
            tr(
                "status.right_fmt",
                self._lang,
                res=self._source_res_text,
                proto=proto,
                codec=self._active_codec.upper(),
                mbps=self._latest_rx_mbps,
                fps=self._rx_fps,
            )
        )

    def _on_hello(self, msg: HelloMessage) -> None:
        # Auto-dismiss QR connection window as soon as a phone completes HELLO handshake.
        self._close_qr_dialog()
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
            self._decoder_backend_lbl.setText(self._format_decoder_backend_text())
        self._connected_device = msg.device
        self._source_res_text = f"{msg.width}x{msg.height}"
        if msg.fps > 0:
            self._source_target_fps = int(msg.fps)
        self._apply_camera_preempted_ui(msg.camera_state == "preempted")
        self._update_proto_badge(msg.active_transport)
        self._populate_remote_capabilities(msg)
        self._update_status_right_text()
        self._update_canvas_hud()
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
            tr(
                "status.hello",
                self._lang,
                device=msg.device,
                w=msg.width,
                h=msg.height,
                fps=msg.fps,
                proto=msg.active_transport.upper(),
            )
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
            self._status_left.setText(tr("status.preempted", self._lang))
        self._refresh_conn_badge()

    def _update_proto_badge(self, active_transport: str) -> None:
        self._active_transport = "udp" if active_transport == "udp" else "tcp"
        self._metrics_pill.set_protocol(self._active_transport, connected=bool(self._connected_device))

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
            btn.setObjectName("ChipBtn")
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
                load_icon(
                    "flash-on" if msg.torch else "flash-off",
                    PALETTE["warn_text"] if msg.torch else PALETTE["text_secondary"],
                    15,
                )
            )

            self._remote_facing = "front" if msg.facing == "front" else "back"
            self._refresh_remote_info_label()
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
            self._remote_rot_mode_btn.setText(tr("lens.orient_auto", self._lang))
            self._remote_rot_mode_btn.setIcon(load_icon("screen-rotation", PALETTE["text_primary"], 15))
            self._remote_rot_step_btn.setText(tr("lens.orient_cur", self._lang, deg=self._remote_rot_deg))
            self._remote_rot_step_btn.setEnabled(False)
        else:
            self._remote_rot_mode_btn.setText(tr("lens.orient_manual", self._lang))
            self._remote_rot_mode_btn.setIcon(load_icon("screen-lock-rotation", PALETTE["text_secondary"], 15))
            self._remote_rot_step_btn.setText(tr("lens.orient_step", self._lang, deg=self._remote_rot_deg))
            self._remote_rot_step_btn.setEnabled(bool(self._connected_device))

    def _mark_remote_edit(self, key: str, duration: float = 0.85) -> None:
        self._remote_edit_guard_until[key] = time.monotonic() + duration

    def _is_remote_guarded(self, key: str) -> bool:
        return time.monotonic() < self._remote_edit_guard_until.get(key, 0.0)

    def _reset_link_metrics_ui(self) -> None:
        self._metrics_pill.reset()
        self._live_br_lbl.setText("-- Mbps")

    def _update_link_metrics_ui(self, rtt_ms: int, loss_pct: float) -> None:
        eff_loss = max(loss_pct, self._server.udp_loss_pct) if self._active_transport == "udp" else loss_pct
        self._metrics_pill.set_metrics(rtt_ms, eff_loss)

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
                    load_icon(
                        "flash-on" if st.torch else "flash-off",
                        PALETTE["warn_text"] if st.torch else PALETTE["text_secondary"],
                        15,
                    )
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
        self._status_left.setText(tr("status.stream_warn", self._lang, msg=message))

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
            label = tr("lens.fps_high_speed", self._lang, fps=fps) if fps > 60 else f"{fps} FPS"
            self._remote_fps_combo.addItem(label, fps)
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
            self._status_left.setText(
                tr("status.remote_spec", self._lang, w=w, h=h, fps=int(fps), br=int(br) // 1000)
            )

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
            self._codec_combo.addItem(
                tr("adv.codec_auto_pick", self._lang, codec=codec_short_name(auto_choice)),
                ("auto", auto_choice),
            )
            model = self._codec_combo.model()
            for opt in options:
                short_lbl = codec_option_short_label(
                    opt.name,
                    enabled=opt.enabled,
                    hw_decode=opt.hw_decode,
                    rejected=(opt.name in self._rejected_codecs),
                    lang=self._lang,
                )
                self._codec_combo.addItem(short_lbl, ("manual", opt.name))
                row_idx = self._codec_combo.count() - 1
                if hasattr(model, "item"):
                    item = model.item(row_idx)
                    if item is not None:
                        item.setEnabled(opt.enabled)
                        tip = opt.reason if opt.reason else opt.label
                        if tip:
                            item.setToolTip(tip)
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
        self._status_left.setText(tr("status.remote_codec", self._lang, mode=mode.upper(), codec=codec.upper()))

    def _format_decoder_backend_text(self) -> str:
        eng = getattr(self._decoder, "active_engine", "rust_native")
        return decoder_backend_text(eng, self._decoder.active_backend, self._lang)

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
        self._status_left.setText(tr("status.engine_switching", self._lang, label=self._engine_combo.currentText()))

    def _on_nvdec_hw_scale_toggled(self, checked: bool) -> None:
        self._cfg.nvdec_hw_scale = "auto" if checked else "off"
        if not checked:
            self._clear_hw_scale_immediately(request_kf=True)
            self._status_left.setText(tr("status.nvdec_off", self._lang))
        else:
            self._schedule_hw_scale_reeval(immediate_clear_if_ineligible=True)
            self._status_left.setText(tr("status.nvdec_on", self._lang))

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
        self._status_left.setText(tr("status.engine_fallback", self._lang, engine=next_engine))

    def _on_transport_mode_changed(self) -> None:
        if self._syncing_remote_ui:
            return
        mode = str(self._transport_combo.currentData() or "auto")
        self._cfg.transport_mode = mode
        if not self._connected_device:
            return
        self._mark_remote_edit("transport", 1.0)
        self._server.send_control(ControlCommand.set_transport_mode(mode))
        self._status_left.setText(tr("status.remote_transport", self._lang, mode=mode.upper()))

    def _on_abr_toggled(self, checked: bool) -> None:
        if self._syncing_remote_ui or not self._connected_device:
            return
        br = int(self._remote_br_combo.currentData() or 6000)
        mode = "auto" if checked else "manual"
        self._mark_remote_edit("bitrate_mode", 1.0)
        self._server.send_control(ControlCommand.set_bitrate_mode(mode, br))
        self._status_left.setText(
            tr("status.remote_abr_on", self._lang)
            if checked
            else tr("status.remote_abr_off", self._lang, br=br // 1000)
        )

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
            load_icon(
                "flash-on" if checked else "flash-off",
                PALETTE["warn_text"] if checked else PALETTE["text_secondary"],
                15,
            )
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
        self._rotate_btn.setText(
            tr("lens.rotate_deg", self._lang, deg=rot) if rot else tr("lens.rotate", self._lang)
        )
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
            tr("status.vcam_mirror_on" if checked else "status.vcam_mirror_off", self._lang)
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
        self._status_left.setText(tr("status.custom_res_applied", self._lang, w=w, h=h))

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
        self._vcam_dev_info = dev_info
        self._vcam_thread = threading.Thread(
            target=self._vcam_push_loop,
            args=(w, h, fps),
            name="vcam-output-worker",
            daemon=True,
        )
        self._vcam_thread.start()

        self._vcam_btn.setText(tr("out.vcam_stop", self._lang))
        self._vcam_btn.setObjectName("DangerBtn")
        self._vcam_btn.setIcon(load_icon("videocam-off-outline", "#FFFFFF", 16))
        self._repolish(self._vcam_btn)
        res_warn = backend_resolution_warning(self._vcam._backend_name or backend, w, h)
        base_vcam_txt = tr("out.vcam_running", self._lang, dev=dev_info, w=w, h=h, fps=fps)
        if res_warn:
            self._vcam_status_lbl.setText(f"{base_vcam_txt}\n{res_warn}")
            self._status_left.setText(res_warn)
        else:
            self._vcam_status_lbl.setText(base_vcam_txt)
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
        self._vcam_dev_info = ""
        if self._vcam_thread is not None:
            self._vcam_thread.join(timeout=2.0)
            self._vcam_thread = None
        self._vcam.close()
        self._vcam_btn.setText(tr("out.vcam_start", self._lang))
        self._vcam_btn.setObjectName("SuccessBtn")
        self._vcam_btn.setIcon(load_icon("videocam-outline", "#FFFFFF", 16))
        self._repolish(self._vcam_btn)
        self._vcam_status_lbl.setText(tr("out.vcam_idle", self._lang))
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

    def _refresh_obs_status_text(self) -> None:
        parts: list[str] = []
        if self._obs_server.is_running:
            mode = str(self._obs_mode_combo.currentData() or "cropped_mjpg")
            url = self._obs_server.url_for(mode)
            parts.append(tr("out.obs_status_http", self._lang, url=url))
        if self._obs_shm_running:
            parts.append(tr("out.obs_status_shm", self._lang, ch=VCAM_DEFAULT_SHM_CHANNEL))
        if parts:
            self._obs_status_lbl.setText(" · ".join(parts))
        else:
            self._obs_status_lbl.setText(tr("out.obs_idle", self._lang))

    def _on_obs_mode_changed(self) -> None:
        mode = str(self._obs_mode_combo.currentData() or "cropped_mjpg")
        self._cfg.obs_stream_mode = mode
        self._refresh_obs_status_text()

    def _toggle_obs_stream_server(self) -> None:
        if self._obs_server.is_running:
            self._obs_server.stop()
            self._obs_stream_btn.setChecked(False)
            self._obs_stream_btn.setText(tr("out.obs_stream_start", self._lang))
            self._obs_port_spin.setEnabled(True)
            self._refresh_obs_status_text()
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
        self._obs_stream_btn.setChecked(True)
        self._obs_stream_btn.setText(tr("out.obs_stream_stop", self._lang))
        self._obs_port_spin.setEnabled(False)
        self._refresh_obs_status_text()
        self._status_left.setText(tr("status.obs_http_started", self._lang, url=url))

    def _copy_obs_stream_url(self) -> None:
        if not self._obs_server.is_running:
            self._toggle_obs_stream_server()
            if not self._obs_server.is_running:
                return
        mode = str(self._obs_mode_combo.currentData() or "cropped_mjpg")
        url = self._obs_server.url_for(mode)
        QGuiApplication.clipboard().setText(url)
        self._status_left.setText(tr("status.obs_http_copied", self._lang, url=url))

    def _backend_display_label(self, code: str) -> str:
        return backend_label(code, getattr(self, "_lang", "zh"))

    def _refresh_backend_combo(self) -> None:
        current = str(self._backend_combo.currentData() or self._cfg.preferred_backend or "auto")
        self._backend_combo.blockSignals(True)
        try:
            self._backend_combo.clear()
            self._backend_combo.addItem(tr("out.driver_auto", self._lang), "auto")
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
                tr(
                    "out.drv_remove_classic" if is_vcam_native_driver_registered() else "out.drv_install_classic",
                    self._lang,
                )
            )
        if not ok:
            QMessageBox.warning(self, "FrameVCam", msg)
        else:
            QMessageBox.information(self, "FrameVCam", msg)

    def _on_toggle_vcam_mf_driver(self) -> None:
        if is_vcam_mf_driver_registered():
            ok, msg = unregister_vcam_mf_driver(elevated=True)
        else:
            ok, msg = register_vcam_mf_driver(elevated=True)
        self._status_left.setText(msg.splitlines()[0])
        self._refresh_backend_combo()
        if self._vcam_mf_reg_btn is not None:
            self._vcam_mf_reg_btn.setText(
                tr("out.drv_remove_mf" if is_vcam_mf_driver_registered() else "out.drv_install_mf", self._lang)
            )
        if not ok:
            QMessageBox.warning(self, "FrameVCam", msg)
        else:
            QMessageBox.information(self, "FrameVCam", msg)

    def _on_vcam_mf_uac_fallback(self) -> None:
        if not self._vcam_running or not self._vcam.uses_mf_channel:
            return
        ok, msg = ensure_mf_global_shm_via_uac(on_ready=self._vcam.attach_mf_now)
        self._status_left.setText(msg.splitlines()[0])
        if self._vcam_mf_uac_btn is not None:
            self._vcam_mf_uac_btn.setVisible(self._vcam_running and self._vcam.uses_mf_channel and not self._vcam.is_mf_attached)
        if not ok:
            QMessageBox.warning(self, "FrameVCam", msg)

    def _on_toggle_obs_plugin_install(self) -> None:
        dlg = ObsPluginDialog(self, lang=self._lang)
        dlg.exec()
        if dlg.last_message:
            self._status_left.setText(dlg.last_message.splitlines()[0])
        self._obs_plugin_btn.setText(
            tr("out.obs_plugin_manage" if is_obs_plugin_installed() else "out.obs_plugin_install", self._lang)
        )

    def _toggle_obs_shm_direct(self) -> None:
        if self._obs_shm_running:
            self._stop_obs_shm_direct()
            return
        rc = get_rust_core()
        if rc is None or not hasattr(rc, "RustShmVideoWriter"):
            self._obs_shm_btn.setChecked(False)
            QMessageBox.warning(self, "FrameVCam", "Rust shared memory kernel (vcam_core) unavailable.")
            return
        try:
            self._obs_shm_writer = rc.RustShmVideoWriter(VCAM_DEFAULT_SHM_CHANNEL)
        except Exception as exc:
            self._obs_shm_btn.setChecked(False)
            QMessageBox.warning(self, "FrameVCam", str(exc))
            return

        self._obs_shm_running = True
        self._obs_shm_thread = threading.Thread(
            target=self._obs_shm_push_loop,
            name="vcam-obs-shm-writer",
            daemon=True,
        )
        self._obs_shm_thread.start()
        self._obs_shm_btn.setChecked(True)
        self._obs_shm_btn.setText(tr("out.obs_shm_stop", self._lang))
        self._refresh_obs_status_text()
        self._status_left.setText(tr("status.obs_shm_started", self._lang, ch=VCAM_DEFAULT_SHM_CHANNEL))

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
        self._obs_shm_btn.setText(tr("out.obs_shm_start", self._lang))
        self._refresh_obs_status_text()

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
        win = CleanFeedWindow(width=ow, height=oh, lang=self._lang)
        win.window_closed.connect(self._on_clean_feed_closed)
        self._clean_feed_win = win
        win.show()
        self._clean_feed_btn.setChecked(True)
        self._last_rendered_seq = -1
        self._status_left.setText(tr("status.clean_feed_opened", self._lang))

    def _on_clean_feed_closed(self) -> None:
        self._clean_feed_win = None
        self._clean_feed_btn.setChecked(False)

    # ------------------------------------------------------------------ Security, Approvals & Firewall
    def _format_security_cipher_label(self) -> str:
        if self._active_security_info.get("encrypted"):
            mc = str(self._active_security_info.get("media_cipher", ""))
            if mc == "aes128gcm":
                return "AES-128-GCM (HW)"
            if mc == "chacha20poly1305":
                return "ChaCha20-Poly1305"
            return str(self._active_security_info.get("tls_cipher") or "TLS 1.3")
        if self._security is not None:
            return "AES-HW / ChaCha20" if self._security.has_hardware_aes else "ChaCha20-Poly1305"
        return "Plain"

    def _refresh_security_ui(self) -> None:
        sec = self._security
        enc_on = sec.encryption_enabled if sec is not None else False
        lb_plain = sec.loopback_plaintext_allowed if sec is not None else False
        trusted_n = len(sec.list_trusted_clients()) if sec is not None else 0
        cipher_lbl = self._format_security_cipher_label()

        self._enc_check.blockSignals(True)
        self._enc_check.setChecked(enc_on)
        self._enc_check.setEnabled(sec is not None)
        self._enc_check.blockSignals(False)

        self._loopback_plain_check.blockSignals(True)
        self._loopback_plain_check.setChecked(lb_plain)
        self._loopback_plain_check.setEnabled(sec is not None and enc_on)
        self._loopback_plain_check.blockSignals(False)

        self._trusted_btn.setEnabled(sec is not None)
        self._trusted_btn.setText(tr("adv.trusted_btn", self._lang, n=trusted_n))
        if not enc_on:
            self._sec_status_lbl.setText(tr("adv.sec_note_plain", self._lang))
        elif lb_plain:
            self._sec_status_lbl.setText(tr("adv.sec_note_loopback", self._lang))
        else:
            self._sec_status_lbl.setText(tr("adv.sec_note_enc", self._lang, cipher=cipher_lbl))

        self._top_bar.set_security_indicator(
            self._lang,
            encryption_enabled=enc_on,
            loopback_plaintext=lb_plain,
            active_cipher=cipher_lbl if self._active_security_info.get("encrypted") else "",
        )

    def _on_security_badge_clicked(self) -> None:
        if self._theater_mode:
            self.toggle_theater_mode(False)
        self._side_tabs.set_current_key("advanced")

    def _on_security_changed(self, info: object) -> None:
        self._active_security_info = dict(info) if isinstance(info, dict) else {}
        self._refresh_security_ui()

    def _on_pairing_state_changed(self) -> None:
        if self._qr_dialog is not None:
            try:
                self._qr_dialog._refresh_code_ui()
                self._qr_dialog._refresh_qr()
            except RuntimeError:
                self._qr_dialog = None

    def _on_enc_check_clicked(self, checked: bool) -> None:
        if self._security is None:
            return
        if not checked:
            reply = QMessageBox.warning(
                self,
                tr("adv.warn_enc_title", self._lang),
                tr("adv.warn_enc_body", self._lang),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if reply != QMessageBox.StandardButton.Yes:
                self._refresh_security_ui()
                return
            self._security.set_encryption_enabled(False)
        else:
            self._security.set_encryption_enabled(True)
        self._refresh_security_ui()
        self._server.notify_encryption_policy_changed()
        self._on_pairing_state_changed()

    def _on_loopback_plain_clicked(self, checked: bool) -> None:
        if self._security is None:
            return
        if checked:
            reply = QMessageBox.warning(
                self,
                tr("adv.warn_loopback_title", self._lang),
                tr("adv.warn_loopback_body", self._lang),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if reply != QMessageBox.StandardButton.Yes:
                self._refresh_security_ui()
                return
            self._security.set_loopback_plaintext_allowed(True)
        else:
            self._security.set_loopback_plaintext_allowed(False)
        self._refresh_security_ui()
        self._server.notify_encryption_policy_changed()
        self._on_pairing_state_changed()

    def _on_approval_requested_from_server(self, req: PendingApproval) -> None:
        # Silently allow our own built-in synthetic test stream once without touching paired_devices.json
        if self._synthetic_client_spki_hex and req.client_spki_hex == self._synthetic_client_spki_hex:
            req.resolve("once")
            return
        self.sig_approval_requested.emit(req)

    def _on_approval_requested(self, req: object) -> None:
        if not isinstance(req, PendingApproval):
            return
        self._pending_approval_queue.append(req)
        if self._current_approval is None:
            self._show_next_approval()

    def _show_next_approval(self) -> None:
        while self._pending_approval_queue:
            nxt = self._pending_approval_queue.pop(0)
            if nxt.decision:
                continue
            self._current_approval = nxt
            self._refresh_approval_banner_texts()
            self._approval_banner.setVisible(True)
            return
        self._current_approval = None
        self._approval_banner.setVisible(False)

    def _refresh_approval_banner_texts(self) -> None:
        self._approve_reject_btn.setText(tr("approve.reject", self._lang))
        self._approve_once_btn.setText(tr("approve.once", self._lang))
        self._approve_trust_btn.setText(tr("approve.trust", self._lang))
        req = self._current_approval
        if req is None:
            return
        self._approve_title_lbl.setText(
            tr("approve.title", self._lang, device=req.device_name, ip=req.peer_ip)
        )
        self._approve_sub_lbl.setText(
            f"{tr('approve.sas', self._lang, sas=req.sas_code)} · FP {req.client_short_fp[:10]}"
        )
        if req.will_replace_device:
            self._approve_warn_lbl.setText(
                tr("approve.replace_warn", self._lang, cur=req.will_replace_device)
            )
            self._approve_warn_lbl.setVisible(True)
        else:
            self._approve_warn_lbl.setVisible(False)

    def _resolve_current_approval(self, decision: str) -> None:
        req = self._current_approval
        if req is not None:
            req.resolve(decision)
        self._show_next_approval()
        self._refresh_security_ui()

    def _open_trusted_devices_dialog(self) -> None:
        if self._security is None:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(tr("trusted.title", self._lang))
        dlg.setMinimumWidth(420)
        dlg.setStyleSheet(DARK_STYLESHEET)
        v = QVBoxLayout(dlg)
        lst = QListWidget(dlg)
        v.addWidget(lst, 1)
        empty_lbl = QLabel(tr("trusted.empty", self._lang), dlg)
        empty_lbl.setObjectName("MutedLabel")
        empty_lbl.setWordWrap(True)
        v.addWidget(empty_lbl)

        def _populate() -> None:
            lst.clear()
            devs = self._security.list_trusted_clients()
            empty_lbl.setVisible(not devs)
            lst.setVisible(bool(devs))
            for d in devs:
                item = QListWidgetItem(f"{d.device_name}  ({d.short_fp})")
                item.setData(Qt.ItemDataRole.UserRole, d.client_spki_hex)
                lst.addItem(item)
            self._refresh_security_ui()

        row = QHBoxLayout()
        revoke_btn = QPushButton(tr("trusted.revoke", self._lang), dlg)
        clear_btn = QPushButton(tr("trusted.clear_all", self._lang), dlg)
        clear_btn.setObjectName("DangerBtn")
        close_btn = QPushButton(tr("trusted.close", self._lang), dlg)

        def _revoke() -> None:
            it = lst.currentItem()
            if it is not None:
                self._security.revoke_client(str(it.data(Qt.ItemDataRole.UserRole)))
                _populate()

        def _clear() -> None:
            self._security.clear_trusted_clients()
            _populate()

        revoke_btn.clicked.connect(_revoke)
        clear_btn.clicked.connect(_clear)
        close_btn.clicked.connect(dlg.accept)
        row.addWidget(revoke_btn)
        row.addWidget(clear_btn)
        row.addStretch(1)
        row.addWidget(close_btn)
        v.addLayout(row)
        _populate()
        apply_windows_dark_titlebar(dlg)
        dlg.exec()
        self._refresh_security_ui()

    def _open_firewall_diagnostics(self) -> None:
        port = self._server.bound_port if (self._server.is_running and self._server.bound_port > 0) else int(self._port_spin.value())
        diag = diagnose_firewall(port, interfaces=self._interfaces, lang=self._lang)
        lines = [diag.summary_for(self._lang)]
        if diag.public_tunnel_adapters:
            lbl = "Public/Tunnel NICs: " if self._lang == "en" else "公用配置虚拟网卡："
            lines.append(lbl + ", ".join(diag.public_tunnel_adapters))
        details = diag.details_for(self._lang)
        if details:
            lines.append(details)
        body = "\n\n".join(lines)
        if diag.can_elevate_windows:
            box = QMessageBox(self)
            box.setWindowTitle(tr("fw.title", self._lang))
            box.setIcon(QMessageBox.Icon.Warning if diag.severity == "warn" else QMessageBox.Icon.Information)
            box.setText(body)
            uac_btn = box.addButton(tr("fw.allow_uac", self._lang, port=port), QMessageBox.ButtonRole.ActionRole)
            box.addButton(QMessageBox.StandardButton.Close)
            box.exec()
            if box.clickedButton() is uac_btn:
                confirm = QMessageBox.question(
                    self,
                    tr("fw.title", self._lang),
                    tr("fw.uac_confirm", self._lang, port=port),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                if confirm == QMessageBox.StandardButton.Yes:
                    ok, msg = allow_port_windows_uac(port)
                    if ok:
                        QMessageBox.information(self, tr("fw.title", self._lang), msg)
                    else:
                        QMessageBox.warning(self, tr("fw.title", self._lang), msg)
        else:
            if diag.severity == "warn":
                QMessageBox.warning(self, tr("fw.title", self._lang), body)
            else:
                QMessageBox.information(self, tr("fw.title", self._lang), body)

    # ------------------------------------------------------------------ Built-in Synthetic Test
    def _toggle_synthetic_stream(self) -> None:
        if self._synthetic is not None and self._synthetic.is_running:
            self._stop_synthetic_stream()
            return

        if not self._server.is_running:
            self._toggle_server()
            if not self._server.is_running:
                return

        use_enc = bool(
            self._security is not None
            and not self._security.is_plaintext_allowed_for_ip("127.0.0.1")
        )
        client_ident = None
        expected_fp = None
        if use_enc and self._security is not None:
            client_ident = generate_ephemeral_client_identity("VCam-TestSource")
            self._synthetic_client_spki_hex = client_ident[4]
            expected_fp = self._security.server_short_fingerprint
        else:
            self._synthetic_client_spki_hex = ""

        self._synthetic = SyntheticH264Streamer(
            host="127.0.0.1",
            port=self._server.bound_port,
            width=1280,
            height=720,
            fps=30,
            encrypted=use_enc,
            expected_server_fingerprint=expected_fp,
            client_identity=client_ident,
        )
        self._synthetic.start()
        self._sim_btn.setText(tr("adv.sim_stop", self._lang))
        self._sim_btn.setIcon(load_icon("stop", PALETTE["text_primary"], 15))

    def _stop_synthetic_stream(self) -> None:
        self._synthetic_client_spki_hex = ""
        if self._synthetic is not None:
            self._synthetic.stop()
            self._synthetic = None
        self._sim_btn.setText(tr("adv.sim_start", self._lang))
        self._sim_btn.setIcon(load_icon("play-arrow", PALETTE["text_primary"], 15))

    # ------------------------------------------------------------------ Preview Timer & Shutdown
    def _on_ui_tick(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_fps_ts
        if elapsed >= 1.0:
            self._rx_fps = self._rx_frame_count / elapsed
            self._rx_frame_count = 0
            self._last_fps_ts = now
            self._latest_rx_mbps = self._server.pop_rx_bitrate_mbps(elapsed)
            self._decoder_backend_lbl.setText(self._format_decoder_backend_text())
            if self._vcam_mf_uac_btn is not None:
                self._vcam_mf_uac_btn.setVisible(
                    self._vcam_running and self._vcam.uses_mf_channel and not self._vcam.is_mf_attached
                )
            self._update_status_right_text()
            self._update_canvas_hud()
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
        repolish(*widgets)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._cfg.port = int(self._port_spin.value())
        self._cfg.obs_stream_port = int(self._obs_port_spin.value())
        backend_data = self._backend_combo.currentData()
        if backend_data:
            self._cfg.preferred_backend = str(backend_data)
        self._ui_timer.stop()
        self._zoom_throttle_timer.stop()
        self._hw_scale_debounce_timer.stop()
        if self._clean_feed_win is not None:
            self._clean_feed_win.close()
            self._clean_feed_win = None
        self._close_qr_dialog()
        self._adb_monitor.stop()
        self._stop_obs_shm_direct()
        self._obs_server.stop()
        self._stop_synthetic_stream()
        self._stop_vcam()
        self._server.stop()
        if self._security is not None:
            # Always restore default encrypted policy on exit (ephemeral guardrails never persist)
            self._security.reset_ephemeral_policy()
        self._decode_worker.stop()
        self._decoder.close()
        try:
            save_config(self._cfg)
        except OSError:
            pass
        super().closeEvent(event)
