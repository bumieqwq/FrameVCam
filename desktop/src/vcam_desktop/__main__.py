"""Entry point for `python -m vcam_desktop`."""

from __future__ import annotations

import logging
import sys

from PySide6.QtWidgets import QApplication

from vcam_desktop.ui.main_window import MainWindow


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    app = QApplication(sys.argv)
    app.setApplicationName("VCam Desktop")
    app.setOrganizationName("VCam")

    window = MainWindow()
    if "--smoke-test" in sys.argv[1:]:
        window.close()
        app.processEvents()
        return 0
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
