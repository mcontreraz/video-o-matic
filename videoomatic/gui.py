"""PySide6 desktop GUI (Phase 2 scaffold, ADR-0002).

Implements the shell of the prototype's timeline-focus layout with the
Material 3 dark theme: menu bar, left icon rail, media/preview panels, track
headers and a beat-grid timeline painted on a QWidget.

The timeline already demonstrates the BPM core: a ruler with beat ticks and a
playhead, plus one video lane and one audio lane. Frame preview (Director →
QImage) and QMediaPlayer AV-synced playback land with the Phase 7 renderer.

Run with:  python -m videoomatic gui
Requires:  pip install PySide6
"""

from __future__ import annotations

import math
import sys

from . import __version__
from .gui_theme import QSS

# Sample beat grid so the scaffold demonstrates the BPM core without an audio
# file: 120 BPM, 4/4, first bar at 1.0s. Replaced by bpm.detect_beat_info().
_SAMPLE_BEATS = tuple(1.0 + i * (60.0 / 120.0) for i in range(64))
_SAMPLE_DOWNBEATS = _SAMPLE_BEATS[0::4]
_SAMPLE_PX_PER_SEC = 40.0


def run() -> int:
    try:
        from PySide6.QtCore import QPointF, QRectF, Qt
        from PySide6.QtGui import QColor, QPainter, QPen
        from PySide6.QtWidgets import (
            QApplication, QFrame, QHBoxLayout, QLabel, QMainWindow, QMenuBar,
            QPushButton, QScrollArea, QSplitter, QStatusBar, QVBoxLayout, QWidget,
        )
    except ImportError as exc:  # pragma: no cover
        print(f"PySide6 is required for the GUI: pip install PySide6 ({exc})",
              file=sys.stderr)
        return 2

    # ------------------------------------------------------------------ #
    # Timeline widget: beat ruler + lanes + playhead
    # ------------------------------------------------------------------ #
    class TimelineWidget(QWidget):
        def __init__(self, parent=None):
            super().__init__(parent)
            self.playhead_sec = 8.0
            self.setMinimumHeight(160)

        def paintEvent(self, event):  # noqa: N802 (Qt naming)
            painter = QPainter(self)
            painter.setRenderHint(QPainter.Antialiasing, False)

            # grid
            painter.fillRect(self.rect(), QColor("#1d2027"))
            pen = QPen(QColor("#272a31"))
            pen.setWidth(1)
            painter.setPen(pen)
            x = 0
            while x < self.width():
                painter.drawLine(x, 0, x, self.height())
                x += 20

            # ruler row (h=24): seconds + beat ticks
            ruler_h = 24
            painter.fillRect(0, 0, self.width(), ruler_h, QColor("#272a31"))
            painter.setPen(QPen(QColor("#c2c6d6")))
            beat_pen = QPen(QColor("#ebb2ff"))
            downbeat_pen = QPen(QColor("#ffb786"))
            downbeat_pen.setWidth(2)
            for beat in _SAMPLE_BEATS:
                bx = int(beat * _SAMPLE_PX_PER_SEC)
                if bx > self.width():
                    break
                if beat in _SAMPLE_DOWNBEATS:
                    painter.setPen(downbeat_pen)
                    painter.drawLine(bx, ruler_h - 8, bx, ruler_h)
                else:
                    painter.setPen(beat_pen)
                    painter.drawLine(bx, ruler_h - 4, bx, ruler_h)
            painter.setPen(QPen(QColor("#8c909f")))
            for sec in range(0, int(self.width() / _SAMPLE_PX_PER_SEC) + 1, 5):
                sx = int(sec * _SAMPLE_PX_PER_SEC)
                painter.drawText(sx + 4, 14, f"{sec:02d}s")

            # video lane
            lane_y = ruler_h
            lane_h = 64
            painter.fillRect(0, lane_y, self.width(), lane_h, QColor("#1d2027"))
            painter.setPen(QPen(QColor("#ffb786")))
            painter.setBrush(QColor("#e0730f"))
            painter.drawRect(4, lane_y + 4, 220, lane_h - 8)
            painter.setPen(QColor("#461f00"))
            painter.drawText(10, lane_y + 22, "Scene_01.mp4")
            painter.drawText(10, lane_y + 40, "5.0s  (snapped to beat)")

            # audio lane
            lane_y += lane_h
            lane_h = 80
            painter.fillRect(0, lane_y, self.width(), lane_h, QColor("#1d2027"))
            painter.setPen(QPen(QColor("#adc6ff")))
            painter.setBrush(QColor("#4d8eff"))
            painter.drawRect(4, lane_y + 4, 380, lane_h - 8)
            painter.setPen(QColor("#00285d"))
            painter.drawText(10, lane_y + 22, "music.wav")
            painter.drawText(10, lane_y + 40, f"BPM 120 — beat grid above")

            # playhead
            painter.setPen(QPen(QColor("#adc6ff"), 1))
            px = int(self.playhead_sec * _SAMPLE_PX_PER_SEC)
            painter.drawLine(px, 0, px, self.height())
            painter.setBrush(QColor("#adc6ff"))
            painter.drawPolygon(
                [QPointF(px - 4, 0), QPointF(px + 4, 0), QPointF(px, 8)]
            )

    # ------------------------------------------------------------------ #
    # Main window
    # ------------------------------------------------------------------ #
    class MainWindow(QMainWindow):
        def __init__(self):
            super().__init__()
            self.setWindowTitle(f"video-o-matic {__version__} — Timeline")
            self.resize(1280, 800)

            bar = QMenuBar(self)
            for label in ("File", "Edit", "View", "Tools", "Help"):
                bar.addMenu(label)
            self.setMenuBar(bar)

            central = QWidget()
            root = QVBoxLayout(central)
            root.setContentsMargins(2, 2, 2, 2)
            root.setSpacing(2)

            split = QSplitter(Qt.Vertical)
            split.addWidget(self._build_upper_panels())
            split.addWidget(self._build_timeline_panel())
            split.setSizes([260, 540])
            root.addWidget(split)

            self.setCentralWidget(central)
            self.statusBar().showMessage("scaffold — renderer (Phase 7) pending")

        def _panel(self, title: str, body: QWidget) -> QWidget:
            panel = QFrame()
            panel.setObjectName("panel")
            layout = QVBoxLayout(panel)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
            header = QFrame()
            header.setObjectName("panelHeader")
            header.setFixedHeight(24)
            h_layout = QHBoxLayout(header)
            h_layout.setContentsMargins(8, 0, 8, 0)
            label = QLabel(title)
            label.setObjectName("trackHeader")
            h_layout.addWidget(label)
            h_layout.addStretch(1)
            layout.addWidget(header)
            layout.addWidget(body, 1)
            return panel

        def _build_upper_panels(self) -> QWidget:
            container = QWidget()
            layout = QHBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(2)

            # media bin placeholder
            media = QFrame()
            media.setObjectName("panel")
            media_layout = QVBoxLayout(media)
            media_layout.setContentsMargins(0, 0, 0, 0)
            label = QLabel("Project Media")
            label.setObjectName("trackHeader")
            media_layout.addWidget(label)
            hint = QLabel("Drop videos here (Phase 2)")
            hint.setStyleSheet("color: #8c909f; padding: 8px;")
            media_layout.addWidget(hint, 1)
            layout.addWidget(media, 1)

            # video preview placeholder
            preview = QFrame()
            preview.setObjectName("previewFrame")
            preview_layout = QVBoxLayout(preview)
            preview_layout.setContentsMargins(0, 0, 0, 0)
            preview_label = QLabel("Video Preview")
            preview_label.setObjectName("trackHeader")
            preview_layout.addWidget(preview_label)
            preview_hint = QLabel("Director → QImage (Phase 7)")
            preview_hint.setAlignment(Qt.AlignCenter)
            preview_hint.setStyleSheet("color: #8c909f;")
            preview_layout.addWidget(preview_hint, 1)
            transport = QHBoxLayout()
            for symbol in ("skip_previous", "play_arrow", "stop", "skip_next"):
                btn = QPushButton(symbol)
                btn.setEnabled(False)
                btn.setFixedSize(28, 28)
                transport.addWidget(btn)
            transport.addStretch(1)
            preview_layout.addLayout(transport)
            layout.addWidget(preview, 2)
            return container

        def _build_timeline_panel(self) -> QWidget:
            panel = QFrame()
            panel.setObjectName("panel")
            layout = QVBoxLayout(panel)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)

            header = QFrame()
            header.setObjectName("panelHeader")
            header.setFixedHeight(32)
            h = QHBoxLayout(header)
            h.setContentsMargins(8, 0, 8, 0)
            add_btn = QPushButton("+ Add Track")
            add_btn.setEnabled(False)
            h.addWidget(add_btn)
            h.addStretch(1)
            bpm_label = QLabel("BPM 120 · 4/4 · beat grid")
            bpm_label.setObjectName("trackHeader")
            h.addWidget(bpm_label)
            layout.addWidget(header)

            body = QWidget()
            body_layout = QHBoxLayout(body)
            body_layout.setContentsMargins(0, 0, 0, 0)
            body_layout.setSpacing(0)

            # track headers
            headers = QFrame()
            headers.setFixedWidth(180)
            headers_layout = QVBoxLayout(headers)
            headers_layout.setContentsMargins(8, 24, 8, 0)
            headers_layout.setSpacing(0)
            for text, color in (
                ("V1 · Video", "#ffb786"),
                ("V2 · Overlays", "#ebb2ff"),
                ("A1 · Music", "#adc6ff"),
            ):
                row = QLabel(text)
                row.setObjectName("trackHeader")
                row.setStyleSheet(f"color: {color}; padding: 22px 0; border-bottom: 1px solid #424754;")
                headers_layout.addWidget(row)
            headers_layout.addStretch(1)
            body_layout.addWidget(headers)

            timeline = TimelineWidget()
            body_layout.addWidget(timeline, 1)
            layout.addWidget(body, 1)
            return panel

    app = QApplication(sys.argv)
    app.setApplicationName("video-o-matic")
    app.setStyleSheet(QSS)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(run())
