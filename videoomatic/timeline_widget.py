"""Timeline widget + horizontal scroll viewport (T068 split of gui_impl)."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QScrollArea, QWidget

from .gui_shared import PX_PER_SEC, _LANE_H, _RULER_H

class TimelineWidget(QWidget):
    """Sequence preview painted from the real `Plan` (T039).

    The playhead is navigable (click to scrub, T040): `playhead_changed` fires
    so the master frame preview can decode the frame at that position.
    """

    playhead_changed = Signal(float)
    playhead_positioned = Signal(float)  # also emitted by playback/rewind

    def __init__(self, parent=None):
        super().__init__(parent)
        self.plan = None
        self.project = None
        self.beats_sec: tuple[float, ...] = ()
        self.downbeats_sec: tuple[float, ...] = ()
        self.bpm: float | None = None
        self.error_message: str | None = None
        self.playhead_sec = 0.0
        self.setMinimumHeight(180)
        self.setFocusPolicy(Qt.ClickFocus)   # scrub also arms the space key

    def mousePressEvent(self, event):  # noqa: N802 (Qt naming)
        sec = max(0.0, event.position().x() / PX_PER_SEC)
        if self.plan is not None:
            sec = min(sec, self.plan.total_duration_sec)
        self.playhead_sec = sec
        self.playhead_changed.emit(sec)
        self.playhead_positioned.emit(sec)
        self.update()

    def set_playhead(self, sec: float):
        """Move the playhead without emitting `playhead_changed` (transport).

        Playback ticks and Stop rewind repaint the line directly; the scrub
        path keeps emitting the signal so the master preview follows.
        """
        if self.plan is not None:
            sec = min(sec, self.plan.total_duration_sec)
        self.playhead_sec = max(0.0, sec)
        self.playhead_positioned.emit(self.playhead_sec)
        self.update()

    def set_plan(self, plan, beats=(), downbeats=(), bpm=None):
        self.plan = plan
        self.beats_sec = tuple(beats)
        self.downbeats_sec = tuple(downbeats)
        self.bpm = bpm
        self.error_message = None
        # Canvas sizes to the whole plan (PR #16 review): the horizontal
        # QScrollArea exposes every cut, not just the viewport width.
        total = plan.total_duration_sec if plan is not None else 0.0
        self.setMinimumWidth(int(total * PX_PER_SEC) + 40)
        self.update()

    def set_error(self, message: str):
        """Show an explicit invalid-plan state instead of a stale preview."""
        self.plan = None
        self.project = None
        self.beats_sec = ()
        self.downbeats_sec = ()
        self.bpm = None
        self.error_message = message
        self.setMinimumWidth(40)
        self.update()

    def _x(self, sec: float) -> int:
        return int(sec * PX_PER_SEC)

    def paintEvent(self, event):  # noqa: N802 (Qt naming)
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#1d2027"))
        pen = QPen(QColor("#272a31"))
        painter.setPen(pen)
        x = 0
        while x < self.width():
            painter.drawLine(x, 0, x, self.height())
            x += 20

        # ---- ruler: seconds + source beat grid ------------------------ #
        painter.fillRect(0, 0, self.width(), _RULER_H, QColor("#272a31"))
        beat_pen = QPen(QColor("#ebb2ff"))
        down_pen = QPen(QColor("#ffb786"))
        down_pen.setWidth(2)
        for beat in self.beats_sec:
            bx = self._x(beat)
            if bx > self.width():
                break
            if beat in self.downbeats_sec:
                painter.setPen(down_pen)
                painter.drawLine(bx, _RULER_H - 8, bx, _RULER_H)
            else:
                painter.setPen(beat_pen)
                painter.drawLine(bx, _RULER_H - 4, bx, _RULER_H)
        painter.setPen(QPen(QColor("#8c909f")))
        for sec in range(0, int(self.width() / PX_PER_SEC) + 1, 5):
            painter.drawText(self._x(sec) + 4, 14, f"{sec:02d}s")

        plan = self.plan
        if plan is None:
            painter.setPen(QColor("#8c909f"))
            painter.drawText(12, _RULER_H + 40,
                             self.error_message
                             or "no plan — add clips to the project")
            return

        # ---- video lane: one block per cut ---------------------------- #
        y = _RULER_H
        painter.fillRect(0, y, self.width(), _LANE_H, QColor("#14171c"))
        for i, cut in enumerate(plan.cuts):
            x0 = self._x(cut.start_sec)
            w = max(4, self._x(cut.duration_sec))
            if cut.snapped:
                painter.setPen(QPen(QColor("#ffb786")))
                painter.setBrush(QColor("#8a4a0d"))
            else:
                painter.setPen(QPen(QColor("#4d8eff")))
                painter.setBrush(QColor("#1e4e8f"))
            painter.drawRect(x0 + 2, y + 4, w - 4, _LANE_H - 8)
            painter.setPen(QColor("#dfe4f2"))
            painter.drawText(x0 + 8, y + 22, f"clip {cut.index + 1}")
            painter.drawText(x0 + 8, y + 40,
                             f"{cut.duration_sec:.1f}s"
                             + ("  [snapped]" if cut.snapped else ""))
        y += _LANE_H

        # ---- audio lane: the musical audio embedded in every source ---- #
        painter.fillRect(0, y, self.width(), _LANE_H, QColor("#14171c"))
        project = self.project
        if project and project.sources:
            for cut in plan.cuts:
                x0 = self._x(cut.start_sec)
                w = max(4, self._x(cut.duration_sec))
                painter.setPen(QPen(QColor("#adc6ff")))
                painter.setBrush(QColor("#2a3f6e"))
                painter.drawRect(x0 + 2, y + 4, w - 4, _LANE_H - 8)
                painter.setPen(QColor("#c9d6ff"))
                name = Path(project.sources[cut.index].source_path).name
                painter.drawText(x0 + 8, y + 26, name)
                if cut.index == 0 and self.bpm:
                    painter.drawText(x0 + 8, y + 44,
                                     f"{self.bpm:.1f} BPM · source grid")
        else:
            painter.setPen(QColor("#8c909f"))
            painter.drawText(12, y + 34, "add videos to create musical tracks")
        y += _LANE_H

        # ---- playhead (navigable, T040) ------------------------------- #
        painter.setPen(QPen(QColor("#adc6ff"), 1))
        px = self._x(self.playhead_sec)
        painter.drawLine(px, 0, px, y)
        painter.setBrush(QColor("#adc6ff"))
        painter.drawPolygon(
            [QPointF(px - 4, 0), QPointF(px + 4, 0), QPointF(px, 8)])


class TimelineScrollArea(QScrollArea):
    """Horizontal timeline viewport with predictable wheel/trackpad input.

    Qt ignores a regular vertical mouse wheel when its vertical bar is off.
    For this one-dimensional timeline that makes the canvas appear frozen
    unless the user knows the platform-specific horizontal gesture. Route
    either wheel axis to the horizontal bar.
    """

    def scroll_by(self, delta: int) -> None:
        bar = self.horizontalScrollBar()
        bar.setValue(max(bar.minimum(), min(bar.maximum(),
                                            bar.value() + int(delta))))

    def wheelEvent(self, event):  # noqa: N802 (Qt naming)
        pixel = event.pixelDelta()
        angle = event.angleDelta()
        raw = pixel.x() or pixel.y() or angle.x() or angle.y()
        if raw and self.horizontalScrollBar().maximum() > 0:
            self.scroll_by(-raw)
            event.accept()
            return
        super().wheelEvent(event)

    def reveal_time(self, time_sec: float) -> None:
        """Keep the playhead visible without pinning it to the viewport edge."""
        bar = self.horizontalScrollBar()
        x = int(max(0.0, time_sec) * PX_PER_SEC)
        margin = min(80, max(20, self.viewport().width() // 5))
        left = bar.value()
        right = left + self.viewport().width()
        if x < left + margin:
            bar.setValue(max(bar.minimum(), x - margin))
        elif x > right - margin:
            bar.setValue(min(bar.maximum(),
                             x - self.viewport().width() + margin))

