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
    QSplitter, QTabWidget, QToolButton, QVBoxLayout, QWidget,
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

from .gui_shared import (
    CACHE_DIR,
    DEFAULT_PROFILE,
    DEFAULT_SHOT_SEC,
    DEBOUNCE_MS,
    MVP_TRANSITIONS,
    PLAYBACK_TICK_MS,
    PREVIEW_SCALE,
    PX_PER_SEC,
    _LANE_H,
    _RULER_H,
    effective_fps,
    initial_clip_duration,
    new_project,
    shot_duration,
)
from .timeline_widget import TimelineScrollArea, TimelineWidget
from .timeline import (
    ImageTimelineItem,
    TextTimelineItem,
    Timeline,
    TransitionCue,
    VideoTimelineItem,
    add_item,
    move_item,
    new_item_id,
    overlay_config_from_timeline,
    remove_item,
    timeline_from_project,
    transition_cue_for,
    trim_item,
    transition_for_boundary,
    update_item,
    upsert_transition_cue,
)
from .master_preview import MasterPreview
from .media_workers import MediaWorker, RenderWorker, SelectionWorker


def _png_size(path: str) -> tuple[int, int]:
    """PNG dimensions for default overlay centering (lazy: AGENTS.md import rule)."""
    from PIL import Image

    with Image.open(path) as im:
        return im.size


