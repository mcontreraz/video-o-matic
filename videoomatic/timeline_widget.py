"""Timeline widget: multilayer lanes + horizontal scroll viewport (T070).

Three lanes share the single `Director` clock (FR-E35): videos (the plan
cuts), transitions (per-boundary `TransitionCue` windows) and overlays (the
editable `Timeline` items). Overlay bodies drag (start moves, duration is
preserved — FR-E32), edge handles trim the window, and the playhead stays
navigable (click to scrub). Zoom is a pure viewport transform (FR-E30):
`Cmd+wheel` on macOS / `Ctrl+wheel` on Windows/Linux zooms under the cursor,
a plain wheel scrolls, and `+`/`−`/Fit complete the navigation. Zoom never
mutates the Project — the widget only emits edits for the controller to apply
through the pure `timeline.py` functions (FR-E36).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QScrollArea, QWidget

from .gui_shared import PX_PER_SEC, _LANE_H, _RULER_H
from .models import TransitionConfig
from .timeline import ImageTimelineItem, TextTimelineItem, VideoTimelineItem

ZOOM_MIN = 5.0        # px per second
ZOOM_MAX = 600.0
ZOOM_STEP = 1.25
_HANDLE_PX = 7        # edge-handle hit/grab half-width in px
_MIN_WINDOW_PX = 6    # minimum painted window width in px


@dataclass(frozen=True)
class CueWindow:
    """A transition window painted in the transition lane."""

    boundary_index: int
    kind: str
    start_sec: float
    end_sec: float
    source: str          # "manual" | "auto" | "legacy"


def cue_windows(plan, timeline, default: TransitionConfig | None) -> tuple:
    """Transition windows on the shared plan clock (pure, FR-E35).

    Phase J (`timeline` present): each boundary resolves its own
    (kind, overlap) — the window is `[incoming_start, incoming_start +
    overlap]`, inside both clips (FR-E33/E34). Legacy plans (`timeline` is
    None) keep the historical centered window `[cut ± td/2]`.
    """
    from .timeline import resolve_boundary_overlaps

    if plan is None or not plan.cuts:
        return ()
    out: list[CueWindow] = []
    cuts = plan.cuts
    if timeline is not None and default is not None:
        for i, (kind, overlap) in enumerate(
                resolve_boundary_overlaps(timeline, len(cuts), default)):
            if i + 1 >= len(cuts):
                continue
            source = "manual"
            from .timeline import transition_cue_for
            cue = transition_cue_for(timeline, i)
            if cue is None:
                source = "auto"
            elif cue.source == "manual":
                source = "manual"
            if kind == "cut" or overlap <= 0:
                start = cuts[i + 1].start_sec
                out.append(CueWindow(i, kind, start, start, source))
                continue
            start = cuts[i + 1].start_sec
            out.append(CueWindow(i, kind, start, start + overlap, source))
        return tuple(out)
    # Legacy: one global transition, window centered on each cut.
    if plan.transition_kind == "cut" or plan.transition_duration_sec <= 0:
        return ()
    td = plan.transition_duration_sec
    half = td / 2.0
    out = []
    for i in range(len(cuts) - 1):
        boundary = cuts[i + 1].start_sec
        out.append(CueWindow(i, plan.transition_kind,
                             boundary - half, boundary + half, "legacy"))
    return tuple(out)


class TimelineWidget(QWidget):
    """Sequence preview painted from the real `Plan` + editable `Timeline`.

    The playhead is navigable (click to scrub, T040): `playhead_changed`
    fires so the master frame preview can decode the frame at that position.
    Overlay edits are emitted as signals — the widget never writes the
    Project itself (FR-E36); the controller applies `timeline.py` mutations.
    """

    playhead_changed = Signal(float)
    playhead_positioned = Signal(float)  # also emitted by playback/rewind
    item_selected = Signal(str)          # timeline item id ("" = none)
    transition_selected = Signal(int)    # boundary index (-1 = none)
    item_moved = Signal(str, float)      # id, new start_sec (body drag)
    item_trimmed = Signal(str, float, float)  # id, start_sec, end_sec

    LANE_VIDEO = 0
    LANE_TRANSITION = 1
    LANE_OVERLAY = 2

    _KIND_COLORS = {
        "text": QColor("#ffd27a"),
        "image": QColor("#7ad1ff"),
        "video": QColor("#c58fff"),
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.plan = None
        self.project = None
        self.timeline = None            # display model (Timeline | None)
        self.beats_sec: tuple[float, ...] = ()
        self.downbeats_sec: tuple[float, ...] = ()
        self.bpm: float | None = None
        self.error_message: str | None = None
        self.playhead_sec = 0.0
        self.selected_item_id: str | None = None
        self.selected_transition: int = -1
        self._px_per_sec = float(PX_PER_SEC)
        self._drag: dict | None = None  # body/handle drag state
        self.setMinimumHeight(_RULER_H + 3 * _LANE_H + 12)
        self.setFocusPolicy(Qt.ClickFocus)   # scrub also arms the space key

    # ---- lane geometry ------------------------------------------------ #
    def _x(self, sec: float) -> int:
        return int(sec * self._px_per_sec)

    def _sec(self, x: float) -> float:
        return x / self._px_per_sec

    def _lane_y(self, lane: int) -> int:
        return _RULER_H + lane * _LANE_H

    # ---- zoom (pure viewport transform, FR-E30) ----------------------- #
    def zoom_at(self, anchor_sec: float, factor: float) -> None:
        """Multiply the scale, keeping `anchor_sec` at its current x."""
        self.set_zoom(self._px_per_sec * factor)

    def set_zoom(self, px_per_sec: float) -> None:
        scale = min(ZOOM_MAX, max(ZOOM_MIN, float(px_per_sec)))
        self._px_per_sec = scale
        self._resize_for_plan()
        self.update()

    def fit_zoom(self, viewport_width: float) -> None:
        """Fit: 100% of the plan inside the viewport (SC-E30)."""
        total = self.plan.total_duration_sec if self.plan is not None else 0.0
        if total <= 0:
            return
        self.set_zoom(max(1.0, (viewport_width - 20) / total))

    def _resize_for_plan(self):
        total = self.plan.total_duration_sec if self.plan is not None else 0.0
        self.setMinimumWidth(int(total * self._px_per_sec) + 40)

    # ---- data --------------------------------------------------------- #
    def set_plan(self, plan, beats=(), downbeats=(), bpm=None):
        self.plan = plan
        self.beats_sec = tuple(beats)
        self.downbeats_sec = tuple(downbeats)
        self.bpm = bpm
        self.error_message = None
        # Canvas sizes to the whole plan (PR #16 review): the horizontal
        # QScrollArea exposes every cut, not just the viewport width.
        self._resize_for_plan()
        self.update()

    def set_timeline(self, timeline):
        """Display model for the transition/overlay lanes (FR-E35)."""
        self.timeline = timeline
        self.update()

    def set_error(self, message: str):
        """Show an explicit invalid-plan state instead of a stale preview."""
        self.plan = None
        self.project = None
        self.timeline = None
        self.beats_sec = ()
        self.downbeats_sec = ()
        self.bpm = None
        self.error_message = message
        self.setMinimumWidth(40)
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

    # ---- hit-testing -------------------------------------------------- #
    def _overlay_items(self) -> list:
        if self.timeline is None:
            return []
        # z-order stacking: higher z on top for hit-testing.
        return sorted(self.timeline.items, key=lambda it: it.z_order)

    def _item_rect(self, it) -> tuple[int, int, int, int]:
        x0 = self._x(it.start_sec)
        x1 = self._x(it.end_sec)
        if x1 - x0 < _MIN_WINDOW_PX:
            x1 = x0 + _MIN_WINDOW_PX
        y = self._lane_y(self.LANE_OVERLAY)
        return (x0, y + 4, x1 - x0, _LANE_H - 8)

    def _hit_overlay(self, pos: QPointF):
        """(item, edge) under `pos`; edge is None|"start"|"end"."""
        x, y = pos.x(), pos.y()
        for it in reversed(self._overlay_items()):
            rx, ry, rw, rh = self._item_rect(it)
            if not (ry <= y <= ry + rh):
                continue
            if abs(x - rx) <= _HANDLE_PX and rx - _HANDLE_PX <= x <= rx + _HANDLE_PX:
                return it, "start"
            if abs(x - (rx + rw)) <= _HANDLE_PX:
                return it, "end"
            if rx <= x <= rx + rw:
                return it, None
            return None, None
        return None, None

    def _hit_transition(self, pos: QPointF) -> int | None:
        y = pos.y()
        lane_y = self._lane_y(self.LANE_TRANSITION)
        if not (lane_y <= y <= lane_y + _LANE_H):
            return None
        sec = self._sec(pos.x())
        windows = self._cue_windows()
        for win in windows:
            grab = max(6 / self._px_per_sec,
                       (win.end_sec - win.start_sec) / 2.0)
            if win.start_sec - grab <= sec <= win.end_sec + grab:
                return win.boundary_index
        return None

    def _cue_windows(self) -> tuple:
        default = self.project.transition if self.project is not None else None
        return cue_windows(self.plan, self.timeline, default)

    # ---- mouse: scrub, select, drag, trim ----------------------------- #
    def mousePressEvent(self, event):  # noqa: N802 (Qt naming)
        pos = event.position()
        item, edge = self._hit_overlay(pos)
        if item is not None:
            self.selected_item_id = item.id
            self.selected_transition = -1
            self.item_selected.emit(item.id)
            self.transition_selected.emit(-1)
            if edge is None:
                self._drag = {"id": item.id, "edge": None,
                              "offset": self._sec(pos.x()) - item.start_sec}
            else:
                self._drag = {"id": item.id, "edge": edge}
            self.update()
            return
        boundary = self._hit_transition(pos)
        if boundary is not None:
            self.selected_item_id = None
            self.selected_transition = boundary
            self.item_selected.emit("")
            self.transition_selected.emit(boundary)
            self.update()
            return
        self.selected_item_id = None
        self.selected_transition = -1
        self.item_selected.emit("")
        self.transition_selected.emit(-1)
        sec = max(0.0, self._sec(pos.x()))
        if self.plan is not None:
            sec = min(sec, self.plan.total_duration_sec)
        self.playhead_sec = sec
        self.playhead_changed.emit(sec)
        self.playhead_positioned.emit(sec)
        self.update()

    def mouseMoveEvent(self, event):  # noqa: N802 (Qt naming)
        if self._drag is None or self.timeline is None:
            return
        sec = self._sec(event.position().x())
        item_id = self._drag["id"]
        if self._drag["edge"] is None:
            new_start = max(0.0, sec - self._drag["offset"])
            try:
                from .timeline import move_item
                self.timeline = move_item(self.timeline, item_id, new_start)
            except Exception:
                return
        else:
            try:
                from .timeline import trim_item
                min_sec = 2.0 / self._px_per_sec
                edge = self._drag["edge"]
                self.timeline = trim_item(
                    self.timeline, item_id, minimum_sec=min_sec,
                    **({"start_sec": sec} if edge == "start"
                       else {"end_sec": sec}))
            except Exception:
                return
        self.update()

    def mouseReleaseEvent(self, event):  # noqa: N802 (Qt naming)
        if self._drag is None:
            return
        drag, self._drag = self._drag, None
        item_id = drag["id"]
        if self.timeline is None:
            return
        item = next((it for it in self.timeline.items if it.id == item_id),
                    None)
        if item is None:
            return
        if drag["edge"] is None:
            self.item_moved.emit(item_id, item.start_sec)
        else:
            self.item_trimmed.emit(item_id, item.start_sec, item.end_sec)

    # ---- painting ----------------------------------------------------- #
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
        step = 5
        if self._px_per_sec < 12:
            step = 30
        elif self._px_per_sec < 25:
            step = 15
        for sec in range(0, int(self.width() / self._px_per_sec) + step,
                         step):
            painter.drawText(self._x(sec) + 4, 14, f"{sec:02d}s")

        plan = self.plan
        if plan is None:
            painter.setPen(QColor("#8c909f"))
            painter.drawText(12, _RULER_H + 40,
                             self.error_message
                             or "no plan — add clips to the project")
            return

        # ---- video lane: one block per cut ---------------------------- #
        y = self._lane_y(self.LANE_VIDEO)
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

        # ---- transition lane: per-boundary cue windows (FR-E35) ------- #
        y = self._lane_y(self.LANE_TRANSITION)
        painter.fillRect(0, y, self.width(), _LANE_H, QColor("#14171c"))
        project = self.project
        if project and project.sources and len(plan.cuts) > 1:
            for win in self._cue_windows():
                x0 = self._x(win.start_sec)
                w = max(_MIN_WINDOW_PX, self._x(win.end_sec) - x0)
                selected = win.boundary_index == self.selected_transition
                painter.setPen(QPen(
                    QColor("#ffd27a") if selected else QColor("#ff9d4d"), 2))
                painter.setBrush(QColor("#5a3c12"))
                painter.drawRect(x0 + 2, y + 8, w - 4, _LANE_H - 16)
                painter.setPen(QColor("#ffe1b3"))
                dur = win.end_sec - win.start_sec
                painter.drawText(x0 + 8, y + 24,
                                 f"{win.kind} · {dur:.1f}s"
                                 + (f" [{win.source}]"
                                    if win.source == "manual" else ""))
        else:
            painter.setPen(QColor("#8c909f"))
            painter.drawText(12, y + 34,
                             "add clips to see transition windows")

        # ---- overlay lane: editable timeline items (T070) ------------- #
        y = self._lane_y(self.LANE_OVERLAY)
        painter.fillRect(0, y, self.width(), _LANE_H, QColor("#14171c"))
        if self._overlay_items():
            for it in self._overlay_items():
                rx, ry, rw, rh = self._item_rect(it)
                kind = ("text" if isinstance(it, TextTimelineItem)
                        else "image" if isinstance(it, ImageTimelineItem)
                        else "video")
                color = self._KIND_COLORS[kind]
                selected = it.id == self.selected_item_id
                painter.setPen(QPen(color, 2 if selected else 1))
                painter.setBrush(QColor(color).darker(320))
                painter.drawRect(rx, ry, rw, rh)
                painter.setPen(QColor("#ffffff"))
                label = (it.text[:14] if kind == "text"
                         else Path(getattr(it, "path", "")).name[:14]
                         if getattr(it, "path", "") else kind)
                painter.drawText(rx + 4, ry + 20, f"{label}")
                painter.drawText(rx + 4, ry + 38,
                                 f"{it.start_sec:.1f}–{it.end_sec:.1f}s")
                if selected:
                    painter.setBrush(QColor("#ffffff"))
                    painter.drawRect(rx - 3, ry + rh // 2 - 4, 6, 8)
                    painter.drawRect(rx + rw - 3, ry + rh // 2 - 4, 6, 8)
        else:
            painter.setPen(QColor("#8c909f"))
            painter.drawText(12, y + 34,
                             "text/image/video overlays appear here")

        # ---- playhead (navigable, T040) ------------------------------- #
        painter.setPen(QPen(QColor("#adc6ff"), 1))
        px = self._x(self.playhead_sec)
        bottom = self._lane_y(self.LANE_OVERLAY) + _LANE_H
        painter.drawLine(px, 0, px, bottom)
        painter.setBrush(QColor("#adc6ff"))
        painter.drawPolygon(
            [QPointF(px - 4, 0), QPointF(px + 4, 0), QPointF(px, 8)])


class TimelineScrollArea(QScrollArea):
    """Horizontal timeline viewport with wheel zoom + predictable scrolling.

    `Cmd+wheel` (macOS) / `Ctrl+wheel` (Windows/Linux) zooms under the
    cursor (FR-E30); a plain wheel scrolls either axis horizontally. Zoom is
    a viewport transform — it never touches the Project.
    """

    def scroll_by(self, delta: int) -> None:
        bar = self.horizontalScrollBar()
        bar.setValue(max(bar.minimum(), min(bar.maximum(),
                                            bar.value() + int(delta))))

    def zoom_at_cursor(self, cursor_x: float, factor: float) -> None:
        widget = self.widget()
        bar = self.horizontalScrollBar()
        if widget is None or not isinstance(widget, TimelineWidget):
            return
        anchor_sec = widget._sec(bar.value() + cursor_x)
        old_scale = widget._px_per_sec
        widget.set_zoom(old_scale * factor)
        new_value = int(anchor_sec * widget._px_per_sec - cursor_x)
        bar.setValue(max(bar.minimum(), min(bar.maximum(), new_value)))

    def wheelEvent(self, event):  # noqa: N802 (Qt naming)
        if event.modifiers() & (Qt.ControlModifier | Qt.MetaModifier):
            pixel = event.pixelDelta()
            angle = event.angleDelta()
            raw = pixel.y() or pixel.x() or angle.y() or angle.x()
            if raw:
                self.zoom_at_cursor(event.position().x(),
                                    1.25 if raw > 0 else 0.8)
                event.accept()
                return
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
        widget = self.widget()
        scale = (widget._px_per_sec if isinstance(widget, TimelineWidget)
                 else PX_PER_SEC)
        x = int(max(0.0, time_sec) * scale)
        margin = min(80, max(20, self.viewport().width() // 5))
        left = bar.value()
        right = left + self.viewport().width()
        if x < left + margin:
            bar.setValue(max(bar.minimum(), x - margin))
        elif x > right - margin:
            bar.setValue(min(bar.maximum(),
                             x - self.viewport().width() + margin))
