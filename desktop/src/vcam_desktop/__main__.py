"""Entry point for `python -m vcam_desktop`."""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
import sys

from PySide6.QtWidgets import QApplication

from vcam_desktop import __version__
from vcam_desktop.debug_telemetry import TelemetryRecorder, env_flag, setup_debug_logging
from vcam_desktop.media.codec_probe import probe_desktop_codecs
from vcam_desktop.net.usb_adb import find_adb_binary
from vcam_desktop.rust_bridge import get_rust_core, rust_enabled
from vcam_desktop.ui.icons import load_app_icon
from vcam_desktop.ui.main_window import MainWindow
from vcam_desktop.ui.theme import apply_studio_theme

logger = logging.getLogger(__name__)


def _parse_cli_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="vcam-desktop", add_help=True)
    parser.add_argument("--smoke-test", action="store_true", help="Initialize main window and exit immediately")
    parser.add_argument("--debug", action="store_true", help="Enable DEBUG console + file logging and crash dump")
    parser.add_argument("--telemetry", action="store_true", help="Record 1Hz JSONL performance telemetry")
    parser.add_argument("--log-dir", type=Path, default=None, help="Directory for debug logs and telemetry")
    args, _unknown = parser.parse_known_args(argv)
    return args


def main() -> int:
    args = _parse_cli_args(sys.argv[1:])
    debug = bool(args.debug or env_flag("VCAM_DEBUG"))
    telemetry_on = bool(args.telemetry or env_flag("VCAM_TELEMETRY") or debug)
    log_dir = args.log_dir

    log_path, crash_path = setup_debug_logging(debug=debug, log_dir=log_dir)
    recorder: TelemetryRecorder | None = None
    if telemetry_on:
        try:
            recorder = TelemetryRecorder(log_dir=log_dir)
        except OSError as exc:
            logger.warning("Could not initialize telemetry recorder: %s", exc)

    if debug or args.smoke_test:
        rc = get_rust_core()
        rust_meta = rc.rust_core_info() if rc is not None else None
        probed = {k: (v.hw_decode, v.hw_backend) for k, v in probe_desktop_codecs().items()}
        logger.info(
            "[FIELD] Startup v%s | frozen=%s | VCAM_DECODER=%s | rust_enabled=%s (%s) | adb=%s | codecs=%s | log=%s | crash=%s | telemetry=%s",
            __version__,
            getattr(sys, "frozen", False),
            os.environ.get("VCAM_DECODER", "auto"),
            rust_enabled(),
            rust_meta,
            find_adb_binary(),
            probed,
            log_path,
            crash_path,
            recorder.path if recorder is not None else None,
        )

    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("io.github.bumieqwq.FrameVCam")
        except Exception:
            pass

    app = QApplication(sys.argv)
    app.setApplicationName("FrameVCam")
    app.setOrganizationName("FrameVCam")
    if sys.platform.startswith("linux"):
        app.setDesktopFileName("io.github.bumieqwq.FrameVCam")
    app.setWindowIcon(load_app_icon())
    apply_studio_theme(app)

    window = MainWindow(telemetry_recorder=recorder)
    if args.smoke_test:
        if recorder is not None:
            recorder.record(
                {
                    "event": "smoke_test",
                    "version": __version__,
                    "decoder_backend": window._decoder.active_backend,
                    "rust_enabled": rust_enabled(),
                }
            )
            recorder.close()
        window.close()
        app.processEvents()
        return 0
    window.show()
    try:
        return app.exec()
    finally:
        if recorder is not None:
            recorder.close()


if __name__ == "__main__":
    raise SystemExit(main())