class MainWindow(QMainWindow):
    def __init__(self, project: Project | None = None):
        self._timeline: Timeline | None = None
        self._selected_boundary: int = -1
        super().__init__()
        self.project = project or new_project()
        # ADR-0009 Phase J: the Timeline is the editable overlay/transition
        # model (T070). The GUI materializes it on startup/load/new so every
        # project it edits migrates without visual change (FR-E31): legacy
        # projects get auto cues from the effective TransitionConfig, and
        # loaded Phase J projects keep their cues.
        self._timeline = (self.project.timeline
                          if self.project.timeline is not None
                          else timeline_from_project(self.project))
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
        # T046/T072: preview audio follows the wall-clock playhead through a
        # bounded QMediaPlayer queue (at most 2 — the overlap window); it
        # degrades cleanly when Qt Multimedia is unavailable.
        self._audio_players: list | None = None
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
        self._preview.video_moved.connect(self._on_preview_video_moved)
        self._preview.video_resized.connect(self._on_preview_video_resized)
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
    def _sync_timeline_from_ui(self):
        """Mirror the left-panel overlay editor INTO the Timeline (T070).

        The left panel edits content/position; the timeline widget edits
        timing. Existing item windows (edited on the timeline) are preserved:
        image ids follow the list order (`image-{i}`), the text item keeps
        its stable id. This runs inside `_build_project`, so the persisted
        intent always reflects both editors (FR-E31/E32).
        """
        if self._timeline is None:
            return
        items = [it for it in self._timeline.items
                 if not isinstance(it, (TextTimelineItem, ImageTimelineItem))]
        old_images = [it for it in self._timeline.items
                      if isinstance(it, ImageTimelineItem)]
        for i in range(self._images_list.count()):
            ov = self._images_list.item(i).data(Qt.UserRole)
            old = next((it for it in old_images if it.id == f"image-{i}"),
                       None)
            unbounded = (old.unbounded if old is not None
                         else (ov.start_sec is None and ov.end_sec is None))
            items.append(ImageTimelineItem(
                id=f"image-{i}",
                start_sec=old.start_sec if old is not None
                else (ov.start_sec if ov.start_sec is not None else 0.0),
                end_sec=old.end_sec if old is not None
                else (ov.end_sec if ov.end_sec is not None
                      else (self.project.total_duration_sec()
                            if self.project.sources else 0.0)),
                path=ov.path, x=ov.x, y=ov.y, width=ov.width,
                opacity=ov.opacity, z_order=ov.z_order,
                legacy_anchor=ov.legacy_anchor,
                unbounded=unbounded))
        text = self._text_edit.text() or None
        if text is not None:
            old = next((it for it in self._timeline.items
                        if isinstance(it, TextTimelineItem)), None)
            items.append(TextTimelineItem(
                id=old.id if old is not None else "text-0",
                z_order=old.z_order if old is not None else 1000,
                start_sec=old.start_sec if old is not None else 0.0,
                end_sec=old.end_sec if old is not None else 0.0,
                text=text,
                text_anchor=self._text_anchor, text_x=self._text_x,
                text_y=self._text_y,
                text_font_size=self.project.overlays.text_font_size,
                text_color=self.project.overlays.text_color,
                text_duration_sec=(old.text_duration_sec
                                   if old is not None else None)))
        self._timeline = Timeline(items=tuple(items),
                                  transitions=self._timeline.transitions)

    def _build_project(self) -> Project:
        clip_configs = [self._clips.item(i).data(Qt.UserRole)
                        for i in range(self._clips.count())]
        base = self.project
        kind = (self._transition_kind.currentText() if self._transition_edited
                else self._preserved_kind or base.transition.kind)
        if self._timeline is not None:
            # Phase J: the Timeline is the persisted intent; the legacy
            # OverlayConfig is derived from it (output-preserving, T067).
            self._sync_timeline_from_ui()
            # The text position is edited directly on the master preview;
            # the derived OverlayConfig mirrors the live UI placement even
            # while no text is set (legacy parity: text_x/y always persist).
            overlays = replace(overlay_config_from_timeline(self._timeline),
                               text_x=self._text_x, text_y=self._text_y)
            return replace(
                base,
                name=self._name_edit.text().strip() or "untitled",
                sources=tuple(clip_configs),
                transition=replace(base.transition, kind=kind,
                                   duration_sec=self._transition_dur.value()),
                overlays=overlays,
                timeline=self._timeline,
                sync_to_bpm=self._sync_check.isChecked(),
                fade_in_sec=self._fade_in.value(),
                fade_out_sec=self._fade_out.value(),
            )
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
        self.timeline.set_timeline(self._timeline)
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
        if len(payload) == 3:            # legacy test payloads (no videos)
            generation, frame, error = payload
            videos = []
        else:
            generation, frame, videos, error = payload
        completed_active = generation == self._frame_in_flight_generation
        if completed_active:
            self._frame_in_flight = False
            self._frame_in_flight_generation = None
        if generation != self._frame_generation or self._closing:
            pass                         # stale result — a newer request wins
        elif error:
            self._preview.set_placeholder(f"preview unavailable: {error}")
        else:
            self._preview.set_frame(frame, images=self._preview_images,
                                    videos=videos)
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
        """Bounded preview-audio queue (T072): at most TWO QMediaPlayers —
        the outgoing and incoming sources of an overlap window — with
        equal-power gains coherent with the cue. Degraded to video-only
        when Qt Multimedia is unavailable."""
        try:
            from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
            self._audio_players: list = []   # [(player, output, path, index)]
            self._audio_ok = True
        except Exception:
            self._audio_players = None      # degraded: video-only preview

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
        """Drive the bounded player queue from the playhead (T072/E12.6).

        Inside an overlap window two sources play at equal-power gains that
        match the render's crossfade envelopes; outside it one source plays
        at full gain. The queue never grows beyond two players.
        """
        if not (self._audio_ok and self._audio_players is not None
                and self._playing):
            return
        try:
            from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
            from .renderer import preview_audio_state

            plan = self.timeline.plan
            if plan is None:
                return
            states, _approx = preview_audio_state(plan, self._playhead)
            players = self._audio_players
            for slot, (clip_index, media_sec, gain) in enumerate(states):
                if not 0 <= clip_index < self._clips.count():
                    continue
                clip = self._clips.item(clip_index).data(Qt.UserRole)
                path = clip.source_path
                if slot >= len(players):
                    player = QMediaPlayer(self)
                    output = QAudioOutput(self)
                    player.setAudioOutput(output)
                    players.append([player, output, None, None])
                player, output, cur_path, cur_index = players[slot]
                if cur_path != path or cur_index != clip_index:
                    player.setSource(QUrl.fromLocalFile(path))
                    players[slot][2] = path
                    players[slot][3] = clip_index
                output.setVolume(0.5 * float(gain))
                if (player.playbackState()
                        != QMediaPlayer.PlaybackState.PlayingState):
                    player.play()
                target_ms = int(media_sec * 1000)
                if abs(player.position() - target_ms) > 250:
                    player.setPosition(target_ms)
            # bounded queue: release any player beyond the active sources
            while len(players) > len(states):
                _, player_out, _, _ = players.pop()
                try:
                    player_out.stop()
                except Exception:
                    pass
        except Exception:
            pass                           # audio is best-effort in preview

    def _stop_preview_audio(self):
        if self._audio_players is not None:
            for player, _out, _path, _index in self._audio_players:
                try:
                    player.stop()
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
        if self._audio_players is not None:
            for player, _out, _path, _index in self._audio_players:
                try:
                    player.pause()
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
        png_w, png_h = _png_size(path)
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

    def _video_items(self):
        """VideoTimelineItems of the editable timeline (stable order)."""
        if self._timeline is None:
            return []
        return [it for it in self._timeline.items
                if isinstance(it, VideoTimelineItem)]

    def _pick_cta_video(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Add CTA video overlay", "",
            "Videos (*.mp4 *.mov *.mkv *.webm)")
        if path:
            self._add_cta_video(path)

    def _add_cta_video(self, path: str):
        if self._timeline is None:
            return
        item = VideoTimelineItem(
            id=new_item_id(self._timeline, "video"),
            start_sec=0.0,
            end_sec=max(0.0, self.project.total_duration_sec()),
            path=path, x=0.625, y=0.7, width=0.3,
            chroma_color=(0, 255, 0),
            chroma_tolerance=0.10, softness=0.0, spill_suppression=0.0,
            muted=True, play_once=True)
        self._apply_timeline_edit(add_item(self._timeline, item))
        self._videos_list.setCurrentRow(len(self._video_items()) - 1)
        self._populate_chroma_form(item)

    def _remove_selected_video(self):
        row = self._videos_list.currentRow()
        videos = self._video_items()
        if self._timeline is None or not 0 <= row < len(videos):
            return
        self._apply_timeline_edit(
            remove_item(self._timeline, videos[row].id))
        self._preview.set_video_selected(False)
        self._preview.update()

    def _on_video_row_selected(self, row: int):
        videos = self._video_items()
        if not 0 <= row < len(videos):
            return
        item = videos[row]
        self._populate_chroma_form(item)
        self._preview.set_video_selected(True, item.id)

    def _populate_chroma_form(self, item: VideoTimelineItem):
        self._chroma_color.blockSignals(True)
        self._chroma_tolerance.blockSignals(True)
        self._chroma_softness.blockSignals(True)
        self._chroma_spill.blockSignals(True)
        try:
            self._chroma_color.setText(
                "".join(f"{c:02X}" for c in item.chroma_color))
            self._chroma_tolerance.setValue(item.chroma_tolerance)
            self._chroma_softness.setValue(item.softness)
            self._chroma_spill.setValue(item.spill_suppression)
        finally:
            self._chroma_color.blockSignals(False)
            self._chroma_tolerance.blockSignals(False)
            self._chroma_softness.blockSignals(False)
            self._chroma_spill.blockSignals(False)

    def _on_chroma_edited(self, *_):
        if self._timeline is None:
            return
        row = self._videos_list.currentRow()
        videos = self._video_items()
        if not 0 <= row < len(videos):
            return
        try:
            key = tuple(int(self._chroma_color.text()[i:i + 2], 16)
                        for i in (0, 2, 4))
            updated = update_item(
                self._timeline, videos[row].id,
                chroma_color=key,
                chroma_tolerance=self._chroma_tolerance.value(),
                softness=self._chroma_softness.value(),
                spill_suppression=self._chroma_spill.value())
        except Exception:
            return
        self._apply_timeline_edit(updated)

    def _on_preview_video_moved(self, item_id: str, nx: float, ny: float):
        if self._timeline is None:
            return
        try:
            updated = update_item(self._timeline, item_id, x=nx, y=ny)
        except Exception:
            return
        self._apply_timeline_edit(updated)

    def _on_preview_video_resized(self, item_id: str, width: float):
        if self._timeline is None:
            return
        try:
            updated = update_item(self._timeline, item_id, width=width)
        except Exception:
            return
        self._apply_timeline_edit(updated)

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
                # A live render must be awaited like the other workers: the
                # app must never exit with a running QThread (Qt aborts in
                # QThread::~QThread at Python finalization — the historical
                # close-time crash). Cancel is prompt (checked per frame) and
                # `_finish_close` re-attempts the close once it reaps.
                self._render_worker.cancel()
                self._render_worker.finished.connect(self._finish_close)
            self._worker.request_shutdown()
            self._selection_worker.request_shutdown()
        if (self._worker.isRunning()
                or self._selection_worker.isRunning()
                or (self._render_worker is not None
                    and self._render_worker.isRunning())):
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
        self._videos_list.clear()
        if self._timeline is not None:
            for it in self._timeline.items:
                if isinstance(it, VideoTimelineItem):
                    from pathlib import Path as _P
                    self._videos_list.addItem(
                        f"{_P(it.path).name} · {it.start_sec:.1f}–"
                        f"{it.end_sec:.1f}s")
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

        # ---- CTA video overlays (T073, ADR-0009 §5) ------------------ #
        controls_layout.addWidget(self._label(
            "CTA video (chroma, muted, play-once)"))
        self._videos_list = QListWidget()
        self._videos_list.setMaximumHeight(72)
        self._videos_list.setToolTip(
            "Video overlay con fondo removido por color clave; se mueve/"
            "redimensiona en el preview y se recorta en el timeline")
        self._videos_list.currentRowChanged.connect(
            self._on_video_row_selected)
        controls_layout.addWidget(self._videos_list)
        videos_row = QHBoxLayout()
        add_video_btn = QPushButton("+ Add CTA video…")
        add_video_btn.clicked.connect(self._pick_cta_video)
        remove_video_btn = QPushButton("− Remove CTA")
        remove_video_btn.clicked.connect(self._remove_selected_video)
        videos_row.addWidget(add_video_btn)
        videos_row.addWidget(remove_video_btn)
        controls_layout.addLayout(videos_row)
        chroma_grid = QHBoxLayout()
        self._chroma_color = QLineEdit("00FF00")
        self._chroma_color.setMaximumWidth(80)
        self._chroma_color.textChanged.connect(self._on_chroma_edited)
        self._chroma_tolerance = QDoubleSpinBox()
        self._chroma_tolerance.setRange(0.0, 1.0)
        self._chroma_tolerance.setSingleStep(0.01)
        self._chroma_tolerance.setValue(0.10)
        self._chroma_tolerance.valueChanged.connect(self._on_chroma_edited)
        self._chroma_softness = QDoubleSpinBox()
        self._chroma_softness.setRange(0.0, 1.0)
        self._chroma_softness.setSingleStep(0.01)
        self._chroma_softness.setValue(0.0)
        self._chroma_softness.valueChanged.connect(self._on_chroma_edited)
        self._chroma_spill = QDoubleSpinBox()
        self._chroma_spill.setRange(0.0, 1.0)
        self._chroma_spill.setSingleStep(0.05)
        self._chroma_spill.setValue(0.0)
        self._chroma_spill.valueChanged.connect(self._on_chroma_edited)
        chroma_grid.addWidget(self._label("key"))
        chroma_grid.addWidget(self._chroma_color)
        chroma_grid.addWidget(self._label("tol"))
        chroma_grid.addWidget(self._chroma_tolerance)
        chroma_grid.addWidget(self._label("soft"))
        chroma_grid.addWidget(self._chroma_softness)
        chroma_grid.addWidget(self._label("spill"))
        chroma_grid.addWidget(self._chroma_spill)
        controls_layout.addLayout(chroma_grid)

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
        # T072: honest preview-audio labeling — the overlap audition is
        # equal-power over the same windows as the render; retiming/DSP
        # (phase-lock, limiting) stay render-only (ADR-0008).
        audio_hint = QLabel("audio: equal-power (retiming render-only)")
        audio_hint.setStyleSheet("color: #8c909f; font-size: 10px;")
        audio_hint.setToolTip(
            "El preview reproduce el overlap con ganancias equal-power "
            "coherentes con la transición; el retiming de tempo y el "
            "limitador solo existen en el render final.")
        transport.addWidget(self._transport_time)
        transport.addWidget(audio_hint)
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
        h = QHBoxLayout(header)
        h.setContentsMargins(8, 3, 8, 3)
        h.setSpacing(6)
        title_box = QVBoxLayout()
        title_box.setSpacing(0)
        title = QLabel("Timeline multicapa · clic: mover preview · "
                       "Cmd/Ctrl+rueda: zoom")
        title.setObjectName("trackHeader")
        title_box.addWidget(title)
        hint = QLabel(
            "V: clips · T: transiciones · O: overlays (arrastra el cuerpo o "
            "los bordes) · marcas: beats · línea: posición actual")
        hint.setStyleSheet("color: #8c909f; font-size: 10px;")
        title_box.addWidget(hint)
        h.addLayout(title_box, 1)
        for text, handler in (("−", self._zoom_out), ("+", self._zoom_in),
                              ("Fit", self._fit_zoom)):
            btn = QToolButton()
            btn.setText(text)
            btn.setToolTip("zoom temporal (no cambia el proyecto)")
            btn.clicked.connect(handler)
            h.addWidget(btn)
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
                            ("T · Transiciones", "#ff9d4d"),
                            ("O · Overlays", "#7ad1ff")):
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
        # T070: editable overlay lanes — selection, body drag and handles.
        # The widget only emits; the controller applies the pure mutations.
        self.timeline.item_selected.connect(self._on_timeline_item_selected)
        self.timeline.transition_selected.connect(
            self._on_timeline_transition_selected)
        self.timeline.item_moved.connect(self._on_timeline_item_moved)
        self.timeline.item_trimmed.connect(self._on_timeline_item_trimmed)
        body_layout.addWidget(scroll, 1)
        layout.addWidget(body, 1)
        # T071: per-boundary transition inspector (kind + overlap). A manual
        # cue survives AutoMix recalculation (FR-E33); the GUI limits a new
        # overlap to min(duration) − 1 frame (ADR-0009 §3).
        inspector = QFrame()
        inspector.setObjectName("panelHeader")
        inspector.setVisible(False)
        self._cue_inspector = inspector
        ins = QHBoxLayout(inspector)
        ins.setContentsMargins(8, 4, 8, 4)
        self._cue_label = QLabel("Transición")
        self._cue_label.setObjectName("trackHeader")
        self._cue_kind = QComboBox()
        self._cue_kind.addItems(MVP_TRANSITIONS)
        self._cue_overlap = QDoubleSpinBox()
        self._cue_overlap.setRange(0.0, 30.0)
        self._cue_overlap.setDecimals(3)
        self._cue_overlap.setSuffix(" s")
        self._cue_kind.currentIndexChanged.connect(self._on_cue_edited)
        self._cue_overlap.valueChanged.connect(self._on_cue_edited)
        ins.addWidget(self._cue_label)
        ins.addWidget(self._cue_kind, 1)
        ins.addWidget(QLabel("overlap"))
        ins.addWidget(self._cue_overlap)
        layout.addWidget(inspector)
        return panel

    # ---- timeline editing (T070): pure mutations applied by controller -- #
    def _zoom_in(self):
        self._timeline_scroll.zoom_at_cursor(
            self._timeline_scroll.viewport().width() / 2.0, 1.25)

    def _zoom_out(self):
        self._timeline_scroll.zoom_at_cursor(
            self._timeline_scroll.viewport().width() / 2.0, 0.8)

    def _fit_zoom(self):
        self.timeline.fit_zoom(self._timeline_scroll.viewport().width())
        self._timeline_scroll.horizontalScrollBar().setValue(0)

    def _apply_timeline_edit(self, updated: Timeline):
        self._timeline = updated
        self._refresh_videos_list()
        self._mark_dirty()
        self._frame_generation += 1
        self._on_change()

    def _refresh_videos_list(self):
        """The CTA list is a view of the timeline's video items (T073)."""
        from pathlib import Path as _P

        if not hasattr(self, "_videos_list"):
            return
        row = self._videos_list.currentRow()
        self._videos_list.blockSignals(True)
        self._videos_list.clear()
        for it in self._video_items():
            self._videos_list.addItem(
                f"{_P(it.path).name} · {it.start_sec:.1f}–{it.end_sec:.1f}s")
        self._videos_list.blockSignals(False)
        self._videos_list.setCurrentRow(
            min(max(row, 0), max(0, self._videos_list.count() - 1)))

    def _on_timeline_item_moved(self, item_id: str, start_sec: float):
        if self._timeline is None:
            return
        self._apply_timeline_edit(
            move_item(self._timeline, item_id, start_sec))

    def _on_timeline_item_trimmed(self, item_id: str, start_sec: float,
                                  end_sec: float):
        if self._timeline is None:
            return
        try:
            updated = trim_item(self._timeline, item_id,
                                start_sec=start_sec, end_sec=end_sec)
        except Exception:
            return
        self._apply_timeline_edit(updated)

    def _on_timeline_item_selected(self, item_id: str):
        """Timeline selection drives the master-preview chrome (FR-E35)."""
        if self._timeline is None or not item_id:
            self._preview.set_selection(-1)
            self._preview.set_text_selected(False)
            self._preview.set_video_selected(False) if hasattr(
                self._preview, "set_video_selected") else None
            return
        images = [it for it in self._timeline.items
                  if isinstance(it, ImageTimelineItem)]
        ids = [it.id for it in images]
        if item_id in ids:
            self._preview.set_selection(ids.index(item_id))
            self._preview.set_text_selected(False)
            return
        if any(isinstance(it, TextTimelineItem) and it.id == item_id
               for it in self._timeline.items):
            self._preview.set_text_selected(True)
            self._preview.set_selection(-1)
            return
        self._preview.set_video_selected(True, item_id)
        self._preview.set_selection(-1)
        self._preview.set_text_selected(False)

    def _on_timeline_transition_selected(self, boundary: int):
        """Boundary selection feeds the transition inspector (T071)."""
        self._selected_boundary = boundary
        plan = self.timeline.plan
        if boundary < 0 or plan is None or boundary + 1 >= len(plan.cuts):
            self._cue_inspector.setVisible(False)
            return
        prev = plan.cuts[boundary]
        nxt = plan.cuts[boundary + 1]
        shortest = min(prev.duration_sec, nxt.duration_sec)
        one_frame = 1.0 / max(1, plan.fps)
        # ADR-0009 §3: a NEW overlap is capped at min(duration) − 1 frame so
        # the window always fits both clips (FR-E34).
        self._cue_overlap.setMaximum(max(0.0, shortest - one_frame))
        project = self._build_project()
        kind, overlap = transition_for_boundary(
            project.timeline if project.timeline is not None
            else timeline_from_project(project), boundary,
            project.transition)
        cue = (transition_cue_for(project.timeline, boundary)
               if project.timeline is not None else None)
        self._cue_label.setText(
            f"Transición {boundary + 1}→{boundary + 2}"
            + (f" [{cue.source}]" if cue is not None
               and cue.source == "manual" else " [auto]"))
        self._cue_inspector.setVisible(True)
        self._cue_kind.blockSignals(True)
        self._cue_overlap.blockSignals(True)
        try:
            self._cue_kind.setCurrentText(kind)
            self._cue_overlap.setValue(overlap)
        finally:
            self._cue_kind.blockSignals(False)
            self._cue_overlap.blockSignals(False)

    def _on_cue_edited(self, *_):
        """Persist a MANUAL cue for the selected boundary (FR-E33)."""
        if self._selected_boundary < 0 or self._timeline is None:
            return
        kind = self._cue_kind.currentText()
        overlap = self._cue_overlap.value()
        existing = transition_cue_for(self._timeline, self._selected_boundary)
        cue_id = (existing.id if existing is not None
                  else f"transition-{self._selected_boundary}")
        try:
            updated = upsert_transition_cue(self._timeline, TransitionCue(
                id=cue_id, boundary_index=self._selected_boundary,
                kind=kind, overlap_sec=overlap, source="manual"))
        except Exception as exc:
            self.statusBar().showMessage(f"invalid transition cue: {exc}",
                                         8000)
            return
        self._apply_timeline_edit(updated)

    # ---- menu actions ---------------------------------------------------- #
    def _new_project(self):
        if not self._confirm_discard():
            return
        self.project = new_project()
        self._timeline = Timeline()   # Phase J from the start (T070)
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
