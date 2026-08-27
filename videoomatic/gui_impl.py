"""PySide6 GUI implementation (Phase I-1, ADR-0002/0008, FR-E28).

Qt classes live here, imported only when PySide6 is available — `gui.run()`
(import-safe) loads this module lazily, so the package never requires Qt at
import time. Tests import `gui_impl` directly with `QT_QPA_PLATFORM=offscreen`.

Product shell ahead of Phase H: project editing (clips add/reorder/remove,
transition, text overlay, fades) with atomic save/load, and a
**sequence plan** painted from the real `Director.plan()` (+ source beat grid
from `analysis.analyze_audio`) — not sample data. Frame preview and the
render worker arrive in Phase I-2 (they need T033 / `Director.render`).

Review-driven guarantees (PR #16):
- `_build_project` starts from the loaded project and `dataclasses.replace`s
  only the visible fields — images/logo, VO paths, output_dir etc. survive a
  save round-trip untouched.
- Shot duration follows ADR-0007: `min(5.0, media)` — never the whole file.
- Dirty state protects unsaved work (New/Open/close confirm; Save/Discard/
  Cancel).
- Only MVP transitions (`cut`/`crossfade`) are editable; a loaded post-MVP
  kind is preserved and flagged, never offered as working.
- Semantic `Project.validate()` runs before preview/save; errors surface in
  message boxes, never as escaping exceptions.
- The timeline canvas sizes to the plan total inside a horizontal QScrollArea
  — the whole sequence is navigable.
- Source analysis and clip probing run on a background QThread with a persistent
  cache (analysis) and a debounced refresh — the Qt thread never blocks on
  media work.
- Preview transport (T045): Play/Pause/Stop animate the playhead over the real
  plan; frames decode off-thread at most one-in-flight so the queue never backs
  up with stale decodes. Space toggles play (never while typing in a field).
- Continuous preview (T046, ADR-0002): playback frames come from a persistent
  ffmpeg pipe (one launch per source, `preview.PersistentFrameDecoder`) while
  the composition stays in `Director.preview_frame` (FR-E11); scrub/pause/stop
  keep the accurate per-frame path. Preview audio plays the active source's
  original track on the wall-clock playhead via QMediaPlayer (video-only when
  Qt Multimedia is unavailable).
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor, QDesktopServices, QKeySequence, QPainter, QPen, QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog,
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMenuBar, QMessageBox, QProgressBar, QPushButton, QScrollArea,
    QSplitter, QTabWidget, QVBoxLayout, QWidget,
)

from . import __version__
from .analysis import analyze_audio
from .formats import profile_by_name
from .gui_theme import QSS
from .models import (
    BeatInfo, ClipConfig, ImageOverlay, MigrationError, OverlayConfig, Project,
    TransitionConfig, ValidationError, VoiceOverConfig,
)
from .persistence import load_project, save_project
from .renderer import Director
from .trimmer import probe

DEFAULT_PROFILE = "youtube"
PX_PER_SEC = 60.0          # timeline horizontal scale
_RULER_H = 26
_LANE_H = 64

MVP_TRANSITIONS = ("cut", "crossfade", "fade-to-black", "wipe")  # slide P002-deferred
DEFAULT_SHOT_SEC = 5.0    # ADR-0007 default shot duration (never the whole file)
CACHE_DIR = Path.home() / ".video-o-matic" / "analysis-cache"
DEBOUNCE_MS = 350         # form-change → plan refresh debounce
PLAYBACK_TICK_MS = 33     # preview transport playhead cadence (≈30 Hz)
PREVIEW_SCALE = 0.5       # T050: preview decodes/composes at half resolution


def new_project() -> Project:
    return Project(
        name="untitled",
        sources=(),
        transition=TransitionConfig(kind="crossfade", duration_sec=20.0),
        overlays=OverlayConfig(),
        voice_over=VoiceOverConfig(),
    )


def shot_duration(media_duration: float | None) -> float:
    """ADR-0007 (historical): a shot is at most the 5 s default."""
    if media_duration is None or media_duration <= 0:
        return DEFAULT_SHOT_SEC
    return min(DEFAULT_SHOT_SEC, media_duration)


def initial_clip_duration(media_duration: float | None) -> float:
    """Default clip length when adding a video (T051, product change).

    The editor defaults to the FULL source duration — the user asked for the
    whole video, not a 5s sample (ADR-0007's cap is replaced by the per-clip
    duration control). Unprobeable sources keep the 5s default.
    """
    if media_duration is None or media_duration <= 0:
        return DEFAULT_SHOT_SEC
    return float(media_duration)


def effective_fps(project, fallback: int = 30) -> int:
    """T056: the output cadence follows the source fps when consistent.

    A 24fps source rendered into a 30fps container gets a 3:2 pulldown with
    irregular hold times — perceived as micro-freezes. When every source
    shares one frame rate, plan/render/preview use it so each frame is held
    uniformly (absolute smoothness); mixed or unknown sources fall back to the
    profile cadence.
    """
    from .trimmer import probe  # lazy: AGENTS.md import rule

    rates = set()
    for clip in getattr(project, "sources", ()) or ():
        info = probe(clip.source_path)
        if info is not None and info.fps > 0:
            rates.add(round(info.fps))
    if len(rates) == 1:
        return int(rates.pop())
    return int(fallback)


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


class MasterPreview(QWidget):
    """16:9 WYSIWYG master frame preview (T040) + overlay editing (T047/T048).

    Paints the composed frame (from `Director.preview_frame`) scaled to fit,
    then draws GUI-only selection chrome over the overlay rects — the chrome
    never enters `preview_frame()` nor the exported media (ADR-0006 §editor
    chrome). Direct selection, drag-to-move and a bottom-right resize handle
    (aspect kept by the model) write normalized rects back to the editor with
    no modal dialogs. Text (T048) is selected and dragged the same way; its
    box is measured with the same font metrics the render uses (`text_bbox`),
    so the chrome hugs the rendered text exactly.
    """

    overlay_selected = Signal(int)              # index or -1
    overlay_moved = Signal(int, float, float)   # index, nx, ny
    overlay_resized = Signal(int, float)        # index, new normalized width
    text_selected = Signal(bool)                # text box selected?
    text_moved = Signal(float, float)           # nx, ny (anchor position)

    _HANDLE_PX = 10
    _ANCHOR_OX = {"top-left": 0.0, "top-center": 0.5, "top-right": 1.0,
                  "center": 0.5, "bottom-left": 0.0, "bottom-center": 0.5,
                  "bottom-right": 1.0}
    _ANCHOR_OY = {"top-left": 0.0, "top-center": 0.0, "top-right": 0.0,
                  "center": 0.5, "bottom-left": 1.0, "bottom-center": 1.0,
                  "bottom-right": 1.0}

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("previewFrame")
        self.setMinimumHeight(180)
        self.setFocusPolicy(Qt.ClickFocus)
        self.frame = None                  # last composed BGR frame
        self._images: list = []            # mutable copy for chrome/live drag
        self._png_wh: dict = {}            # path → (w, h)
        self._selected = -1
        self._drag = None
        self._placeholder = "master preview — click the timeline to scrub"
        self._text: str | None = None
        self._text_font_size = 48
        self._text_anchor = "center"
        self._text_x = 0.5
        self._text_y = 0.5
        self._text_selected = False

    # ---- public API -------------------------------------------------- #
    def set_placeholder(self, text: str):
        self._placeholder = text
        self.frame = None
        self._images = []
        self._selected = -1
        self._text_selected = False
        self.update()

    def set_frame(self, bgr, images=()):
        self.frame = bgr
        self._images = [replace(o) for o in images]
        self.update()

    def set_selection(self, index: int):
        self._selected = index
        self.update()

    def set_text_placement(self, text: str | None, font_size: int,
                           anchor: str, x: float, y: float):
        """Text placement for chrome/hit-test (T048, same metrics as render)."""
        self._text = text
        self._text_font_size = font_size
        self._text_anchor = anchor
        self._text_x, self._text_y = x, y
        self.update()

    def set_text_selected(self, selected: bool):
        self._text_selected = selected
        self.update()

    # ---- geometry ---------------------------------------------------- #
    def _display_rect(self) -> QRectF:
        """Rect inside the widget where the frame is drawn (aspect kept)."""
        if self.frame is None:
            return QRectF()
        h, w = self.frame.shape[:2]
        scale = min(self.width() / w, self.height() / h)
        dw, dh = w * scale, h * scale
        return QRectF((self.width() - dw) / 2.0, (self.height() - dh) / 2.0,
                      dw, dh)

    def _png_size(self, path: str):
        if path not in self._png_wh:
            try:
                from PIL import Image  # lazy: AGENTS.md import rule
                with Image.open(path) as im:
                    self._png_wh[path] = im.size
            except Exception:
                self._png_wh[path] = (1, 1)
        return self._png_wh[path]

    def _overlay_rect(self, overlay, rect: QRectF) -> QRectF:
        """Pixel rect of `overlay` on the displayed frame (same mapping as
        `overlays._composite_image`, so chrome hugs the rendered overlay)."""
        png_w, png_h = self._png_size(overlay.path)
        pw = overlay.width * rect.width()
        ph = pw * png_h / png_w if png_w else pw
        return QRectF(rect.x() + overlay.x * rect.width(),
                      rect.y() + overlay.y * rect.height(), pw, ph)

    # ---- text chrome (T048) ------------------------------------------- #
    def _text_rect(self, display: QRectF) -> QRectF | None:
        """Display rect of the text box (same metrics as the render)."""
        if not self._text or self.frame is None:
            return None
        from .overlays import text_bbox  # lazy: AGENTS.md import rule

        fh, fw = self.frame.shape[:2]
        if fw <= 0 or fh <= 0:
            return None
        bw, bh = text_bbox(self._text, self._text_font_size)
        sx, sy = display.width() / fw, display.height() / fh
        dw, dh = bw * sx, bh * sy
        ox = self._ANCHOR_OX[self._text_anchor] * dw
        oy = self._ANCHOR_OY[self._text_anchor] * dh
        return QRectF(display.x() + self._text_x * display.width() - ox,
                      display.y() + self._text_y * display.height() - oy,
                      dw, dh)

    # ---- painting ---------------------------------------------------- #
    def paintEvent(self, event):  # noqa: N802 (Qt naming)
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#14171c"))
        if self.frame is None:
            painter.setPen(QColor("#8c909f"))
            painter.drawText(self.rect(), Qt.AlignCenter, self._placeholder)
            return
        import numpy as np
        from PySide6.QtGui import QImage, QPixmap

        h, w = self.frame.shape[:2]
        rgb = np.ascontiguousarray(self.frame[..., ::-1])
        image = QImage(rgb.data, w, h, rgb.strides[0], QImage.Format_RGB888)
        display = self._display_rect()
        painter.drawPixmap(display.toRect(), QPixmap.fromImage(image.copy()))
        # GUI-only selection chrome — never part of preview_frame / exports.
        if 0 <= self._selected < len(self._images):
            rect = self._overlay_rect(self._images[self._selected], display)
            pen = QPen(QColor("#ffd24d"), 1, Qt.DashLine)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(rect)
            painter.setBrush(QColor("#ffd24d"))
            painter.setPen(Qt.NoPen)
            painter.drawRect(QRectF(rect.right() - self._HANDLE_PX,
                                    rect.bottom() - self._HANDLE_PX,
                                    self._HANDLE_PX, self._HANDLE_PX))
        if self._text_selected:
            text_rect = self._text_rect(display)
            if text_rect is not None:
                painter.setPen(QPen(QColor("#4dc9ff"), 1, Qt.DashLine))
                painter.setBrush(Qt.NoBrush)
                painter.drawRect(text_rect)

    # ---- overlay/text interaction (T047/T048) ------------------------- #
    def _hit_test(self, pos: QPointF) -> int:
        display = self._display_rect()
        for index in range(len(self._images) - 1, -1, -1):   # topmost first
            if self._overlay_rect(self._images[index], display) \
                    .adjusted(-2, -2, 2, 2).contains(pos):
                return index
        return -1

    def mousePressEvent(self, event):  # noqa: N802 (Qt naming)
        if self.frame is None:
            return
        display = self._display_rect()
        # The resize handle of the current selection takes priority.
        if 0 <= self._selected < len(self._images):
            sel = self._overlay_rect(self._images[self._selected], display)
            handle = QRectF(sel.right() - self._HANDLE_PX,
                            sel.bottom() - self._HANDLE_PX,
                            self._HANDLE_PX + 4, self._HANDLE_PX + 4)
            if handle.contains(event.position()):
                o = self._images[self._selected]
                self._drag = ("resize", self._selected, event.position().x(),
                              event.position().y(), o.x, o.y, o.width)
                return
        # Images render on top of the text (render_overlay_frame draws text
        # first) → an image under the cursor wins; otherwise the text box.
        index = self._hit_test(event.position())
        if index < 0 and self._text is not None:
            text_rect = self._text_rect(display)
            if text_rect is not None and text_rect.adjusted(-2, -2, 2, 2) \
                    .contains(event.position()):
                self._text_selected = True
                self.text_selected.emit(True)
                self._drag = ("text", 0, event.position().x(),
                              event.position().y(), self._text_x,
                              self._text_y, 0.0)
                self.update()
                return
        self.set_selection(index)
        self.overlay_selected.emit(index)
        if index >= 0:
            o = self._images[index]
            self._drag = ("move", index, event.position().x(),
                          event.position().y(), o.x, o.y, o.width)
        else:
            self._text_selected = False
            self.text_selected.emit(False)
        self.update()

    def mouseMoveEvent(self, event):  # noqa: N802 (Qt naming)
        if self._drag is None:
            return
        mode, index, sx, sy, ox, oy, ow = self._drag
        display = self._display_rect()
        if display.width() <= 0 or display.height() <= 0:
            return
        if mode == "text":
            dx = (event.position().x() - sx) / display.width()
            dy = (event.position().y() - sy) / display.height()
            self._text_x = min(1.0, max(0.0, ox + dx))
            self._text_y = min(1.0, max(0.0, oy + dy))
            self.text_moved.emit(self._text_x, self._text_y)
        elif mode == "move":
            dx = (event.position().x() - sx) / display.width()
            dy = (event.position().y() - sy) / display.height()
            overlay = replace(self._images[index],
                              x=min(1.0, max(0.0, ox + dx)),
                              y=min(1.0, max(0.0, oy + dy)))
            self._images[index] = overlay
            self.overlay_moved.emit(index, overlay.x, overlay.y)
        else:                            # resize: bottom-right handle
            sel = self._overlay_rect(self._images[index], display)
            ratio = (event.position().x() - sx) / sel.width() \
                if sel.width() > 0 else 0.0
            width = min(1.0, max(0.02, ow * (1.0 + ratio)))
            self._images[index] = replace(self._images[index], width=width)
            self.overlay_resized.emit(index, width)
        self.update()

    def mouseReleaseEvent(self, event):  # noqa: N802 (Qt naming)
        self._drag = None


class MediaWorker(QThread):
    """Background media jobs (source analysis + clip probing) — PR #16 review.

    The Qt thread never blocks: the worker owns librosa/ffprobe calls and
    posts results via signals. Analysis uses the persistent atomic cache
    (analysis.analyze_audio(cache_dir=...)), so repeats are cheap.
    """

    analysis_done = Signal(object)   # (generation, beats, bpm, error)
    probe_done = Signal(object)      # (generation, path, media_duration | None)
    frame_done = Signal(object)      # (generation, bgr_frame | None, error)

    def __init__(self):
        super().__init__()
        self._jobs: queue.Queue = queue.Queue()      # analysis/probe
        self._frame_jobs: queue.Queue = queue.Queue()  # frames: priority lane
        self._stop = threading.Event()
        self._preview_decoders = None       # T046: persistent-preview pipes

    def submit_analysis(self, generation: int, path: str):
        self._jobs.put({"kind": "analyze", "generation": generation, "path": path})

    def submit_probe(self, generation: int, path: str):
        self._jobs.put({"kind": "probe", "generation": generation,
                        "path": path})

    def submit_frame(self, generation: int, project_dict: dict,
                     playhead: float, beats: tuple, bpm: float | None,
                     exact: bool = False, ranges: tuple = (),
                     fps: int | None = None):
        # T046: `exact` decodes (scrub/pause/stop) use the accurate per-frame
        # path; playback ticks use the persistent ffmpeg pipe (ADR-0002).
        # P001b: `ranges` keep the preview plan == the selected highlights.
        # T050: frame jobs ride a priority lane so heavy jobs (selection/
        # analysis) never stall playback delivery.
        self._frame_jobs.put({"kind": "frame", "generation": generation,
                              "project_dict": project_dict, "playhead": playhead,
                              "beats": beats, "bpm": bpm, "exact": exact,
                              "ranges": tuple(ranges), "fps": fps})

    def request_shutdown(self):
        self._stop.set()
        self._jobs.put({"kind": "stop"})
        self._frame_jobs.put({"kind": "stop"})

    def shutdown(self):
        """Synchronous teardown for tests; product close is asynchronous."""
        self.request_shutdown()
        self.wait()       # never return while QThread is still alive

    def run(self):
        try:
            while not self._stop.is_set():
                # T050: BLOCK on the frame lane (the hot path during playback)
                # so a frame request is picked up the moment it arrives; the
                # analysis/probe lane is drained only when no frame is queued.
                try:
                    job = self._frame_jobs.get(timeout=0.2)
                except queue.Empty:
                    job = None
                if job is None:
                    try:
                        job = self._jobs.get_nowait()
                    except queue.Empty:
                        continue
                if job["kind"] == "stop":
                    continue
                if job["kind"] == "analyze":
                    generation = job["generation"]
                    try:
                        CACHE_DIR.mkdir(parents=True, exist_ok=True)
                        analysis = analyze_audio(job["path"], cache_dir=CACHE_DIR)
                        if analysis.bpm and len(analysis.beats_sec) >= 2:
                            self.analysis_done.emit(
                                (generation, analysis.beats_sec, analysis.bpm, None))
                        else:
                            self.analysis_done.emit((generation, (), None, None))
                    except Exception as exc:  # worker boundary: always report to Qt
                        self.analysis_done.emit((generation, (), None, str(exc)))
                elif job["kind"] == "probe":
                    try:
                        info = probe(job["path"])
                        media = info.duration_sec if info is not None else None
                        fps = info.fps if info is not None else None
                    except Exception:  # worker boundary: unprobeable → fallback shot
                        media = None
                        fps = None
                    self.probe_done.emit(
                        (job["generation"], job["path"], media, fps))
                elif job["kind"] == "frame":
                    # Master frame preview (T040/T042/T046): the SAME composition
                    # path the render uses — Director.preview_frame (resolve_segment
                    # → decode → composer.compose → overlays, FR-E11). Playback
                    # ticks feed it a persistent decoder (one ffmpeg pipe per
                    # source, ADR-0002); exact decodes (scrub/pause/stop) use the
                    # accurate per-frame extraction.
                    generation = job["generation"]
                    try:
                        from .formats import profile_by_name
                        from .persistence import project_from_dict
                        from .renderer import Director

                        project = project_from_dict(job["project_dict"])
                        profile = profile_by_name(DEFAULT_PROFILE)
                        director = Director(project, profile)
                        beats, bpm = job["beats"], job["bpm"]
                        beat_info = (BeatInfo(bpm=bpm or 0.0, beats_sec=beats,
                                              downbeats_sec=())
                                     if beats else None)
                        plan_fps = int(job.get("fps") or profile.fps)
                        plan = director.plan(beat_info,
                                             ranges=job.get("ranges", ()),
                                             fps=plan_fps)
                        director._cached_plan = plan
                        decoder = None
                        if not job.get("exact"):
                            if self._preview_decoders is None:
                                from .preview import PreviewDecoderCache
                                # T055/T056: normalize to the plan fps so a
                                # 24fps source plays with a uniform cadence.
                                self._preview_decoders = PreviewDecoderCache(
                                    scale=PREVIEW_SCALE, fps=plan_fps)
                            decoder = self._preview_decoders
                        # T050: the preview composes at half resolution (with a
                        # matching font scale) so playback stays fluid; the
                        # render path never passes a preview scale.
                        frame = director.preview_frame(
                            job["playhead"], decoder=decoder,
                            preview_scale=PREVIEW_SCALE)
                        self.frame_done.emit((generation, frame, None))
                    except Exception as exc:  # worker boundary: always report
                        self.frame_done.emit((generation, None, str(exc)))
        finally:
            if self._preview_decoders is not None:
                self._preview_decoders.close()
                self._preview_decoders = None


class SelectionWorker(QThread):
    """P001b/T050: ADR-0004 auto selection on its own thread.

    Runs the audio-scored highlight selection (`sample_clip` visual sampling
    spawns ffmpeg per source; the persistent cache makes repeats cheap). The
    selection NEVER shares the frame-decoding queue, so a heavy first-run
    selection cannot stall preview playback.
    """

    # (generation, ranges, indices, bpm_rows, error), where bpm_rows contains
    # (source_path, bpm|None, confidence) for every clip.
    selection_done = Signal(object)

    def __init__(self):
        super().__init__()
        self._jobs: queue.Queue = queue.Queue()
        self._stop = threading.Event()

    def submit(self, generation: int, project_dict: dict,
               candidate_indices: tuple):
        self._jobs.put((generation, project_dict, tuple(candidate_indices)))

    def request_shutdown(self):
        self._stop.set()
        self._jobs.put(None)

    def shutdown(self):
        """Synchronous teardown for tests; product close is asynchronous."""
        self.request_shutdown()
        self.wait()

    def run(self):
        while not self._stop.is_set():
            try:
                job = self._jobs.get(timeout=0.2)
            except queue.Empty:
                continue
            if job is None:
                break
            generation, project_dict, indices = job
            bpm_rows: tuple = ()
            try:
                from .clip_analysis import (
                    SelectionConfig, sample_clip, select_all_ranges,
                )
                from .persistence import project_from_dict

                project = project_from_dict(project_dict)
                analyses: list = []
                audio_analyses: list = []
                for clip in project.sources:
                    try:
                        analyses.append(sample_clip(
                            clip.source_path, cache_dir=CACHE_DIR))
                    except Exception:
                        # Visual and musical analysis degrade independently:
                        # a missing BPM backend must not discard valid frames.
                        analyses.append(None)
                    try:
                        audio_analyses.append(analyze_audio(
                            clip.source_path, cache_dir=CACHE_DIR))
                    except Exception:
                        audio_analyses.append(None)
                bpm_rows = tuple(
                    (clip.source_path,
                     (float(audio.bpm) if audio is not None and audio.bpm
                      else None),
                     (float(audio.tempo_confidence) if audio is not None
                      else 0.0))
                    for clip, audio in zip(project.sources, audio_analyses)
                )
                if not any(a is not None for a in analyses):
                    raise RuntimeError(
                        "no source could be sampled for selection")
                ranges = select_all_ranges(
                    project, analyses, audio_analyses=audio_analyses,
                    candidate_indices=indices,
                    config=SelectionConfig(audio_weight=0.35))
                self.selection_done.emit(
                    (generation, ranges, indices, bpm_rows, None))
            except Exception as exc:  # worker boundary: always report
                self.selection_done.emit(
                    (generation, (), indices, bpm_rows, str(exc)))


class RenderWorker(QThread):
    """Background N-track render job (T043, ADR-0001/0002).

    Runs `Director.render` off the Qt thread with a bounded job model: one
    job at a time, cancellation via `threading.Event`, progress 0..100 and
    final result/error posted through signals. The UI never blocks.
    """

    progress = Signal(float)             # 0..100
    finished_ok = Signal(object)         # RenderResult (outputs)
    failed = Signal(str)                 # error message
    cancelled = Signal()

    def __init__(self, project: Project, profiles: list | None = None,
                 out_dir: str | None = None, ranges: tuple = ()):
        super().__init__()
        self._project = project
        self._profiles = profiles
        self._out_dir = out_dir
        self._ranges = tuple(ranges)        # P001b: selected highlights
        self._cancel = threading.Event()

    def cancel(self):
        self._cancel.set()

    def run(self):
        from .formats import default_profiles
        from .renderer import Director

        profiles = self._profiles or default_profiles()
        out_dir = self._out_dir or self._project.output_dir or "output"
        director = Director(self._project, profiles[0])
        try:
            # N-track automix plan (ADR-0008): the persisted MixPlan drives
            # both the timeline and the phase-locked audio retiming.
            from .analysis import analyze_sources
            from .mix_planner import plan_mix

            try:
                analyses = analyze_sources(self._project)
            except ValueError:
                # ADR-0008 requires ≥2 musical sources for the tempo grid; a
                # single-source render still works (time-based, no retiming).
                analyses = ()
            # T058: preserve the source cadence. Artificial 60fps optical-flow
            # interpolation was CPU-bound and made 1080p renders impractical.
            render_fps = effective_fps(self._project, profiles[0].fps)
            mix_plan = plan_mix(self._project, analyses,
                                ranges=self._ranges,   # P001b: highlights
                                fps=render_fps)
            result = director.render(
                out_dir, profiles=profiles, mix_plan=mix_plan,
                cancel_event=self._cancel,
                on_progress=lambda ev: self.progress.emit(
                    ev.progress if ev.progress is not None else 0.0))
        except Exception as exc:  # worker boundary: always report to Qt
            self.failed.emit(str(exc))
            return
        if result.status == "cancelled":
            self.cancelled.emit()
        elif result.status == "completed":
            self.finished_ok.emit(result)
        else:
            self.failed.emit(result.error or "render failed")


class MainWindow(QMainWindow):
    def __init__(self, project: Project | None = None):
        super().__init__()
        self.project = project or new_project()
        self._path: str | None = None
        self._dirty = False
        self._beats: tuple[float, ...] = ()
        self._bpm: float | None = None
        self._analysis_generation = 0
        self._analysis_running = False
        self._analysis_running_path: str | None = None
        self._analysis_path: str | None = None
        self._analysis_failed_path: str | None = None
        self._project_generation = 0
        self._closing = False
        self._transition_edited = False
        self._preserved_kind: str | None = None
        self._syncing = False
        self._frame_generation = 0          # master frame preview (T040)
        self._playhead = 0.0
        self._playing = False               # preview transport (T045)
        self._last_tick_mono = 0.0
        self._frame_in_flight = False       # ≤1 frame decode in the worker
        self._frame_in_flight_generation: int | None = None
        self._frame_request_pending = False  # coalesced latest-wins request
        self._frame_pending_exact = False   # T046: pending decode wants accuracy
        self._transport_enabled = False
        self._render_worker: RenderWorker | None = None   # Automix & Render
        self._last_output_dir = None
        # T046: preview audio plays the active source's original track on the
        # wall-clock playhead (QMediaPlayer); degrades cleanly when Qt
        # Multimedia is unavailable.
        self._audio_player = None
        self._audio_ok = False
        self._audio_path: str | None = None
        self._preview_images: tuple = ()    # T047: overlays for preview chrome
        self._source_fps: dict = {}         # path -> fps (T056)
        self._plan_fps = 30                 # output cadence (source fps)
        self._selected_ranges: tuple = ()   # P001b: ADR-0004 highlights
        # source path -> (BPM or None, confidence); confidence < 0 means that
        # background analysis is still pending.
        self._source_bpm: dict[str, tuple[float | None, float]] = {}
        self._candidate_indices: list[int] = []
        self._selection_generation = 0
        self._selection_dirty = False
        self.setWindowTitle(f"video-o-matic {__version__} — project editor")
        self.resize(1280, 800)
        self._build_ui()
        self._init_preview_audio()
        self._worker = MediaWorker()
        self._worker.analysis_done.connect(self._on_analysis_result)
        self._worker.probe_done.connect(self._on_probe_result)
        self._worker.frame_done.connect(self._on_frame_result)
        self._worker.finished.connect(self._finish_close)
        self._worker.start()
        # T050: the selection runs on its own thread so a heavy first-run
        # selection never stalls frame delivery.
        self._selection_worker = SelectionWorker()
        self._selection_worker.selection_done.connect(self._on_selection_result)
        self._selection_worker.finished.connect(self._finish_close)
        self._selection_worker.start()
        # T047/T048: overlay/text editing on the preview writes normalized
        # rects back to the editor.
        self._preview.overlay_selected.connect(self._on_overlay_selected)
        self._preview.overlay_moved.connect(self._on_overlay_moved)
        self._preview.overlay_resized.connect(self._on_overlay_resized)
        self._preview.text_moved.connect(self._on_text_moved)
        # T048: free text placement (ADR-0006 §3); synced from the project.
        self._text_anchor = "center"
        self._text_x = 0.5
        self._text_y = 0.5
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(DEBOUNCE_MS)
        self._debounce.timeout.connect(self._refresh_plan)
        self._frame_debounce = QTimer(self)
        self._frame_debounce.setSingleShot(True)
        self._frame_debounce.setInterval(120)
        self._frame_debounce.timeout.connect(self._on_frame_debounce)
        self.timeline.playhead_changed.connect(self._on_playhead)
        # Preview transport (T045): the playhead animates on a wall-clock
        # timer; frames are requested at most one-in-flight so the worker
        # queue never backs up with stale decodes.
        self._playback_timer = QTimer(self)
        self._playback_timer.setInterval(PLAYBACK_TICK_MS)
        self._playback_timer.timeout.connect(self._on_playback_tick)
        shortcut = QShortcut(QKeySequence(Qt.Key_Space), self.centralWidget())
        shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        shortcut.activated.connect(self._toggle_play)
        self._sync_ui_from_project()
        self._refresh_plan()

    # ------------------------------------------------------------------ #
    # Change tracking: dirty + debounced refresh (PR #16 review)
    # ------------------------------------------------------------------ #
    def _on_change(self, *_):
        if self._syncing:
            return                     # programmatic sync, not user edits
        self._mark_dirty()
        self._frame_generation += 1    # pending frame results are now stale
        self._selection_dirty = True   # P001b: re-select highlights on change
        self._debounce.start()

    def _mark_dirty(self):
        self._dirty = True
        self.setWindowTitle(f"video-o-matic {__version__} — project editor *")

    def _clear_dirty(self):
        self._dirty = False
        self.setWindowTitle(f"video-o-matic {__version__} — project editor")

    # ------------------------------------------------------------------ #
    # Project helpers — preserves unedited fields via dataclasses.replace
    # ------------------------------------------------------------------ #
    def _build_project(self) -> Project:
        clip_configs = [self._clips.item(i).data(Qt.UserRole)
                        for i in range(self._clips.count())]
        base = self.project
        kind = (self._transition_kind.currentText() if self._transition_edited
                else self._preserved_kind or base.transition.kind)
        images = tuple(self._images_list.item(i).data(Qt.UserRole)
                       for i in range(self._images_list.count()))
        return replace(
            base,
            name=self._name_edit.text().strip() or "untitled",
            sources=tuple(clip_configs),
            transition=replace(base.transition, kind=kind,
                               duration_sec=self._transition_dur.value()),
            overlays=replace(base.overlays,
                             text=self._text_edit.text() or None,
                             text_position=None,
                             text_anchor=self._text_anchor,
                             text_x=self._text_x,
                             text_y=self._text_y,
                             images=images),
            sync_to_bpm=self._sync_check.isChecked(),
            fade_in_sec=self._fade_in.value(),
            fade_out_sec=self._fade_out.value(),
        )

    def _validate_or_warn(self, project: Project, *, modal: bool = False) -> bool:
        try:
            project.validate()
            return True
        except ValidationError as exc:
            message = f"invalid project: {exc}"
            if modal:
                QMessageBox.warning(self, "Invalid project", str(exc))
            self.statusBar().showMessage(message, 8000)
            return False

    def _refresh_plan(self):
        project = self._build_project()
        # Limit the transition duration control to what the project allows
        # (PR #16 review): never longer than the shortest clip.
        if project.sources:
            shortest = min(c.duration_sec for c in project.sources)
            self._transition_dur.setMaximum(
                max(0.0, min(30.0, shortest - 0.001)))
            # setMaximum may clamp the value and therefore change the project.
            project = self._build_project()
            if not self._validate_or_warn(project):
                self.timeline.set_error(self.statusBar().currentMessage())
                self._set_transport_enabled(False)
                return
        # The empty editor has a useful zero-length plan. Once it contains
        # media, never paint a stale or semantically invalid plan.
        self._maybe_run_analysis(project)
        # P001b: refresh the auto selection when clips/selection changed. T050:
        # never start a heavy selection mid-playback — the frame queue must
        # stay fluid; the selection runs again on pause/stop if still dirty.
        if self._selection_dirty and project.sources and not self._playing:
            self._submit_selection()
        wanted = (project.sources[0].source_path
                  if project.sync_to_bpm and project.sources else None)
        analysis_current = self._analysis_path == wanted
        beats = self._beats if analysis_current else ()
        bpm = self._bpm if analysis_current else None
        profile = profile_by_name(DEFAULT_PROFILE)
        # T056: output cadence follows the source fps when consistent (24fps
        # source → uniform 24fps timeline, no 3:2 pulldown judder).
        rates = {round(f) for f in self._source_fps.values() if f and f > 0}
        self._plan_fps = int(rates.pop()) if len(rates) == 1 else profile.fps
        try:
            plan = Director(project, profile).plan(
                BeatInfo(bpm=bpm or 0.0, beats_sec=beats,
                         downbeats_sec=())
                if (project.sync_to_bpm and beats) else None,
                ranges=self._selected_ranges, fps=self._plan_fps)
        except (ValidationError, ValueError) as exc:
            message = f"cannot build sequence plan: {exc}"
            self.statusBar().showMessage(message, 8000)
            self.timeline.set_error(message)
            self._set_transport_enabled(False)
            return
        self.timeline.project = project
        self.timeline.set_plan(plan, beats=beats, bpm=bpm)
        self._moment_btn.setEnabled(bool(project.sources))
        self._preview_images = project.overlays.images   # T047: chrome overlays
        # T048/T050: text chrome follows the editor's free placement, measured
        # at the scaled preview font (the render scales by PREVIEW_SCALE too).
        self._preview.set_text_placement(
            project.overlays.text,
            int(project.overlays.text_font_size * PREVIEW_SCALE),
            project.overlays.text_anchor,
            project.overlays.text_x, project.overlays.text_y)
        # A shorter/rebuilt plan must never leave the transport outside its
        # timeline.  If playback lands at the new end, pause there.
        if self._playhead > plan.total_duration_sec:
            self._playhead = plan.total_duration_sec
            self.timeline.set_playhead(self._playhead)
            if self._playing:
                self._playing = False
                self._playback_timer.stop()
        # The plan changed → the master frame preview at the playhead is stale.
        self._frame_debounce.start()
        self._set_transport_enabled(bool(project.sources))
        self._update_transport_time()
        # Automix & Render is available once the project has clips (T042).
        self._render_btn.setEnabled(
            bool(project.sources)
            and not (self._render_worker and self._render_worker.isRunning()))
        sync = ("source beats" if plan.bpm else
                ("analyzing source…" if (project.sync_to_bpm
                                         and self._analysis_running_path
                                         == wanted) else
                 ("sync requested (no beats)" if project.sync_to_bpm
                  else "time-based")))
        self.statusBar().showMessage(
            f"plan '{project.name}': {plan.total_duration_sec:.1f}s · "
            f"{len(project.sources)} clip(s) · {plan.transition_kind} · "
            f"cuts sync: {sync}"
            + (f" · saved {self._path}" if self._path else ""))

    # ------------------------------------------------------------------ #
    # Musical source analysis off the Qt thread (PR #16 review)
    # ------------------------------------------------------------------ #
    def _invalidate_analysis(self):
        """Invalidate beat data and make every in-flight result stale."""
        self._analysis_generation += 1
        self._analysis_running = False
        self._analysis_running_path = None
        self._analysis_path = None
        self._analysis_failed_path = None
        self._beats, self._bpm = (), None

    def _maybe_run_analysis(self, project: Project):
        wanted = (project.sources[0].source_path
                  if project.sync_to_bpm and project.sources else None)
        if wanted is None:
            if (self._analysis_path is not None
                    or self._analysis_running_path is not None
                    or self._analysis_failed_path is not None):
                self._invalidate_analysis()
            return
        if wanted in (self._analysis_path, self._analysis_running_path,
                      self._analysis_failed_path):
            return  # cached, already queued, or failed until the input changes
        self._analysis_generation += 1
        self._analysis_running = True
        self._analysis_running_path = wanted
        self._analysis_failed_path = None
        self._worker.submit_analysis(self._analysis_generation, wanted)

    def _on_analysis_result(self, payload):
        generation, beats, bpm, error = payload
        if generation != self._analysis_generation:
            return                       # stale result — a newer request wins
        analyzed_path = self._analysis_running_path
        self._analysis_running = False
        self._analysis_running_path = None
        self._beats, self._bpm = tuple(beats), bpm
        if error:
            self._analysis_path = None
            self._analysis_failed_path = analyzed_path
        else:
            # Cache even a legitimate no-beats result; refreshing the form must
            # not enqueue the same expensive analysis forever.
            self._analysis_path = analyzed_path
            self._analysis_failed_path = None
        self._refresh_plan()
        if error:
            self.statusBar().showMessage(f"source analysis failed: {error}", 8000)

    # ------------------------------------------------------------------ #
    # Clip list — probing off the Qt thread (PR #16 review)
    # ------------------------------------------------------------------ #
    def _add_clip_path(self, path: str):
        # T051: default clip length is the FULL source duration (the media
        # length comes from the worker so the UI never blocks on ffprobe).
        self._worker.submit_probe(self._project_generation, path)
        self._mark_dirty()

    def _on_probe_result(self, payload):
        generation, path, media, *extra = payload   # T056: extra[0] = fps
        if generation != self._project_generation or self._closing:
            return
        fps = extra[0] if extra else None
        if fps and fps > 0:
            self._source_fps[path] = float(fps)
        else:
            self._source_fps.pop(path, None)
        clip = ClipConfig(source_path=path,
                          duration_sec=initial_clip_duration(media))
        self._source_bpm[path] = (None, -1.0)
        self._clips.addItem(self._clips_model_item(clip))
        self._selected_ranges = ()           # P001b: clips changed → reselect
        if media is None:
            self.statusBar().showMessage(
                f"could not probe {Path(path).name}; shot set to "
                f"{shot_duration(None):.1f}s", 5000)
        self._refresh_plan()

    # ------------------------------------------------------------------ #
    # Auto selection (P001b, ADR-0004) — audio-scored highlights off-thread
    # ------------------------------------------------------------------ #
    def _submit_selection(self):
        """Re-select the highlights for the current clips (visual + audio)."""
        project = self._build_project()
        if not project.sources:
            return
        self._selection_generation += 1
        self._selection_dirty = False
        indices = list(self._candidate_indices)
        while len(indices) < len(project.sources):
            indices.append(0)
        self._candidate_indices = indices[:len(project.sources)]
        from .persistence import project_to_dict

        self._selection_worker.submit(
            self._selection_generation, project_to_dict(project),
            tuple(self._candidate_indices))

    def _on_selection_result(self, payload):
        generation, ranges, indices, bpm_rows, error = payload
        if generation != self._selection_generation or self._closing:
            return                       # stale result — a newer request wins
        for path, bpm, confidence in bpm_rows:
            self._source_bpm[path] = (bpm, confidence)
        self._refresh_clip_labels()
        if error:
            self._selected_ranges = ()
            self.statusBar().showMessage(
                f"auto selection unavailable: {error}", 5000)
            return
        self._selected_ranges = tuple(ranges)
        self._candidate_indices = list(indices)
        self.statusBar().showMessage(
            f"auto selection: {len(ranges)} highlight(s) · "
            f"{' · '.join(f'#{i}' for i in self._candidate_indices)}", 5000)
        self._refresh_plan()             # re-plan with the new ranges

    def _another_moment(self):
        """UX 'otro momento' (P001): advance each clip to its next highlight."""
        if not self._clips.count():
            self.statusBar().showMessage("add videos first", 5000)
            return
        indices = list(self._candidate_indices)
        while len(indices) < self._clips.count():
            indices.append(0)
        self._candidate_indices = [i + 1 for i in indices]
        self._selection_dirty = True
        self._submit_selection()
        n = max(self._candidate_indices) if self._candidate_indices else 0
        self.statusBar().showMessage(
            f"otro momento… highlight #{n + 1}", 0)

    # ------------------------------------------------------------------ #
    # Master frame preview (T040) — decode off the Qt thread
    # ------------------------------------------------------------------ #
    def _on_playhead(self, sec: float):
        self._playhead = sec
        self._update_transport_time()
        self._frame_debounce.start()

    def _on_frame_debounce(self):
        # While playing, transport ticks already advance the preview through
        # the persistent pipe; the debounce only needs the accurate per-frame
        # path when the transport is idle (scrub/edit refresh).
        self._refresh_frame(exact=not self._playing)

    def _refresh_frame(self, *, exact: bool = False):
        project = self._build_project()
        if not project.sources:
            self._frame_request_pending = False
            self._preview.set_placeholder("no clips — add videos to preview")
            return
        if self._frame_in_flight:
            # Scrubs, edits and transport ticks collapse into one request for
            # the newest playhead/project state.  Never grow the worker queue.
            self._frame_request_pending = True
            self._frame_pending_exact = exact
            return
        self._frame_generation += 1
        self._frame_in_flight = True      # T045: one decode in flight at most
        self._frame_in_flight_generation = self._frame_generation
        from .persistence import project_to_dict

        self._worker.submit_frame(
            self._frame_generation, project_to_dict(project),
            self._playhead, self._beats, self._bpm, exact=exact,
            ranges=self._selected_ranges, fps=self._plan_fps)

    def _on_frame_result(self, payload):
        generation, frame, error = payload
        completed_active = generation == self._frame_in_flight_generation
        if completed_active:
            self._frame_in_flight = False
            self._frame_in_flight_generation = None
        if generation != self._frame_generation or self._closing:
            pass                         # stale result — a newer request wins
        elif error:
            self._preview.set_placeholder(f"preview unavailable: {error}")
        else:
            self._preview.set_frame(frame, images=self._preview_images)
        if (completed_active and self._frame_request_pending
                and not self._closing):
            # Pause/Stop/end and all intervening ticks resolve to the exact
            # latest state immediately after the active decode completes.
            # T046: the re-request keeps the mode of the latest request —
            # pause/stop demand accuracy (per-frame path), ticks want the
            # persistent pipe.
            self._frame_request_pending = False
            exact, self._frame_pending_exact = self._frame_pending_exact, False
            self._refresh_frame(exact=exact)

    # ------------------------------------------------------------------ #
    # Preview transport (T045) — play/pause/stop over the real plan
    # ------------------------------------------------------------------ #
    def _transport_total(self) -> float:
        plan = self.timeline.plan
        return plan.total_duration_sec if plan is not None else 0.0

    def _set_transport_enabled(self, enabled: bool):
        self._transport_enabled = enabled
        if not enabled and self._playing:
            self._playing = False
            self._playback_timer.stop()
        if not enabled:
            self._frame_request_pending = False
            self._stop_preview_audio()
        self._update_transport_buttons()

    def _update_transport_buttons(self):
        enabled = self._transport_enabled
        self._play_btn.setEnabled(enabled and not self._playing)
        self._pause_btn.setEnabled(enabled and self._playing)
        self._stop_btn.setEnabled(enabled)

    def _update_transport_time(self):
        self._transport_time.setText(
            f"{self._playhead:.1f} / {self._transport_total():.1f} s")

    # ------------------------------------------------------------------ #
    # T046: preview audio — the active source's original track follows the
    # wall-clock playhead (the retimed N-track mix stays render-only, ADR-0008)
    # ------------------------------------------------------------------ #
    def _init_preview_audio(self):
        """QMediaPlayer on the active source; degraded to video-only when Qt
        Multimedia is unavailable."""
        try:
            from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
            self._audio_player = QMediaPlayer(self)
            self._audio_output = QAudioOutput(self)
            self._audio_output.setVolume(0.5)
            self._audio_player.setAudioOutput(self._audio_output)
            self._audio_ok = True
        except Exception:
            self._audio_player = None     # degraded: video-only preview

    def _active_source_at(self, sec: float):
        """(source_path, media_sec) of the clip under plan time `sec`."""
        plan = self.timeline.plan
        if plan is None:
            return None, 0.0
        for cut in plan.cuts:
            if cut.start_sec <= sec < cut.start_sec + cut.duration_sec:
                if 0 <= cut.index < self._clips.count():
                    clip = self._clips.item(cut.index).data(Qt.UserRole)
                    local = sec - cut.start_sec
                    offset = getattr(cut, "media_start_sec", 0.0) or 0.0
                    return clip.source_path, offset + local
        return None, 0.0

    def _sync_audio_playback(self):
        """Drive QMediaPlayer from the playhead on the same wall clock."""
        if not (self._audio_ok and self._audio_player is not None
                and self._playing):
            return
        try:
            from PySide6.QtMultimedia import QMediaPlayer
            path, pos_sec = self._active_source_at(self._playhead)
            if path is None:
                return
            if path != self._audio_path:
                self._audio_path = path
                self._audio_player.setSource(QUrl.fromLocalFile(path))
            if (self._audio_player.playbackState()
                    != QMediaPlayer.PlaybackState.PlayingState):
                self._audio_player.play()
            target_ms = int(pos_sec * 1000)
            if abs(self._audio_player.position() - target_ms) > 250:
                self._audio_player.setPosition(target_ms)
        except Exception:
            pass                           # audio is best-effort in preview

    def _stop_preview_audio(self):
        if self._audio_player is not None:
            try:
                self._audio_player.stop()
            except Exception:
                pass
        self._audio_path = None

    def _play(self):
        plan = self.timeline.plan
        if plan is None or not self._clips.count():
            self.statusBar().showMessage("add videos to preview", 5000)
            return
        total = self._transport_total()
        if total <= 0.0:
            return
        if self._playhead >= total - 1e-3:
            # Pressing play at the end restarts from the top.
            self._playhead = 0.0
            self.timeline.set_playhead(0.0)
            self._update_transport_time()
        if self._playing:
            return
        self._playing = True
        self._last_tick_mono = time.monotonic()
        # T056: the tick cadence follows the plan fps (24fps plan → 42ms),
        # so requests and pipe frames stay 1:1 with a uniform hold time.
        self._playback_timer.setInterval(
            max(10, int(round(1000.0 / max(1, self._plan_fps)))))
        self._playback_timer.start()
        self._update_transport_buttons()
        self._refresh_frame()
        self._sync_audio_playback()

    def _pause(self):
        if not self._playing:
            return
        self._playing = False
        self._playback_timer.stop()
        self._update_transport_buttons()
        if self._audio_player is not None:
            try:
                self._audio_player.pause()
            except Exception:
                pass
        self._maybe_run_selection()          # T050: deferred during playback
        self._refresh_frame(exact=True)  # catch up to the exact paused playhead

    def _stop(self):
        self._playing = False
        self._playback_timer.stop()
        self._playhead = 0.0
        self.timeline.set_playhead(0.0)
        self._update_transport_time()
        self._update_transport_buttons()
        self._stop_preview_audio()
        self._maybe_run_selection()          # T050: deferred during playback
        self._refresh_frame(exact=True)

    def _maybe_run_selection(self):
        """Run a selection deferred while the transport was playing (T050)."""
        if self._selection_dirty and self._clips.count():
            self._submit_selection()

    def _toggle_play(self):
        """Space-key handler — never steals typing from text inputs."""
        if not self._transport_enabled:
            return
        focus = self.focusWidget()
        if isinstance(focus, (QLineEdit, QAbstractSpinBox, QComboBox)):
            return
        self._pause() if self._playing else self._play()

    def _on_playback_tick(self):
        plan = self.timeline.plan
        if plan is None or not self._clips.count():
            self._pause()           # the project changed under playback
            return
        now = time.monotonic()
        # Wall-clock advance, clamped so a stalled UI never jumps the playhead.
        dt = min(max(now - self._last_tick_mono, 0.0), 0.5)
        self._last_tick_mono = now
        total = self._transport_total()
        nxt = self._playhead + dt
        if nxt >= total:
            self._playhead = total
            self.timeline.set_playhead(total)
            self._update_transport_time()
            self._playing = False   # pause at the end, keep the final frame
            self._playback_timer.stop()
            self._update_transport_buttons()
            self._stop_preview_audio()
            self._maybe_run_selection()     # T050: deferred during playback
        else:
            self._playhead = nxt
            self.timeline.set_playhead(nxt)
            self._update_transport_time()
            self._sync_audio_playback()
        self._refresh_frame(exact=(not self._playing))

    def _pick_clips(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Add videos", "", "Video files (*.mp4 *.mov *.mkv *.avi)")
        for path in paths:
            self._add_clip_path(path)

    def _remove_selected(self):
        for item in self._clips.selectedItems():
            self._clips.takeItem(self._clips.row(item))
        self._selected_ranges = ()           # P001b: clips changed → reselect
        self._on_change()

    # T051: per-clip duration — the selected clip's length in the automix.
    def _on_clip_row_changed(self, row: int):
        if self._syncing:
            return
        if 0 <= row < self._clips.count():
            clip = self._clips.item(row).data(Qt.UserRole)
            self._clip_dur.blockSignals(True)
            self._clip_dur.setValue(clip.duration_sec)
            self._clip_dur.blockSignals(False)
            self._clip_dur.setEnabled(True)
        else:
            self._clip_dur.setEnabled(False)

    def _on_clip_duration_changed(self, value: float):
        if self._syncing:
            return
        row = self._clips.currentRow()
        if row < 0:
            return
        item = self._clips.item(row)
        clip = replace(item.data(Qt.UserRole), duration_sec=value)
        item.setData(Qt.UserRole, clip)
        item.setText(self._clip_text(clip))
        self._selected_ranges = ()           # durations changed → reselect
        self._on_change()

    def _move_selected(self, delta: int):
        row = self._clips.currentRow()
        target = row + delta
        if row < 0 or not (0 <= target < self._clips.count()):
            return
        item = self._clips.takeItem(row)
        self._clips.insertItem(target, item)
        self._clips.setCurrentRow(target)
        self._selected_ranges = ()           # P001b: order changed → reselect
        self._on_change()

    # ------------------------------------------------------------------ #
    # Image overlays (T047, ADR-0006) — list + direct preview editing
    # ------------------------------------------------------------------ #
    def _image_item_text(self, overlay) -> str:
        return (f"{Path(overlay.path).name} — x {overlay.x:.2f} "
                f"y {overlay.y:.2f} w {overlay.width:.2f}")

    def _images_model_item(self, overlay) -> QListWidgetItem:
        item = QListWidgetItem(self._image_item_text(overlay))
        item.setData(Qt.UserRole, overlay)
        return item

    def _pick_image(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Add PNG overlay", "", "PNG images (*.png)")
        for path in paths:
            self._add_image_path(path)

    def _add_image_path(self, path: str):
        # Default: centered, 25% of the frame width, aspect kept by the model.
        width = 0.25
        png_w, png_h = self._preview._png_size(path)
        height = width * (png_h / png_w) if png_w else width
        overlay = ImageOverlay(
            path=path,
            x=min(1.0, max(0.0, 0.5 - width / 2.0)),
            y=min(1.0, max(0.0, 0.5 - height / 2.0)),
            width=width,
            opacity=1.0,
            z_order=self._images_list.count(),
        )
        self._images_list.addItem(self._images_model_item(overlay))
        self._images_list.setCurrentRow(self._images_list.count() - 1)
        self._on_change()

    def _remove_selected_image(self):
        row = self._images_list.currentRow()
        if row < 0:
            return
        self._images_list.takeItem(row)
        self._preview.set_selection(-1)
        self._on_change()

    def _on_image_row_selected(self, row: int):
        if not self._syncing:
            self._preview.set_selection(row)

    def _on_overlay_selected(self, index: int):
        if self._syncing:
            return
        self._images_list.blockSignals(True)
        self._images_list.setCurrentRow(index)
        self._images_list.blockSignals(False)

    def _on_overlay_moved(self, index: int, nx: float, ny: float):
        self._update_image_overlay(index, x=nx, y=ny)

    def _on_overlay_resized(self, index: int, width: float):
        self._update_image_overlay(index, width=width)

    def _on_text_moved(self, nx: float, ny: float):
        self._text_x, self._text_y = nx, ny
        self._on_change()

    def _update_image_overlay(self, index: int, **fields):
        item = self._images_list.item(index)
        if item is None:
            return
        overlay = replace(item.data(Qt.UserRole), **fields)
        item.setData(Qt.UserRole, overlay)
        item.setText(self._image_item_text(overlay))
        self._on_change()

    # ------------------------------------------------------------------ #
    # File ops — dirty confirmation + validation + surfaced errors
    # ------------------------------------------------------------------ #
    def _save_to(self, path: str) -> bool:
        project = self._build_project()
        if not self._validate_or_warn(project, modal=True):
            return False
        try:
            save_project(project, path)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Save failed", str(exc))
            return False
        self.project = project
        self._path = path
        self._clear_dirty()
        self.statusBar().showMessage(f"saved {path}")
        return True

    def _load_from(self, path: str) -> bool:
        try:
            project = load_project(path)
        except (OSError, ValueError, KeyError) as exc:
            QMessageBox.warning(self, "Open failed", str(exc))
            return False
        except MigrationError as exc:
            # T038a (ADR-0008): legacy `background_music` projects are
            # rejected with an explicit message — never silently re-used.
            QMessageBox.warning(self, "Legacy project", str(exc))
            return False
        self.project = project
        self._path = path
        self._project_generation += 1
        self._frame_generation += 1          # pending previews are stale
        self._invalidate_analysis()
        self._sync_ui_from_project()
        self._clear_dirty()
        self._refresh_plan()
        return True

    def _confirm_discard(self) -> bool:
        """Save/Discard/Cancel before an operation that would lose changes."""
        if not self._dirty:
            return True
        answer = QMessageBox.question(
            self, "Unsaved changes",
            "The project has unsaved changes. Save them?",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Save)
        if answer == QMessageBox.Cancel:
            return False
        if answer == QMessageBox.Save:
            return self._save_project()
        return True                              # Discard

    def closeEvent(self, event):  # noqa: N802 (Qt naming)
        if not self._closing:
            if not self._confirm_discard():
                event.ignore()
                return
            self._closing = True
            self._project_generation += 1
            self._invalidate_analysis()
            self._debounce.stop()
            self._playback_timer.stop()
            self._frame_request_pending = False
            self._stop_preview_audio()
            self.setEnabled(False)
            self.statusBar().showMessage("closing after media workers finish…")
            if self._render_worker is not None:
                self._render_worker.cancel()     # best-effort; QThread reaped on exit
            self._worker.request_shutdown()
            self._selection_worker.request_shutdown()
        if (self._worker.isRunning()
                or self._selection_worker.isRunning()):
            event.ignore()
        else:
            event.accept()

    def _finish_close(self):
        """Finish an asynchronously deferred close once QThread has exited."""
        if self._closing:
            self.close()

    # ------------------------------------------------------------------ #
    # UI sync from the loaded project
    # ------------------------------------------------------------------ #
    def _sync_ui_from_project(self):
        # Programmatic setText must not mark the project dirty (PR #16 review:
        # a fresh window used to be dirty on startup, blocking close).
        self._syncing = True
        try:
            self._sync_ui_from_project_impl()
        finally:
            self._syncing = False

    def _sync_ui_from_project_impl(self):
        self._name_edit.setText(self.project.name)
        self._source_bpm = {
            clip.source_path: (None, -1.0) for clip in self.project.sources
        }
        self._clips.clear()
        for clip in self.project.sources:
            self._clips.addItem(self._clips_model_item(clip))
        if self._clips.count():
            self._clips.setCurrentRow(0)
            self._clip_dur.setEnabled(True)
        else:
            self._clip_dur.setEnabled(False)
        self._sync_check.setChecked(self.project.sync_to_bpm)
        kind = self.project.transition.kind
        self._transition_edited = False
        if kind in MVP_TRANSITIONS:
            self._transition_kind.setCurrentIndex(list(MVP_TRANSITIONS).index(kind))
            self._preserved_kind = None
            self._post_mvp_note.setText("")
        else:
            # Post-MVP kind (ADR-0007): preserved, not offered as working.
            self._transition_kind.setCurrentIndex(0)
            self._preserved_kind = kind
            self._post_mvp_note.setText(
                f"⚠ transition '{kind}' is post-MVP — preserved, not editable "
                f"here (only {', '.join(MVP_TRANSITIONS)} available)")
        self._transition_dur.setValue(self.project.transition.duration_sec)
        self._text_edit.setText(self.project.overlays.text or "")
        # T048: free text placement (ADR-0006 §3). A legacy preset is
        # converted to the equivalent normalized placement on sync.
        from .models import preset_text_placement

        if self.project.overlays.text_position is not None:
            anchor, tx, ty = preset_text_placement(
                self.project.overlays.text_position)
        else:
            anchor = self.project.overlays.text_anchor
            tx = self.project.overlays.text_x
            ty = self.project.overlays.text_y
        self._text_anchor, self._text_x, self._text_y = anchor, tx, ty
        self._images_list.clear()
        for overlay in self.project.overlays.images:
            self._images_list.addItem(self._images_model_item(overlay))
        self._fade_in.setValue(self.project.fade_in_sec)
        self._fade_out.setValue(self.project.fade_out_sec)
        # P001b: fresh selection state for the loaded project.
        self._selected_ranges = ()
        self._candidate_indices = []
        self._selection_generation += 1
        self._source_fps = {}            # T056: re-probed for the new project
        self._plan_fps = 30
        self._selection_dirty = True
        self._moment_btn.setEnabled(bool(self._clips.count()))
        # Automix & Render needs at least one clip (T042).
        self._render_btn.setEnabled(bool(self._clips.count())
                                    and not (self._render_worker
                                             and self._render_worker.isRunning()))

    # ------------------------------------------------------------------ #
    # UI construction
    # ------------------------------------------------------------------ #
    def _clip_text(self, clip: ClipConfig) -> str:
        text = f"{Path(clip.source_path).name} — {clip.duration_sec:.1f}s"
        bpm_state = self._source_bpm.get(clip.source_path)
        if bpm_state is None:
            return text
        bpm, confidence = bpm_state
        if bpm is not None:
            return f"{text} — {bpm:.1f} BPM ({confidence * 100:.0f}%)"
        if confidence < 0:
            return f"{text} — BPM analizando…"
        return f"{text} — BPM no detectado"

    def _refresh_clip_labels(self):
        for row in range(self._clips.count()):
            item = self._clips.item(row)
            item.setText(self._clip_text(item.data(Qt.UserRole)))

    def _clips_model_item(self, clip: ClipConfig) -> QListWidgetItem:
        item = QListWidgetItem(self._clip_text(clip))
        item.setData(Qt.UserRole, clip)
        return item

    def _field_row(self, label: str, widget) -> QHBoxLayout:
        from PySide6.QtWidgets import QLayout

        row = QHBoxLayout()
        row.addWidget(self._label(label))
        if isinstance(widget, QLayout):
            row.addLayout(widget)
        else:
            row.addWidget(widget, 1)
        return row

    def _label(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("trackHeader")
        return label

    def _build_ui(self):
        bar = QMenuBar(self)
        file_menu = bar.addMenu("File")
        file_menu.addAction("New", self._new_project)
        file_menu.addAction("Open…", self._open_project)
        file_menu.addSeparator()
        file_menu.addAction("Save", self._save_project)
        file_menu.addAction("Save As…", self._save_project_as)
        self.setMenuBar(bar)

        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(2, 2, 2, 2)
        root.setSpacing(2)
        # ADR-0002 (amendment, 2026-08-25): stable two-column workspace — left
        # editor tabs (Controls/Videos), right persistent preview with
        # transport + timeline. The preview must stay visible while either tab
        # is used and switching tabs never resizes/recreates it.
        self._main_split = QSplitter(Qt.Horizontal)
        self._main_split.addWidget(self._build_left_tabs())
        self._main_split.addWidget(self._build_preview_workspace())
        self._main_split.setSizes([360, 900])
        self._main_split.setStretchFactor(0, 0)
        self._main_split.setStretchFactor(1, 1)
        root.addWidget(self._main_split)
        self.setCentralWidget(central)

    def _build_left_tabs(self) -> QWidget:
        """ADR-0002 left column: Controls / Videos tabs."""
        tabs = QTabWidget()
        tabs.setObjectName("panel")
        self._tabs = tabs

        # ---- Videos tab ------------------------------------------------ #
        videos = QWidget()
        videos_layout = QVBoxLayout(videos)
        videos_layout.setContentsMargins(8, 8, 8, 8)
        self._clips = QListWidget()
        self._clips.setSelectionMode(QListWidget.SingleSelection)
        self._clips.currentRowChanged.connect(self._on_clip_row_changed)
        videos_layout.addWidget(self._clips, 1)
        row = QHBoxLayout()
        add_btn = QPushButton("+ Add videos…")
        add_btn.clicked.connect(self._pick_clips)
        row.addWidget(add_btn)
        remove_btn = QPushButton("−")
        remove_btn.clicked.connect(self._remove_selected)
        row.addWidget(remove_btn)
        up_btn = QPushButton("↑")
        up_btn.clicked.connect(lambda: self._move_selected(-1))
        row.addWidget(up_btn)
        down_btn = QPushButton("↓")
        down_btn.clicked.connect(lambda: self._move_selected(1))
        row.addWidget(down_btn)
        videos_layout.addLayout(row)
        # T051: per-clip duration — defaults to the full source video.
        dur_row = QHBoxLayout()
        dur_row.addWidget(self._label("Clip duration (s)"))
        self._clip_dur = QDoubleSpinBox()
        self._clip_dur.setRange(0.1, 3600.0)
        self._clip_dur.setSingleStep(0.5)
        self._clip_dur.setEnabled(False)
        self._clip_dur.setToolTip(
            "Length of the selected clip in the automix (defaults to the "
            "full video)")
        self._clip_dur.valueChanged.connect(self._on_clip_duration_changed)
        dur_row.addWidget(self._clip_dur, 1)
        videos_layout.addLayout(dur_row)
        self._moment_btn = QPushButton("Otro momento")
        self._moment_btn.setEnabled(False)
        self._moment_btn.setToolTip(
            "Re-roll the automix: pick the next-ranked highlight for every clip")
        self._moment_btn.clicked.connect(self._another_moment)
        videos_layout.addWidget(self._moment_btn)
        tabs.addTab(videos, "Videos")

        # ---- Controls tab ---------------------------------------------- #
        controls = QWidget()
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(8, 8, 8, 8)
        self._name_edit = QLineEdit("untitled")
        self._name_edit.textChanged.connect(self._on_change)
        controls_layout.addLayout(
            self._field_row("Project name", self._name_edit))

        self._sync_check = QCheckBox("automix using source beats")
        self._sync_check.toggled.connect(self._on_change)
        controls_layout.addWidget(self._sync_check)

        self._transition_kind = QComboBox()
        self._transition_kind.addItems(MVP_TRANSITIONS)
        self._transition_kind.currentIndexChanged.connect(
            self._on_transition_changed)
        controls_layout.addLayout(
            self._field_row("Transition", self._transition_kind))
        self._post_mvp_note = QLabel("")
        self._post_mvp_note.setWordWrap(True)
        self._post_mvp_note.setStyleSheet("color: #ffb786;")
        controls_layout.addWidget(self._post_mvp_note)
        self._transition_dur = QDoubleSpinBox()
        self._transition_dur.setRange(0.0, 30.0)
        self._transition_dur.setDecimals(3)
        self._transition_dur.setSingleStep(0.1)
        self._transition_dur.setValue(0.5)
        self._transition_dur.valueChanged.connect(self._on_change)
        controls_layout.addLayout(
            self._field_row("Transition duration (s)", self._transition_dur))

        self._text_edit = QLineEdit()
        self._text_edit.setPlaceholderText("title / text overlay (optional)")
        self._text_edit.textChanged.connect(self._on_change)
        controls_layout.addLayout(
            self._field_row("Text overlay", self._text_edit))
        controls_layout.addWidget(self._label(
            "Drag the text directly on the preview to position it (WYSIWYG)"))

        # ---- floating PNG overlays (T047, ADR-0006) ------------------ #
        controls_layout.addWidget(self._label("Image overlays (PNG)"))
        self._images_list = QListWidget()
        self._images_list.setMaximumHeight(96)
        self._images_list.setToolTip(
            "Select an image to move it on the preview; drag its "
            "bottom-right handle to resize (aspect kept)")
        self._images_list.currentRowChanged.connect(self._on_image_row_selected)
        controls_layout.addWidget(self._images_list)
        images_row = QHBoxLayout()
        add_image_btn = QPushButton("+ Add image…")
        add_image_btn.clicked.connect(self._pick_image)
        remove_image_btn = QPushButton("− Remove image")
        remove_image_btn.clicked.connect(self._remove_selected_image)
        images_row.addWidget(add_image_btn)
        images_row.addWidget(remove_image_btn)
        controls_layout.addLayout(images_row)

        fades = QHBoxLayout()
        self._fade_in = QDoubleSpinBox()
        self._fade_in.setRange(0.0, 60.0)
        self._fade_in.setSingleStep(0.1)
        self._fade_in.valueChanged.connect(self._on_change)
        fades.addWidget(self._label("fade-in"))
        fades.addWidget(self._fade_in)
        self._fade_out = QDoubleSpinBox()
        self._fade_out.setRange(0.0, 60.0)
        self._fade_out.setSingleStep(0.1)
        self._fade_out.valueChanged.connect(self._on_change)
        fades.addWidget(self._label("fade-out"))
        fades.addWidget(self._fade_out)
        controls_layout.addLayout(fades)

        self._render_btn = QPushButton("Automix & Render")
        self._render_btn.setEnabled(False)
        self._render_btn.setToolTip(
            "Render the N-track automix to a 16:9 MP4")
        self._render_btn.clicked.connect(self._start_render)
        controls_layout.addWidget(self._render_btn)

        self._render_progress = QProgressBar()
        self._render_progress.setVisible(False)
        self._render_progress.setRange(0, 100)
        controls_layout.addWidget(self._render_progress)

        self._render_cancel_btn = QPushButton("Cancel render")
        self._render_cancel_btn.setEnabled(False)
        self._render_cancel_btn.clicked.connect(self._cancel_render)
        controls_layout.addWidget(self._render_cancel_btn)

        self._render_open_btn = QPushButton("Open output folder")
        self._render_open_btn.setEnabled(False)
        self._render_open_btn.clicked.connect(self._open_output_folder)
        controls_layout.addWidget(self._render_open_btn)

        controls_layout.addStretch(1)
        tabs.addTab(controls, "Controls")
        return tabs

    def _build_preview_workspace(self) -> QWidget:
        """ADR-0002 right column: preview + transport + timeline together."""
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)

        # ---- master frame preview (T040) ------------------------------ #
        preview_header = QLabel("Master preview (16:9, WYSIWYG)")
        preview_header.setObjectName("trackHeader")
        layout.addWidget(preview_header)
        self._preview = MasterPreview()
        layout.addWidget(self._preview, 2)

        # ---- preview transport (T045) -------------------------------- #
        transport = QHBoxLayout()
        self._play_btn = QPushButton("Play")
        self._play_btn.setEnabled(False)
        self._play_btn.setToolTip("Play the sequence preview (space)")
        self._play_btn.clicked.connect(self._play)
        self._pause_btn = QPushButton("Pause")
        self._pause_btn.setEnabled(False)
        self._pause_btn.setToolTip("Freeze the preview at the playhead")
        self._pause_btn.clicked.connect(self._pause)
        self._stop_btn = QPushButton("Stop")
        self._stop_btn.setEnabled(False)
        self._stop_btn.setToolTip("Stop and rewind the preview to 0:00")
        self._stop_btn.clicked.connect(self._stop)
        self._transport_time = QLabel("0.0 / 0.0 s")
        self._transport_time.setObjectName("trackHeader")
        transport.addWidget(self._play_btn)
        transport.addWidget(self._pause_btn)
        transport.addWidget(self._stop_btn)
        transport.addStretch(1)
        transport.addWidget(self._transport_time)
        layout.addLayout(transport)

        # Timeline lives with the preview (ADR-0002 amendment).
        layout.addWidget(self._build_timeline_panel(), 1)
        return container

    # ------------------------------------------------------------------ #
    # Automix & Render (T042/T043, ADR-0001/0002)
    # ------------------------------------------------------------------ #
    def _start_render(self):
        """Run the N-track automix render off the Qt thread."""
        project = self._build_project()
        if not project.sources:
            self.statusBar().showMessage("add at least one video to render",
                                         5000)
            return
        if not self._validate_or_warn(project, modal=True):
            return
        # T054: the default output dir is project-relative; resolve it to an
        # absolute path so "Open output folder" works on macOS.
        out_dir = project.output_dir or str(Path(project.name + "-out").resolve())
        if self._render_worker is not None and self._render_worker.isRunning():
            return                      # a render is already active
        if self._render_worker is not None:
            self._render_worker.deleteLater()
            self._render_worker = None
        self._render_worker = RenderWorker(project, out_dir=out_dir,
                                           ranges=self._selected_ranges)
        self._render_worker.progress.connect(self._on_render_progress)
        self._render_worker.finished_ok.connect(self._on_render_done)
        self._render_worker.failed.connect(self._on_render_failed)
        self._render_worker.cancelled.connect(self._on_render_cancelled)
        self._render_worker.finished.connect(self._on_render_thread_finished)
        self._render_btn.setEnabled(False)
        self._render_cancel_btn.setEnabled(True)
        self._render_progress.setVisible(True)
        self._render_progress.setValue(0)
        self.statusBar().showMessage("rendering… (16:9 youtube)", 0)
        self._render_worker.start()

    def _cancel_render(self):
        if self._render_worker is not None:
            self._render_worker.cancel()
            self._render_cancel_btn.setEnabled(False)
            self.statusBar().showMessage("cancelling render…", 0)

    def _on_render_progress(self, value: float):
        self._render_progress.setValue(int(value))

    def _on_render_done(self, result):
        self._render_reset_ui()
        self._render_open_btn.setEnabled(True)
        self._last_output_dir = Path(result.outputs[0]).parent \
            if result.outputs else None
        self.statusBar().showMessage(
            f"render ok: {len(result.outputs)} file(s) · "
            f"{result.duration_sec:.1f}s · {result.codec}", 0)

    def _on_render_failed(self, message: str):
        self._render_reset_ui()
        self.statusBar().showMessage(f"render failed: {message}", 8000)

    def _on_render_cancelled(self):
        self._render_reset_ui()
        self.statusBar().showMessage("render cancelled", 5000)

    def _render_reset_ui(self):
        self._render_progress.setVisible(False)
        self._render_cancel_btn.setEnabled(False)
        running = bool(self._render_worker
                       and self._render_worker.isRunning())
        self._render_btn.setEnabled(bool(self._clips.count()) and not running)

    def _on_render_thread_finished(self):
        """Reap the completed QThread before allowing a new render.

        Outcome signals are emitted inside ``run()`` and can arrive while
        ``isRunning()`` is still true. Enabling the button there caused an
        immediate retry click to be ignored. ``finished`` is the lifecycle
        boundary at which replacing the worker is safe.
        """
        worker = self.sender()
        if worker is not self._render_worker:
            return
        self._render_worker = None
        worker.deleteLater()
        self._render_progress.setVisible(False)
        self._render_cancel_btn.setEnabled(False)
        self._render_btn.setEnabled(bool(self._clips.count()))

    def _open_output_folder(self):
        target = getattr(self, "_last_output_dir", None)
        if target is None:
            self.statusBar().showMessage("render first, then open the output",
                                         5000)
            return
        # T054: resolve to an ABSOLUTE path — QUrl.fromLocalFile with a
        # relative path (the default out dir is project-relative) opens
        # nothing on macOS.
        folder = Path(target).resolve()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.statusBar().showMessage(
                f"cannot create output folder: {exc}", 5000)
            return
        opened = QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
        if not opened:
            self.statusBar().showMessage(
                f"cannot open output folder: {folder}", 5000)

    def _on_transition_changed(self, *_):
        self._transition_edited = True
        self._post_mvp_note.setText("")
        self._on_change()

    def _build_timeline_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("panel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        header = QFrame()
        header.setObjectName("panelHeader")
        header.setFixedHeight(48)
        h = QVBoxLayout(header)
        h.setContentsMargins(8, 3, 8, 3)
        h.setSpacing(0)
        title = QLabel("Timeline del automix · clic para mover el preview")
        title.setObjectName("trackHeader")
        h.addWidget(title)
        hint = QLabel(
            "V: orden y duración · A: audio de cada fuente · "
            "marcas: beats · línea: posición actual")
        hint.setStyleSheet("color: #8c909f; font-size: 10px;")
        h.addWidget(hint)
        layout.addWidget(header)
        body = QWidget()
        body_layout = QHBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)
        labels = QFrame()
        labels.setFixedWidth(140)
        labels_layout = QVBoxLayout(labels)
        labels_layout.setContentsMargins(8, _RULER_H, 8, 0)
        labels_layout.setSpacing(0)
        for text, color in (("V · Clips", "#4d8eff"),
                            ("A · Audio fuente", "#adc6ff")):
            row = QLabel(text)
            row.setObjectName("trackHeader")
            row.setStyleSheet(
                f"color: {color}; padding: {_LANE_H // 2 - 14}px 0; "
                "border-bottom: 1px solid #424754;")
            labels_layout.addWidget(row)
        labels_layout.addStretch(1)
        body_layout.addWidget(labels)
        # PR #16 review: the canvas sizes to the plan total and scrolls
        # horizontally, so the whole sequence is reachable.
        self.timeline = TimelineWidget()
        scroll = TimelineScrollArea()
        self._timeline_scroll = scroll
        scroll.setWidgetResizable(False)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidget(self.timeline)
        scroll.setMinimumHeight(
            self.timeline.minimumHeight()
            + scroll.horizontalScrollBar().sizeHint().height() + 4)
        self.timeline.playhead_positioned.connect(scroll.reveal_time)
        body_layout.addWidget(scroll, 1)
        layout.addWidget(body, 1)
        return panel

    # ---- menu actions ---------------------------------------------------- #
    def _new_project(self):
        if not self._confirm_discard():
            return
        self.project = new_project()
        self._path = None
        self._project_generation += 1
        self._frame_generation += 1          # pending previews are stale
        self._invalidate_analysis()
        self._sync_ui_from_project()
        self._clear_dirty()
        self._refresh_plan()

    def _open_project(self):
        if not self._confirm_discard():
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "Open project", "", "Project files (*.json)")
        if path:
            self._load_from(path)

    def _save_project(self) -> bool:
        if self._path:
            return self._save_to(self._path)
        return self._save_project_as()

    def _save_project_as(self) -> bool:
        path, _ = QFileDialog.getSaveFileName(
            self, "Save project", "project.json", "Project files (*.json)")
        if not path:
            return False
        return self._save_to(path)
