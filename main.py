from __future__ import annotations

import ctypes
import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from app.config import APP_NAME
from app.widget import run_app


def _install_exception_hook() -> None:
    def handle(exc_type, exc_value, exc_tb):
        if QApplication.instance() is not None:
            QMessageBox.critical(None, APP_NAME, str(exc_value))

    sys.excepthook = handle


def main() -> int:
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "FloatTicker.1"
            )
        except Exception:
            pass
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    _install_exception_hook()
    if "--version" in sys.argv:
        print(APP_NAME)
        return 0
    return run_app(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
