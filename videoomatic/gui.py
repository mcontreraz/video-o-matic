"""PySide6 desktop GUI entry point (Phase I-1, ADR-0002/0007, FR-E28).

Import-safe launcher: the Qt classes live in `gui_impl` and are loaded only
when the GUI is actually requested (`python -m videoomatic gui` or the CLI
`gui` command) — importing this module never requires PySide6 (AGENTS.md).

The shell is a working project editor (clips add/reorder/remove, BGM,
transition, text overlay, fades) with atomic save/load and a **sequence
preview** painted from the real `Director.plan()` + BGM beat grid. Frame
preview and the render worker arrive in Phase I-2 (they need Phase H).
"""

from __future__ import annotations

import os
import sys

from . import __version__
from .gui_theme import QSS


def run() -> int:
    """Launch the desktop GUI (requires PySide6); returns the app exit code."""
    try:
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication
    except ImportError as exc:  # pragma: no cover
        print(f"PySide6 is required for the GUI: pip install PySide6 ({exc})",
              file=sys.stderr)
        return 2

    from .gui_impl import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("video-o-matic")
    app.setStyleSheet(QSS)
    window = MainWindow()
    window.show()
    # Test hook: VIDEOOMATIC_GUI_SMOKE=1 quits after a short tick so the
    # launch can be verified headless (offscreen) without blocking.
    if os.environ.get("VIDEOOMATIC_GUI_SMOKE") == "1":
        # Close the window (not just app.quit): closeEvent shuts down the
        # media worker so the process exits cleanly.
        QTimer.singleShot(300, window.close)
    return app.exec()


if __name__ == "__main__":
    sys.exit(run())
