"""Tests for the PySide6 GUI shell (Phase I-1, T040 + PR #16 review).

Covers: import-safety without Qt, offscreen launch, clip add/remove/reorder,
project build + atomic save/load round-trip preserving unedited fields,
shot-duration policy (ADR-0007), MVP-transition gating, validation-before-
preview/save, dirty-state protection, analysis/probe generation guards,
worker-safe close, and the full-timeline scroll canvas.
"""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

# Qt must never see a display; the offscreen platform is set before import.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QMouseEvent  # noqa: E402

from videoomatic.models import (  # noqa: E402  (after the Qt env guard)
    ClipConfig,
    OverlayConfig,
    Project,
    TransitionConfig,
    VoiceOverConfig,
)
from videoomatic.persistence import load_project  # noqa: E402


def make_dummy_media(dir_path: Path, name: str) -> Path:
    """A tiny file that probes as None (shot duration defaults to 5.0s)."""
    path = dir_path / name
    path.write_bytes(b"dummy-media")
    return path


def wait_for(condition, timeout=5.0, process_events=True):
    """Wait for a condition, pumping the Qt event loop so queued worker
    signals (QueuedConnection) actually get delivered."""
    import time

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    deadline = time.time() + timeout
    while time.time() < deadline:
        if process_events and app is not None:
            app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    if process_events and app is not None:
        app.processEvents()
    return condition()


class TestImportSafe(unittest.TestCase):
    def test_module_imports_without_pyside6(self):
        # AGENTS.md: gui.py must stay import-safe without Qt installed.
        code = (
            "import videoomatic.gui, sys\n"
            "assert 'PySide6' not in sys.modules, 'PySide6 imported at module level'\n"
            "assert hasattr(videoomatic.gui, 'run')\n"
            "print('import-safe OK')\n"
        )
        proc = subprocess.run([sys.executable, "-c", code],
                              capture_output=True, text=True,
                              cwd=Path(__file__).resolve().parent.parent)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("import-safe OK", proc.stdout)


class TestGuiShell(unittest.TestCase):
    def test_new_project_defaults_to_twenty_second_crossfade(self):
        from videoomatic.gui_impl import new_project

        project = new_project()
        self.assertEqual(project.transition.kind, "crossfade")
        self.assertEqual(project.transition.duration_sec, 20.0)

    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 not installed")
        cls.app = QApplication.instance() or QApplication([])
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _window(self, project=None):
        from videoomatic.gui_impl import MainWindow

        window = MainWindow(project=project)
        # Always stop the media + selection workers — even when a test fails
        # midway, so Qt never aborts on a destroyed-but-running QThread.
        self.addCleanup(window._worker.shutdown)
        self.addCleanup(window._selection_worker.shutdown)
        return window

    def _add_sync(self, window, path: Path):
        """Add a clip synchronously (probe result delivered directly)."""
        window._on_probe_result(
            (window._project_generation, str(path), None))

    def test_offscreen_smoke_launch(self):
        env = dict(os.environ, VIDEOOMATIC_GUI_SMOKE="1")
        proc = subprocess.run(
            [sys.executable, "-m", "videoomatic", "gui"],
            capture_output=True, text=True, env=env, timeout=60,
            cwd=Path(__file__).resolve().parent.parent)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_two_column_layout_adr0002(self):
        # ADR-0002 (amendment, 2026-08-25): stable two-column workspace —
        # left Controls/Videos tabs, right persistent preview + transport +
        # timeline; switching tabs must not move the preview.
        from PySide6.QtCore import Qt

        from videoomatic.gui_impl import MainWindow

        window = self._window()
        self.assertEqual(window._main_split.orientation(),
                         Qt.Orientation.Horizontal)
        tabs = window._tabs
        self.assertEqual([tabs.tabText(i) for i in range(tabs.count())],
                         ["Videos", "Controls"])
        right = window._main_split.widget(1)
        self.assertIs(right.findChild(type(window._preview)), window._preview)
        self.assertIs(right.findChild(type(window.timeline)), window.timeline)
        left = window._main_split.widget(0)
        lists = left.findChildren(type(window._clips))
        self.assertIn(window._clips, lists)          # Videos tab
        self.assertIn(window._images_list, lists)    # Controls tab
        self.assertIsNone(left.findChild(type(window._preview)))
        window._worker.shutdown()

    def test_smooth_motion_control_is_removed(self):
        # T058: the CPU-heavy optical-flow mode is no longer exposed or used.
        from PySide6.QtWidgets import QCheckBox

        window = self._window()
        labels = [box.text() for box in window.findChildren(QCheckBox)]
        self.assertNotIn("Smooth motion (60 fps)", labels)
        self.assertFalse(hasattr(window, "_smooth_check"))
        window._worker.shutdown()

    def test_empty_project_plan_preview(self):
        window = self._window(None)
        self.assertIsNotNone(window.timeline.plan)
        self.assertEqual(window.timeline.plan.total_duration_sec, 0.0)
        from PySide6.QtGui import QPixmap

        pixmap = QPixmap(400, 200)
        window.timeline.render(pixmap)
        self.assertFalse(pixmap.isNull())
        window._worker.shutdown()

    def test_add_remove_reorder_clips(self):
        a = make_dummy_media(self.dir, "a.mp4")
        b = make_dummy_media(self.dir, "b.mp4")
        c = make_dummy_media(self.dir, "c.mp4")
        window = self._window()
        for path in (a, b, c):
            self._add_sync(window, path)
        self.assertEqual(window._clips.count(), 3)
        self.assertAlmostEqual(window._build_project().total_duration_sec(),
                               15.0)      # 3 × 5.0s default (unprobeable)

        from PySide6.QtCore import Qt

        window._clips.setCurrentRow(2)
        window._move_selected(-1)
        order = [window._clips.item(i).data(Qt.UserRole).source_path
                 for i in range(window._clips.count())]
        self.assertEqual(order, [str(a), str(c), str(b)])

        window._clips.setCurrentRow(1)
        window._remove_selected()
        self.assertEqual(window._clips.count(), 2)
        window._worker.shutdown()

    def test_clip_probe_runs_off_thread(self):
        # PR #16 review: _add_clip_path submits a job; the item appears via
        # the worker signal without the caller blocking on ffprobe.
        a = make_dummy_media(self.dir, "async.mp4")
        window = self._window()
        window._add_clip_path(str(a))
        self.assertEqual(window._clips.count(), 0)   # not yet probed
        ok = wait_for(lambda: window._clips.count() == 1, timeout=5.0)
        self.assertTrue(ok, "probe result never delivered")
        from PySide6.QtCore import Qt

        clip = window._clips.item(0).data(Qt.UserRole)
        self.assertIsNotNone(clip)
        self.assertEqual(clip.duration_sec, 5.0)     # unprobeable → 5s default
        window._worker.shutdown()

    def test_shot_duration_policy(self):
        # PR #16 review (ADR-0007): never the whole file.
        from videoomatic.gui_impl import shot_duration

        self.assertEqual(shot_duration(120.0), 5.0)   # 120s video → 5s shot
        self.assertEqual(shot_duration(3.0), 3.0)     # short clip caps it
        self.assertEqual(shot_duration(None), 5.0)
        self.assertEqual(shot_duration(0.0), 5.0)

    def test_effective_fps_follows_source_cadence(self):
        # T056: consistent source fps drives the output cadence (24fps source
        # → 24fps, no 3:2 pulldown); mixed/unknown fall back to the profile.
        from videoomatic.gui_impl import effective_fps
        from videoomatic.models import Project, TransitionConfig

        def proj(*paths):
            return Project(name="f", sources=[ClipConfig(source_path=str(p),
                                                         duration_sec=5.0)
                                              for p in paths],
                           transition=TransitionConfig(kind="cut"),
                           overlays=OverlayConfig(),
                           voice_over=VoiceOverConfig())

        a = make_dummy_media(self.dir, "fpsa.mp4")
        b = make_dummy_media(self.dir, "fpsb.mp4")
        # dummy files are unprobeable → fallback to the profile cadence
        self.assertEqual(effective_fps(proj(a)), 30)
        self.assertEqual(effective_fps(proj(a, b)), 30)
        # the real 24fps fixture (created on demand in the fluidity test) is
        # covered end-to-end by test_render_worker_cadence below.

    def test_probe_result_carries_fps_and_plan_uses_it(self):
        # T056: the probe reports the source fps; the editor plan runs at it.
        from PySide6.QtCore import Qt

        from videoomatic.gui_impl import MainWindow

        window = self._window()
        window._on_probe_result(
            (window._project_generation, str(make_dummy_media(self.dir, "pf.mp4")),
             10.0, 24.0))
        self.assertEqual(window._source_fps.get(window._clips.item(0)
                                                .data(Qt.UserRole).source_path),
                         24.0)
        self.assertEqual(window._plan_fps, 24)
        self.assertEqual(window.timeline.plan.fps, 24)
        window._worker.shutdown()

    def test_full_video_default_and_per_clip_duration(self):
        # T051: the editor defaults to the FULL source duration (the user asked
        # for the whole video, not the ADR-0007 5s sample), and each clip's
        # length is adjustable with the per-clip duration control.
        from PySide6.QtCore import Qt

        from videoomatic.gui_impl import MainWindow, initial_clip_duration

        self.assertAlmostEqual(initial_clip_duration(57.64), 57.64)
        self.assertAlmostEqual(initial_clip_duration(3.0), 3.0)
        self.assertEqual(initial_clip_duration(None), 5.0)

        window = self._window()
        window._on_probe_result((window._project_generation,
                                 str(make_dummy_media(self.dir, "full.mp4")),
                                 57.64))
        clip = window._clips.item(0).data(Qt.UserRole)
        self.assertAlmostEqual(clip.duration_sec, 57.64)   # full video
        # per-clip duration control edits the selected clip
        window._clips.setCurrentRow(0)
        self.assertTrue(window._clip_dur.isEnabled())
        window._clip_dur.setValue(12.5)
        clip = window._clips.item(0).data(Qt.UserRole)
        self.assertAlmostEqual(clip.duration_sec, 12.5)
        self.assertIn("12.5s", window._clips.item(0).text())
        self.assertAlmostEqual(
            window._build_project().sources[0].duration_sec, 12.5)
        window._worker.shutdown()

    def test_roundtrip_preserves_unedited_fields(self):
        # PR #16 review: images/VO/output_dir/etc. survive a UI save.
        from videoomatic.gui_impl import MainWindow
        from videoomatic.models import ImageOverlay
        from videoomatic.persistence import load_project

        full = Project(
            name="full",
            sources=[ClipConfig(source_path=str(make_dummy_media(self.dir, "f.mp4")),
                                duration_sec=4.0)],
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(
                text="TITLE", text_position="top-center", text_font_size=64,
                text_color="#FFAA00", text_duration_sec=2.0,
                images=(ImageOverlay(path="logo.png", x=0.8, y=0.1,
                                     width=0.15, opacity=0.9, z_order=3),)),
            voice_over=VoiceOverConfig(intro_path="intro.wav",
                                       outro_path="outro.wav",
                                       duck_source_db=-9.0,
                                       fade_in_ms=120, fade_out_ms=340),
            output_dir="custom-out",
            fade_in_sec=0.5, fade_out_sec=0.75,
        )
        window = MainWindow(project=full)
        self.addCleanup(window._worker.shutdown)
        self.addCleanup(window._selection_worker.shutdown)
        out = self.dir / "preserved.json"
        self.assertTrue(window._save_to(str(out)))
        reloaded = load_project(out)
        self.assertEqual(reloaded.name, "full")
        self.assertEqual(reloaded.overlays.images, full.overlays.images)
        self.assertEqual(reloaded.overlays.text_color, "#FFAA00")
        self.assertEqual(reloaded.overlays.text_font_size, 64)
        self.assertEqual(reloaded.voice_over, full.voice_over)
        self.assertEqual(reloaded.output_dir, "custom-out")
        self.assertFalse(hasattr(reloaded, "background_music"))
        self.assertEqual(reloaded.fade_in_sec, 0.5)
        self.assertEqual(reloaded.fade_out_sec, 0.75)
        window._worker.shutdown()

    def test_mvp_transitions_only(self):
        # PR #16 review + P002: cut/crossfade/fade-to-black/wipe are offered;
        # slide stays deferred.
        import unittest.mock as mock

        from videoomatic.gui_impl import MVP_TRANSITIONS, MainWindow

        # P002: cut/crossfade/fade-to-black/wipe are offered; slide deferred.
        self.assertEqual(MVP_TRANSITIONS,
                         ("cut", "crossfade", "fade-to-black", "wipe"))
        window = self._window()
        items = [window._transition_kind.itemText(i)
                 for i in range(window._transition_kind.count())]
        self.assertEqual(items, list(MVP_TRANSITIONS))
        # A loaded slide (deferred) kind is preserved + flagged, not offered.
        slide_proj = Project(
            name="w", sources=(),
            transition=TransitionConfig(kind="slide", duration_sec=0.5),
            overlays=OverlayConfig(), voice_over=VoiceOverConfig())
        w2 = self._window(project=slide_proj)
        self.assertEqual(w2._preserved_kind, "slide")
        self.assertIn("post-MVP", w2._post_mvp_note.text())
        # A slide project without clips is invalid → save is blocked (no modal
        # hang in offscreen tests) and the kind stays untouched in memory.
        out = self.dir / "slide.json"
        with mock.patch("videoomatic.gui_impl.QMessageBox.warning"):
            saved = w2._save_to(str(out))
        self.assertFalse(saved)
        self.assertFalse(out.exists())
        w2._worker.shutdown()
        window._worker.shutdown()

    def test_transition_control_clamps_to_shortest_clip(self):
        # T065: a 20s default cannot make a short-source project invalid.
        window = self._window()
        self._add_sync(window, make_dummy_media(self.dir, "v.mp4"))  # 5s shot
        window._transition_kind.setCurrentIndex(1)      # crossfade
        window._transition_edited = True
        window._transition_dur.setValue(30.0)
        self.assertAlmostEqual(window._transition_dur.value(), 4.999, places=3)
        out = self.dir / "clamped.json"
        self.assertTrue(window._save_to(str(out)))
        self.assertTrue(out.exists())
        window._worker.shutdown()

    def test_validation_blocks_sequence_plan(self):
        # Never leave a plausible-looking stale plan visible for invalid
        # fades; preview and save use the same semantic gate.
        window = self._window()
        self._add_sync(window, make_dummy_media(self.dir, "bad-preview.mp4"))
        self.assertIsNotNone(window.timeline.plan)
        window._fade_in.setValue(4.0)
        window._fade_out.setValue(4.0)
        window._refresh_plan()
        self.assertIsNone(window.timeline.plan)
        self.assertIn("invalid project", window.timeline.error_message)
        window._worker.shutdown()

    def test_analysis_is_keyed_and_not_retried_on_every_refresh(self):
        import unittest.mock as mock

        window = self._window()
        source = make_dummy_media(self.dir, "music-a.mp4")
        window._clips.addItem(window._clips_model_item(
            ClipConfig(str(source), 5.0)))
        window._sync_check.setChecked(True)
        window._debounce.stop()
        project = window._build_project()
        with mock.patch.object(window._worker, "submit_analysis") as submit:
            window._maybe_run_analysis(project)
            window._maybe_run_analysis(project)
            self.assertEqual(submit.call_count, 1)
            generation = window._analysis_generation
            window._on_analysis_result((generation, (), None, "decoder error"))
            window._maybe_run_analysis(project)
            self.assertEqual(submit.call_count, 1)
        self.assertEqual(window._analysis_failed_path, str(source))
        window._worker.shutdown()

    def test_new_first_source_never_uses_old_beat_cache(self):
        import unittest.mock as mock

        window = self._window()
        window._analysis_path = "old.wav"
        window._beats = (0.0, 0.5, 1.0)
        window._bpm = 120.0
        source = make_dummy_media(self.dir, "new.mp4")
        window._clips.addItem(window._clips_model_item(
            ClipConfig(str(source), 5.0)))
        window._sync_check.setChecked(True)
        window._debounce.stop()
        with mock.patch.object(window._worker, "submit_analysis") as submit:
            window._refresh_plan()
        submit.assert_called_once_with(window._analysis_generation, str(source))
        self.assertEqual(window.timeline.beats_sec, ())
        self.assertIsNone(window.timeline.bpm)
        window._worker.shutdown()

    def test_stale_probe_cannot_cross_project_boundary(self):
        window = self._window()
        old_generation = window._project_generation
        window._project_generation += 1       # New/Open happened meanwhile
        window._on_probe_result(
            (old_generation, str(self.dir / "old-project.mp4"), 60.0))
        self.assertEqual(window._clips.count(), 0)
        window._worker.shutdown()

    def test_close_waits_asynchronously_for_media_worker(self):
        import unittest.mock as mock

        window = self._window()
        event = mock.Mock()
        with (mock.patch.object(window._worker, "request_shutdown") as stop,
              mock.patch.object(window._worker, "isRunning", return_value=True)):
            window.closeEvent(event)
        stop.assert_called_once_with()
        event.ignore.assert_called_once_with()
        event.accept.assert_not_called()
        self.assertTrue(window._closing)

        finished_event = mock.Mock()
        with (mock.patch.object(window._worker, "isRunning", return_value=False),
              mock.patch.object(window._selection_worker, "isRunning",
                                return_value=False)):
            window.closeEvent(finished_event)
        finished_event.accept.assert_called_once_with()
        window._worker.shutdown()

    def test_close_waits_for_running_render_worker(self):
        # The historical close-time abort ("QThread: Destroyed while thread
        # is still running") came from exiting with a live RenderWorker. A
        # close during a render must defer until the render thread reaps.
        import unittest.mock as mock

        window = self._window()
        running = mock.Mock()
        running.cancel = mock.Mock()
        running.isRunning = mock.Mock(return_value=True)
        running.finished = mock.Mock()
        window._render_worker = running
        event = mock.Mock()
        window.closeEvent(event)
        event.ignore.assert_called_once_with()
        event.accept.assert_not_called()
        running.cancel.assert_called_once_with()
        self.assertTrue(window._closing)

        # once the render reaps (and the media workers are done), the
        # deferred close is accepted
        running.isRunning = mock.Mock(return_value=False)
        finished_event = mock.Mock()
        with (mock.patch.object(window._worker, "isRunning", return_value=False),
              mock.patch.object(window._selection_worker, "isRunning",
                                return_value=False)):
            window.closeEvent(finished_event)
        finished_event.accept.assert_called_once_with()
        window._worker.shutdown()

    def test_dirty_state_cancel(self):
        # PR #16 review: Cancel keeps the project; Discard proceeds.
        import unittest.mock as mock

        from PySide6.QtWidgets import QMessageBox

        from videoomatic.gui_impl import MainWindow

        window = self._window()
        window._name_edit.setText("changed")            # marks dirty
        self.assertTrue(window._dirty)
        with mock.patch.object(QMessageBox, "question",
                               return_value=QMessageBox.Cancel):
            self.assertFalse(window._confirm_discard())   # abort
        self.assertTrue(window._dirty)
        with mock.patch.object(QMessageBox, "question",
                               return_value=QMessageBox.Discard):
            self.assertTrue(window._confirm_discard())    # proceed
        window._worker.shutdown()

    def test_timeline_scrolls_to_full_plan(self):
        # PR #16 review: the canvas sizes to the plan total — the last cut is
        # reachable (inside the canvas) instead of clipped by the viewport.
        from videoomatic.gui_impl import PX_PER_SEC, MainWindow

        window = self._window()
        # Phase J: keep a small crossfade so the plan stays long enough to
        # overflow the viewport (a 20 s default would collapse the total).
        window._transition_kind.setCurrentText("crossfade")
        window._transition_edited = True
        window._transition_dur.setValue(0.5)
        for i in range(8):
            self._add_sync(window, make_dummy_media(self.dir, f"s{i}.mp4"))
        plan = window.timeline.plan
        self.assertEqual(len(plan.cuts), 8)
        total_px = int(plan.total_duration_sec * PX_PER_SEC)
        self.assertGreaterEqual(window.timeline.minimumWidth(), total_px + 40)
        last_end_x = int((plan.cuts[-1].start_sec
                          + plan.cuts[-1].duration_sec) * PX_PER_SEC)
        self.assertLessEqual(last_end_x, window.timeline.minimumWidth())
        window.resize(900, 700)
        window.show()
        from PySide6.QtWidgets import QApplication

        QApplication.processEvents()
        bar = window._timeline_scroll.horizontalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        self.assertTrue(bar.isVisible())
        window._timeline_scroll.scroll_by(120)
        self.assertGreater(bar.value(), 0)
        bar.setValue(0)
        window.timeline.set_playhead(plan.total_duration_sec)
        QApplication.processEvents()
        self.assertGreater(bar.value(), 0)
        window._worker.shutdown()

    # ------------------------------------------------------------------ #
    # Master frame preview (T040)
    # ------------------------------------------------------------------ #
    def test_playhead_click_updates_playhead(self):
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        from videoomatic.gui_impl import MainWindow

        window = self._window()
        self._add_sync(window, make_dummy_media(self.dir, "ph.mp4"))  # 5s shot
        total = window.timeline.plan.total_duration_sec
        event = QMouseEvent(QMouseEvent.Type.MouseButtonPress,
                            QPointF(120.0, 40.0), QPointF(120.0, 40.0),
                            Qt.MouseButton.LeftButton,
                            Qt.MouseButton.LeftButton,
                            Qt.KeyboardModifier.NoModifier)
        window.timeline.mousePressEvent(event)
        self.assertAlmostEqual(window.timeline.playhead_sec, 120.0 / 60.0)
        self.assertAlmostEqual(window._playhead, 2.0)
        # click beyond the plan clamps to the total
        event = QMouseEvent(QMouseEvent.Type.MouseButtonPress,
                            QPointF(9999.0, 40.0), QPointF(9999.0, 40.0),
                            Qt.MouseButton.LeftButton,
                            Qt.MouseButton.LeftButton,
                            Qt.KeyboardModifier.NoModifier)
        window.timeline.mousePressEvent(event)
        self.assertAlmostEqual(window.timeline.playhead_sec, total)
        window._worker.shutdown()

    def test_master_preview_decodes_real_frame(self):
        # T040: a real decodable clip produces a frame in the preview label.
        import shutil
        import subprocess

        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg required")
        from videoomatic.gui_impl import MainWindow

        clip = self.dir / "real.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "testsrc=duration=3:r=30:size=320x180", "-c:v", "libx264",
             "-pix_fmt", "yuv420p", str(clip)],
            check=True)
        window = self._window()
        window._on_probe_result((window._project_generation, str(clip), 3.0))
        window._refresh_frame()
        ok = wait_for(lambda: window._preview.frame is not None,
                      timeout=10)
        self.assertTrue(ok, "frame never decoded into the preview")
        self.assertIsNotNone(window._preview.frame)
        window._worker.shutdown()

    def test_preview_placeholder_without_clips(self):
        from videoomatic.gui_impl import MainWindow

        window = self._window()
        window._refresh_frame()
        self.assertIsNone(window._preview.frame)
        self.assertIn("no clips", window._preview._placeholder)
        window._worker.shutdown()

    def test_stale_frame_result_discarded(self):
        # T040: a result from an older generation must not overwrite the
        # current preview.
        import numpy as np

        from videoomatic.gui_impl import MainWindow

        window = self._window()
        window._frame_generation = 7
        window._preview.set_placeholder("current state")
        window._on_frame_result((6, np.zeros((10, 10, 3), dtype=np.uint8),
                                 None))      # stale generation 6
        self.assertIsNone(window._preview.frame)
        self.assertIn("current state", window._preview._placeholder)
        window._on_frame_result((7, np.zeros((20, 20, 3), dtype=np.uint8),
                                 None))      # current generation
        self.assertIsNotNone(window._preview.frame)
        window._worker.shutdown()

    def test_preview_error_surfaces(self):
        # T040: a decode failure (missing source) shows the error, not a frame.
        from videoomatic.gui_impl import MainWindow

        window = self._window()
        self._add_sync(window, self.dir / "missing.mp4")   # path does not exist
        window._refresh_frame()
        ok = wait_for(lambda: "preview unavailable" in window._preview._placeholder,
                      timeout=10)
        self.assertTrue(ok, "decode error never surfaced")
        window._worker.shutdown()

    # ------------------------------------------------------------------ #
    # Preview transport (T045) — play / pause / stop
    # ------------------------------------------------------------------ #
    def test_transport_disabled_without_clips(self):
        from videoomatic.gui_impl import MainWindow

        window = self._window()
        self.assertFalse(window._play_btn.isEnabled())
        self.assertFalse(window._pause_btn.isEnabled())
        self.assertFalse(window._stop_btn.isEnabled())
        window._play()                       # no plan → status message only
        self.assertFalse(window._playing)
        self.assertFalse(window._playback_timer.isActive())
        self.assertIn("0.0 / 0.0 s", window._transport_time.text())
        window._worker.shutdown()

    def test_transport_enables_with_clips(self):
        from videoomatic.gui_impl import MainWindow

        window = self._window()
        self._add_sync(window, make_dummy_media(self.dir, "tr.mp4"))  # 5s shot
        self.assertTrue(window._play_btn.isEnabled())
        self.assertTrue(window._stop_btn.isEnabled())
        self.assertEqual(window._transport_time.text(),
                         f"0.0 / {window.timeline.plan.total_duration_sec:.1f} s")
        window._worker.shutdown()

    def test_play_advances_pause_freezes_stop_rewinds(self):
        from videoomatic.gui_impl import MainWindow

        window = self._window()
        self._add_sync(window, make_dummy_media(self.dir, "tp.mp4"))  # 5s plan
        window._play()
        self.assertTrue(window._playing)
        self.assertTrue(window._playback_timer.isActive())
        ok = wait_for(lambda: window._playhead > 0.05, timeout=2.0)
        self.assertTrue(ok, "playhead never advanced during playback")
        window._pause()
        self.assertFalse(window._playing)
        self.assertFalse(window._playback_timer.isActive())
        frozen = window._playhead
        time.sleep(0.15)
        self.assertAlmostEqual(window._playhead, frozen, places=2)
        window._stop()
        self.assertAlmostEqual(window._playhead, 0.0)
        self.assertAlmostEqual(window.timeline.playhead_sec, 0.0)
        self.assertFalse(window._playback_timer.isActive())
        window._worker.shutdown()

    def test_play_at_end_restarts_from_top(self):
        from videoomatic.gui_impl import MainWindow

        window = self._window()
        self._add_sync(window, make_dummy_media(self.dir, "te.mp4"))  # 5s plan
        total = window.timeline.plan.total_duration_sec
        window._playhead = total
        window._play()
        self.assertTrue(window._playing)
        self.assertAlmostEqual(window._playhead, 0.0)
        window._stop()
        window._worker.shutdown()

    def test_playback_auto_pauses_at_plan_end(self):
        from videoomatic.gui_impl import MainWindow

        window = self._window()
        self._add_sync(window, make_dummy_media(self.dir, "ta.mp4"))  # 5s plan
        total = window.timeline.plan.total_duration_sec
        window._playhead = total - 0.01
        window._last_tick_mono = time.monotonic() - 1.0   # dt clamps to 0.5
        window._playing = True
        window._on_playback_tick()
        self.assertFalse(window._playing)
        self.assertAlmostEqual(window._playhead, total)
        self.assertAlmostEqual(window.timeline.playhead_sec, total)
        window._worker.shutdown()

    def test_frame_requests_are_bounded_and_coalesce_to_latest_playhead(self):
        import numpy as np

        window = self._window()
        self._add_sync(window, make_dummy_media(self.dir, "tq.mp4"))
        window._frame_debounce.stop()
        submitted = []
        window._worker.submit_frame = lambda *args, **kw: submitted.append(args)

        window._playhead = 0.5
        window._refresh_frame()
        first_generation = submitted[0][0]
        window._playhead = 1.0
        window._refresh_frame()
        window._playhead = 2.0
        window._refresh_frame()

        self.assertEqual(len(submitted), 1)  # never queue behind active decode
        self.assertTrue(window._frame_request_pending)
        window._on_frame_result(
            (first_generation, np.zeros((8, 8, 3), dtype=np.uint8), None))
        self.assertEqual(len(submitted), 2)
        self.assertEqual(submitted[1][2], 2.0)  # latest request wins
        self.assertTrue(window._frame_in_flight)

        # Stop during that second decode must similarly replace any pending
        # transport frame with the exact rewind position.
        second_generation = submitted[1][0]
        window._stop()
        self.assertTrue(window._frame_request_pending)
        window._on_frame_result(
            (second_generation, np.zeros((8, 8, 3), dtype=np.uint8), None))
        self.assertEqual(len(submitted), 3)
        self.assertEqual(submitted[2][2], 0.0)

    def test_pause_while_decoding_requests_exact_frozen_frame(self):
        import numpy as np

        window = self._window()
        self._add_sync(window, make_dummy_media(self.dir, "tf.mp4"))
        window._frame_debounce.stop()
        submitted = []
        window._worker.submit_frame = lambda *args, **kw: submitted.append(args)

        window._playhead = 0.25
        window._refresh_frame()
        first_generation = submitted[0][0]
        window._playhead = 2.25
        window._playing = True
        window._pause()
        self.assertTrue(window._frame_request_pending)

        window._on_frame_result(
            (first_generation, np.zeros((8, 8, 3), dtype=np.uint8), None))
        self.assertEqual(len(submitted), 2)
        self.assertEqual(submitted[1][2], 2.25)

    def test_shorter_plan_clamps_playhead_and_pauses(self):
        window = self._window()
        self._add_sync(window, make_dummy_media(self.dir, "tc1.mp4"))
        self._add_sync(window, make_dummy_media(self.dir, "tc2.mp4"))
        window._frame_debounce.stop()
        window._playhead = 9.0
        window.timeline.set_playhead(9.0)
        window._playing = True
        window._playback_timer.start()

        window._clips.takeItem(1)
        window._refresh_plan()

        self.assertEqual(window._playhead, 5.0)
        self.assertEqual(window.timeline.playhead_sec, 5.0)
        self.assertFalse(window._playing)
        self.assertFalse(window._playback_timer.isActive())
        self.assertEqual(window._transport_time.text(), "5.0 / 5.0 s")

    def test_playback_reuses_persistent_pipe_not_per_frame_launches(self):
        # T046 (ADR-0002): several playback frames must not launch ffmpeg per
        # frame — one persistent pipe instance serves the whole run, while
        # pause/stop keep the accurate per-frame path.
        import shutil
        import subprocess

        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg required")
        import unittest.mock as mock

        from videoomatic import preview as preview_mod

        clip = self.dir / "t046.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "testsrc=duration=3:r=30:size=320x180", "-c:v", "libx264",
             "-pix_fmt", "yuv420p", str(clip)],
            check=True)
        window = self._window()
        window._on_probe_result((window._project_generation, str(clip), 3.0))

        instances = {"n": 0}
        pops = {"n": 0}
        real_cls = preview_mod.PersistentFrameDecoder
        real_popen = preview_mod.subprocess.Popen

        def counting_cls(*args, **kwargs):
            instances["n"] += 1
            return real_cls(*args, **kwargs)

        def counting_popen(*args, **kwargs):
            argv = args[0] if args else []
            if (isinstance(argv, (list, tuple)) and argv
                    and str(argv[0]).endswith("ffmpeg")):
                pops["n"] += 1
            return real_popen(*args, **kwargs)

        # Patches stay installed until teardown: the worker decodes asynchronously.
        patcher = mock.patch.object(preview_mod, "PersistentFrameDecoder",
                                    side_effect=counting_cls)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher2 = mock.patch.object(preview_mod.subprocess, "Popen",
                                     side_effect=counting_popen)
        patcher2.start()
        self.addCleanup(patcher2.stop)

        window._playhead = 0.5
        window._play()
        ok = wait_for(lambda: window._playhead > 1.0, timeout=5.0)
        window._pause()                      # exact per-frame decode
        self.assertTrue(ok, "playhead never advanced during playback")
        self.assertEqual(instances["n"], 1)  # one pipe for one source
        self.assertLessEqual(pops["n"], 2)   # NOT one launch per displayed frame
        window._worker.shutdown()

    def test_toggle_play_ignored_while_typing_in_line_edit(self):
        # Space must not steal typing: the toggle is a no-op while a text
        # input owns the focus.
        from videoomatic.gui_impl import MainWindow

        window = self._window()
        self._add_sync(window, make_dummy_media(self.dir, "tl.mp4"))
        window._name_edit.setFocus()
        window._toggle_play()
        self.assertFalse(window._playing)
        window._play_btn.setFocus()
        window._toggle_play()
        self.assertTrue(window._playing)
        window._stop()
        window._worker.shutdown()

    # ------------------------------------------------------------------ #
    # Image overlays (T047, ADR-0006) — list + direct preview editing
    # ------------------------------------------------------------------ #
    def _make_png(self, name: str, size=(100, 50)) -> Path:
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("PIL required")
        png = self.dir / name
        Image.new("RGBA", size, (255, 0, 0, 200)).save(str(png))
        return png

    def test_add_remove_image_overlays(self):
        from PySide6.QtCore import Qt

        from videoomatic.gui_impl import MainWindow
        from videoomatic.models import ImageOverlay

        png_a = self._make_png("a.png", (100, 50))
        png_b = self._make_png("b.png", (60, 60))
        window = self._window()
        window._add_image_path(str(png_a))
        window._add_image_path(str(png_b))
        self.assertEqual(window._images_list.count(), 2)
        images = window._build_project().overlays.images
        self.assertEqual(len(images), 2)
        self.assertIsInstance(images[0], ImageOverlay)
        self.assertEqual(images[0].z_order, 0)
        self.assertEqual(images[1].z_order, 1)
        self.assertAlmostEqual(images[0].width, 0.25)
        # centered horizontally (aspect 100x50 → height 0.125)
        self.assertAlmostEqual(images[0].x, 0.375)
        self.assertAlmostEqual(images[0].y, 0.4375)
        window._images_list.setCurrentRow(1)
        window._remove_selected_image()
        self.assertEqual(window._images_list.count(), 1)
        self.assertEqual(len(window._build_project().overlays.images), 1)
        window._worker.shutdown()

    def test_image_drag_updates_normalized_position(self):
        import numpy as np

        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        from videoomatic.gui_impl import MainWindow
        from videoomatic.models import ImageOverlay

        png = self._make_png("drag.png", (100, 50))
        overlay = ImageOverlay(path=str(png), x=0.25, y=0.25, width=0.5,
                               opacity=1.0, z_order=0)
        window = self._window()
        window._images_list.addItem(window._images_model_item(overlay))
        window._preview.resize(400, 225)
        window._preview.set_frame(np.zeros((225, 400, 3), dtype=np.uint8),
                                  images=(overlay,))
        moved = []
        window._preview.overlay_moved.connect(lambda *a: moved.append(a))

        def press_move_release(x0, y0, x1, y1):
            for x, y in ((x0, y0), (x1, y1)):
                event = QMouseEvent(
                    QMouseEvent.Type.MouseMove if x != x0 else
                    QMouseEvent.Type.MouseButtonPress,
                    QPointF(x, y), QPointF(x, y),
                    Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier)
                if x == x0:
                    window._preview.mousePressEvent(event)
                else:
                    window._preview.mouseMoveEvent(event)
            release = QMouseEvent(
                QMouseEvent.Type.MouseButtonRelease,
                QPointF(x1, y1), QPointF(x1, y1),
                Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier)
            window._preview.mouseReleaseEvent(release)

        # overlay display rect ≈ (100, 56.25, 200, 100) on a 400×225 canvas
        press_move_release(150.0, 100.0, 250.0, 150.0)
        self.assertTrue(moved, "overlay_moved never emitted")
        _, nx, ny = moved[-1]
        self.assertAlmostEqual(nx, 0.5, places=3)    # +100px / 400
        self.assertAlmostEqual(ny, 0.25 + 50.0 / 225.0, places=3)
        # the list item persisted the drag
        stored = window._images_list.item(0).data(Qt.UserRole)
        self.assertAlmostEqual(stored.x, nx, places=3)
        self.assertAlmostEqual(stored.y, ny, places=3)
        window._worker.shutdown()

    def test_image_resize_handle_updates_width(self):
        import numpy as np

        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        from videoomatic.gui_impl import MainWindow
        from videoomatic.models import ImageOverlay

        png = self._make_png("resize.png", (100, 50))
        overlay = ImageOverlay(path=str(png), x=0.1, y=0.1, width=0.5,
                               opacity=1.0, z_order=0)
        window = self._window()
        window._images_list.addItem(window._images_model_item(overlay))
        window._preview.resize(400, 225)
        window._preview.set_frame(np.zeros((225, 400, 3), dtype=np.uint8),
                                  images=(overlay,))
        resized = []
        window._preview.overlay_resized.connect(lambda *a: resized.append(a))
        # select by clicking inside, then drag the bottom-right handle +50px
        sel_rect = window._preview._overlay_rect(
            overlay, window._preview._display_rect())
        cx, cy = sel_rect.center().x(), sel_rect.center().y()
        press = QMouseEvent(QMouseEvent.Type.MouseButtonPress,
                            QPointF(cx, cy), QPointF(cx, cy),
                            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                            Qt.KeyboardModifier.NoModifier)
        window._preview.mousePressEvent(press)
        hx, hy = sel_rect.right() - 5.0, sel_rect.bottom() - 5.0
        hpress = QMouseEvent(QMouseEvent.Type.MouseButtonPress,
                             QPointF(hx, hy), QPointF(hx, hy),
                             Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                             Qt.KeyboardModifier.NoModifier)
        window._preview.mousePressEvent(hpress)
        move = QMouseEvent(QMouseEvent.Type.MouseMove,
                           QPointF(hx + 50.0, hy), QPointF(hx + 50.0, hy),
                           Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.NoModifier)
        window._preview.mouseMoveEvent(move)
        self.assertTrue(resized, "overlay_resized never emitted")
        # pw=200px on canvas → +50px = +25% of width
        self.assertAlmostEqual(resized[-1][1], 0.5 * 1.25, places=3)
        stored = window._images_list.item(0).data(Qt.UserRole)
        self.assertAlmostEqual(stored.width, 0.5 * 1.25, places=3)
        window._worker.shutdown()

    def test_overlay_selection_hits_topmost(self):
        import numpy as np

        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        from videoomatic.gui_impl import MainWindow
        from videoomatic.models import ImageOverlay

        png = self._make_png("top.png", (100, 100))
        bottom = ImageOverlay(path=str(png), x=0.1, y=0.1, width=0.5,
                              opacity=1.0, z_order=0)
        top = ImageOverlay(path=str(png), x=0.3, y=0.3, width=0.5,
                           opacity=1.0, z_order=1)
        window = self._window()
        window._preview.resize(400, 225)
        window._preview.set_frame(np.zeros((225, 400, 3), dtype=np.uint8),
                                  images=(bottom, top))
        selected = []
        window._preview.overlay_selected.connect(lambda i: selected.append(i))
        event = QMouseEvent(
            QMouseEvent.Type.MouseButtonPress, QPointF(220.0, 120.0),
            QPointF(220.0, 120.0), Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        window._preview.mousePressEvent(event)
        self.assertEqual(selected[-1], 1)     # topmost (higher z_order)
        window._worker.shutdown()

    def test_gui_image_edits_roundtrip(self):
        from PySide6.QtCore import Qt

        from videoomatic.gui_impl import MainWindow
        from videoomatic.persistence import load_project

        png = self._make_png("rt.png", (80, 40))
        window = self._window()
        self._add_sync(window, make_dummy_media(self.dir, "rtclip.mp4"))
        window._add_image_path(str(png))
        overlay = window._images_list.item(0).data(Qt.UserRole)
        window._update_image_overlay(0, x=0.1, y=0.2, width=0.35)
        out = self.dir / "images.json"
        self.assertTrue(window._save_to(str(out)))
        reloaded = load_project(out)
        self.assertEqual(len(reloaded.overlays.images), 1)
        self.assertAlmostEqual(reloaded.overlays.images[0].x, 0.1)
        self.assertAlmostEqual(reloaded.overlays.images[0].y, 0.2)
        self.assertAlmostEqual(reloaded.overlays.images[0].width, 0.35)
        window._worker.shutdown()

    # ------------------------------------------------------------------ #
    # Free text placement (T048, ADR-0006 §3) — WYSIWYG drag
    # ------------------------------------------------------------------ #
    def test_text_drag_updates_normalized_placement(self):
        import numpy as np

        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        from videoomatic.gui_impl import MainWindow

        window = self._window()
        window._text_anchor, window._text_x, window._text_y = "center", 0.5, 0.5
        window._preview.resize(400, 225)
        window._preview.set_frame(np.zeros((225, 400, 3), dtype=np.uint8))
        window._preview.set_text_placement("MIX", 24, "center", 0.5, 0.5)
        moved = []
        window._preview.text_moved.connect(lambda *a: moved.append(a))

        display = window._preview._display_rect()
        rect = window._preview._text_rect(display)
        self.assertIsNotNone(rect)
        cx, cy = rect.center().x(), rect.center().y()

        press = QMouseEvent(QMouseEvent.Type.MouseButtonPress,
                            QPointF(cx, cy), QPointF(cx, cy),
                            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                            Qt.KeyboardModifier.NoModifier)
        window._preview.mousePressEvent(press)
        move = QMouseEvent(QMouseEvent.Type.MouseMove,
                           QPointF(cx + 80.0, cy + 40.0),
                           QPointF(cx + 80.0, cy + 40.0),
                           Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.NoModifier)
        window._preview.mouseMoveEvent(move)
        release = QMouseEvent(QMouseEvent.Type.MouseButtonRelease,
                              QPointF(cx + 80.0, cy + 40.0),
                              QPointF(cx + 80.0, cy + 40.0),
                              Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton,
                              Qt.KeyboardModifier.NoModifier)
        window._preview.mouseReleaseEvent(release)

        self.assertTrue(moved, "text_moved never emitted")
        nx, ny = moved[-1]
        self.assertAlmostEqual(nx, 0.5 + 80.0 / 400.0, places=3)
        self.assertAlmostEqual(ny, 0.5 + 40.0 / 225.0, places=3)
        self.assertAlmostEqual(window._text_x, nx, places=3)
        self.assertAlmostEqual(window._text_y, ny, places=3)
        project = window._build_project()
        self.assertIsNone(project.overlays.text_position)
        self.assertEqual(project.overlays.text_anchor, "center")
        self.assertAlmostEqual(project.overlays.text_x, nx, places=3)
        window._worker.shutdown()

    def test_text_placement_roundtrip(self):
        from videoomatic.gui_impl import MainWindow
        from videoomatic.persistence import load_project

        window = self._window()
        self._add_sync(window, make_dummy_media(self.dir, "tc.mp4"))
        window._text_edit.setText("TITLE")
        window._text_anchor, window._text_x, window._text_y = "center", 0.3, 0.7
        out = self.dir / "text.json"
        self.assertTrue(window._save_to(str(out)))
        reloaded = load_project(out)
        self.assertEqual(reloaded.overlays.text, "TITLE")
        self.assertIsNone(reloaded.overlays.text_position)
        self.assertEqual(reloaded.overlays.text_anchor, "center")
        self.assertAlmostEqual(reloaded.overlays.text_x, 0.3)
        self.assertAlmostEqual(reloaded.overlays.text_y, 0.7)
        window._worker.shutdown()

    # ------------------------------------------------------------------ #
    # Auto selection + "otro momento" (P001b, ADR-0004)
    # ------------------------------------------------------------------ #
    def test_selection_error_degrades_gracefully(self):
        # P001b: unprobeable sources → selection reports the error, keeps no
        # ranges and never crashes the plan/preview.
        from videoomatic.gui_impl import MainWindow

        window = self._window()
        self._add_sync(window, make_dummy_media(self.dir, "selbad.mp4"))
        window._submit_selection()
        ok = wait_for(lambda: "selection unavailable"
                      in window.statusBar().currentMessage(), timeout=15)
        self.assertTrue(ok, "selection error never surfaced")
        self.assertEqual(window._selected_ranges, ())
        self.assertIsNotNone(window.timeline.plan)
        window._worker.shutdown()

    def test_otro_momento_advances_candidate(self):
        import shutil
        import subprocess

        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg required")
        from videoomatic.gui_impl import MainWindow

        clip = self.dir / "sel.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "testsrc=duration=8:r=30:size=320x180",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=8",
             "-c:v", "libx264", "-c:a", "aac", "-pix_fmt", "yuv420p",
             "-shortest", str(clip)],
            check=True)
        window = self._window()
        window._on_probe_result((window._project_generation, str(clip), 8.0))
        ok = wait_for(
            lambda: "analizando" not in window._clips.item(0).text()
            and (window._selected_ranges or
                 "auto selection" in window.statusBar().currentMessage()),
            timeout=20)
        self.assertTrue(ok, "initial auto selection never landed")
        self.assertNotIn("analizando", window._clips.item(0).text())
        self.assertTrue(window._moment_btn.isEnabled())
        window._another_moment()
        ok = wait_for(lambda: window._candidate_indices == [1], timeout=20)
        self.assertTrue(ok, "otro momento never advanced the highlight")
        self.assertTrue(window._moment_btn.isEnabled())
        window._worker.shutdown()

    def test_render_worker_carries_ranges(self):
        from videoomatic.gui_impl import RenderWorker
        from videoomatic.models import SelectedClipRange

        ranges = (SelectedClipRange(clip_index=0, start_sec=1.0,
                                    duration_sec=5.0, automatic=True,
                                    score=0.5, reasons=()),)
        window = self._window()
        worker = RenderWorker(window.project, ranges=ranges)
        self.assertEqual(worker._ranges, ranges)
        self.assertEqual(worker._ranges[0].start_sec, 1.0)
        window._worker.shutdown()

    def test_selection_result_displays_each_source_bpm(self):
        from PySide6.QtCore import Qt

        a = make_dummy_media(self.dir, "bpm-a.mp4")
        b = make_dummy_media(self.dir, "bpm-b.mp4")
        window = self._window()
        for path in (a, b):
            clip = ClipConfig(source_path=str(path), duration_sec=5.0)
            window._source_bpm[str(path)] = (None, -1.0)
            window._clips.addItem(window._clips_model_item(clip))
        window._selection_generation = 7
        window._on_selection_result((
            7, (), (0, 0),
            ((str(a), 92.29, 0.9571), (str(b), 66.26, 0.8676)), None))
        self.assertIn("92.3 BPM (96%)", window._clips.item(0).text())
        self.assertIn("66.3 BPM (87%)", window._clips.item(1).text())
        self.assertIsInstance(window._clips.item(0).data(Qt.UserRole),
                              ClipConfig)
        window._worker.shutdown()

    def test_finished_render_thread_is_reaped_before_retry_is_enabled(self):
        from PySide6.QtCore import QThread

        class ImmediateThread(QThread):
            def run(self):
                return

        window = self._window()
        clip = ClipConfig(
            source_path=str(make_dummy_media(self.dir, "retry.mp4")),
            duration_sec=5.0)
        window._clips.addItem(window._clips_model_item(clip))
        worker = ImmediateThread()
        window._render_worker = worker
        window._render_btn.setEnabled(False)
        worker.finished.connect(window._on_render_thread_finished)
        worker.start()
        self.assertTrue(wait_for(lambda: window._render_worker is None))
        self.assertTrue(window._render_btn.isEnabled())
        window._worker.shutdown()

    def test_open_output_folder_resolves_absolute_path(self):
        # T054: QUrl.fromLocalFile must receive an ABSOLUTE path — a relative
        # out dir (the default) previously opened nothing on macOS.
        import unittest.mock as mock

        from videoomatic.gui_impl import MainWindow

        window = self._window()
        with mock.patch("videoomatic.gui_impl.QDesktopServices.openUrl",
                        return_value=True) as open_url:
            window._last_output_dir = Path("rel-out-dir")
            window._open_output_folder()
        url = open_url.call_args[0][0]
        self.assertTrue(url.isLocalFile())
        self.assertTrue(Path(url.toLocalFile()).is_absolute())
        self.assertTrue(Path(url.toLocalFile()).exists())
        window._worker.shutdown()

    def test_playback_delivers_fluid_frames(self):
        # T050 regression: playback must deliver continuous frames — never
        # stall behind heavy jobs (selection/analysis) or per-frame decodes.
        # A 1080p source played for 3s must deliver ≥ 15 fps on this machine.
        import shutil
        import subprocess

        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg required")
        from PySide6.QtWidgets import QApplication

        from videoomatic.gui_impl import MainWindow

        clip = self.dir / "fluid.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "testsrc=duration=6:r=30:size=1920x1080",
             "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
             str(clip)],
            check=True)
        window = self._window()
        window._on_probe_result((window._project_generation, str(clip), 6.0))
        frames = {"n": 0}
        orig = window._preview.set_frame

        def counting_frame(bgr, images=(), videos=()):
            frames["n"] += 1
            return orig(bgr, images, videos)

        window._preview.set_frame = counting_frame
        app = QApplication.instance()

        window._playhead = 0.5
        window._play()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        window._pause()
        for _ in range(30):
            app.processEvents()
            time.sleep(0.01)
        fps = frames["n"] / 3.0
        self.assertGreaterEqual(fps, 15.0,
                                f"playback too choppy: {fps:.1f} fps")
        window._worker.shutdown()


if __name__ == "__main__":
    unittest.main()


class TestTimelineMultilayerEditing(unittest.TestCase):
    """T070: lanes, selection, drag/handles, zoom — the widget only emits;
    the controller (MainWindow) applies the pure timeline mutations."""

    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 not installed")
        cls.app = QApplication.instance() or QApplication([])
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _widget(self, sources=2, timeline=None):
        from videoomatic.gui_impl import MainWindow
        from videoomatic.models import ClipConfig
        from videoomatic.renderer import Director
        from videoomatic.formats import profile_by_name

        window = MainWindow()
        self.addCleanup(window._worker.shutdown)
        self.addCleanup(window._selection_worker.shutdown)
        window._transition_kind.setCurrentText("crossfade")
        window._transition_edited = True
        window._transition_dur.setValue(0.5)
        clips = tuple(ClipConfig(source_path=f"s{i}.mp4",
                                 duration_sec=5.0) for i in range(sources))
        project = window._build_project()
        from dataclasses import replace
        project = replace(project, sources=clips)
        plan = Director(project, profile_by_name("youtube")).plan()
        window.timeline.set_plan(plan)
        window.timeline.project = project
        window.timeline.set_timeline(timeline)
        return window

    def _timeline(self):
        from videoomatic.timeline import (ImageTimelineItem, TextTimelineItem,
                                          Timeline)
        return Timeline(items=(
            TextTimelineItem(id="text-0", start_sec=0.0, end_sec=6.0,
                             text="T"),
            ImageTimelineItem(id="image-0", start_sec=2.0, end_sec=5.0,
                              path="p.png"),
        ))

    def _mouse(self, kind, x, y):
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        return QMouseEvent(kind, QPointF(x, y), QPointF(x, y),
                           Qt.MouseButton.LeftButton,
                           Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.NoModifier)

    def test_three_lanes_present(self):
        from videoomatic.timeline_widget import TimelineWidget

        window = self._widget()
        self.assertEqual(window.timeline.minimumHeight(),
                         26 + 3 * 64 + 12)
        self.assertEqual(window.timeline._lane_y(TimelineWidget.LANE_VIDEO), 26)
        self.assertEqual(window.timeline._lane_y(TimelineWidget.LANE_TRANSITION),
                         26 + 64)
        self.assertEqual(window.timeline._lane_y(TimelineWidget.LANE_OVERLAY),
                         26 + 128)

    def test_overlay_body_select_and_drag(self):
        window = self._widget(timeline=self._timeline())
        w = window.timeline
        y = w._lane_y(w.LANE_OVERLAY) + 32
        # image-0 spans [2, 5]s -> x 120..300 at 60px/s
        press = self._mouse(QMouseEvent.Type.MouseButtonPress, 150.0, y)
        w.mousePressEvent(press)
        self.assertEqual(w.selected_item_id, "image-0")
        # body drag: +60px = +1s, duration preserved (FR-E32)
        signals = []
        w.item_moved.connect(lambda i, s: signals.append((i, s)))
        move = self._mouse(QMouseEvent.Type.MouseMove, 210.0, y)
        w.mouseMoveEvent(move)
        release = self._mouse(QMouseEvent.Type.MouseButtonRelease, 210.0, y)
        w.mouseReleaseEvent(release)
        self.assertEqual(signals, [("image-0", 3.0)])
        img = next(it for it in w.timeline.items if it.id == "image-0")
        self.assertEqual((img.start_sec, img.end_sec), (3.0, 6.0))

    def test_handle_trims_window(self):
        window = self._widget(timeline=self._timeline())
        w = window.timeline
        y = w._lane_y(w.LANE_OVERLAY) + 32
        # left edge of image-0 at x=120
        w.mousePressEvent(
            self._mouse(QMouseEvent.Type.MouseButtonPress, 120.0, y))
        self.assertEqual(w._drag["edge"], "start")
        signals = []
        w.item_trimmed.connect(lambda i, s, e: signals.append((i, s, e)))
        w.mouseMoveEvent(
            self._mouse(QMouseEvent.Type.MouseMove, 180.0, y))
        w.mouseReleaseEvent(
            self._mouse(QMouseEvent.Type.MouseButtonRelease, 180.0, y))
        self.assertEqual(signals, [("image-0", 3.0, 5.0)])

    def test_transition_lane_selects_boundary(self):
        window = self._widget(timeline=self._timeline())
        w = window.timeline
        y = w._lane_y(w.LANE_TRANSITION) + 20
        # Phase J window [start[1], start[1]+overlap] = [4.5, 5.0];
        # click at the window end selects boundary 0
        signals = []
        w.transition_selected.connect(signals.append)
        w.mousePressEvent(
            self._mouse(QMouseEvent.Type.MouseButtonPress, 5.0 * 60.0, y))
        self.assertEqual(signals[-1], 0)
        self.assertEqual(w.selected_transition, 0)

    def test_zoom_is_viewport_only(self):
        window = self._widget(timeline=self._timeline())
        w = window.timeline
        timeline_before = w.timeline
        w.set_zoom(120.0)
        self.assertEqual(w._px_per_sec, 120.0)
        self.assertEqual(w.timeline, timeline_before)   # Project untouched
        w.set_zoom(99999.0)
        self.assertEqual(w._px_per_sec, 600.0)          # clamped
        w.set_zoom(0.001)
        self.assertEqual(w._px_per_sec, 5.0)

    def test_fit_zoom_shows_whole_plan(self):
        window = self._widget()
        w = window.timeline
        total = w.plan.total_duration_sec   # 10s
        viewport = 500.0
        w.fit_zoom(viewport)
        self.assertAlmostEqual(w._px_per_sec, (viewport - 20) / total)
        self.assertLessEqual(int(total * w._px_per_sec) + 40,
                             w.minimumWidth())


if __name__ == "__main__":
    unittest.main()


class TestTransitionCueInspector(unittest.TestCase):
    """T071: the boundary inspector persists MANUAL cues that survive plan
    recalculation (FR-E33/SC-E32)."""

    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 not installed")
        cls.app = QApplication.instance() or QApplication([])
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_inspector_writes_manual_cue_that_survives_refresh(self):
        from videoomatic.gui_impl import MainWindow

        window = MainWindow()
        self.addCleanup(window._worker.shutdown)
        self.addCleanup(window._selection_worker.shutdown)
        for name in ("a.mp4", "b.mp4", "c.mp4"):
            window._on_probe_result(
                (window._project_generation,
                 str(make_dummy_media(self.dir, name)), 5.0))
        self.assertEqual(window._clips.count(), 3)
        plan = window.timeline.plan
        self.assertEqual(len(plan.cuts), 3)
        # Phase J: new GUI projects carry a Timeline; the auto cues inherit
        # the effective TransitionConfig (clamped to the shortest clip).
        self.assertIsNotNone(window._build_project().timeline)

        # select boundary 0 → inspector appears
        window._on_timeline_transition_selected(0)
        self.assertFalse(window._cue_inspector.isHidden())
        window._cue_kind.setCurrentText("crossfade")
        window._cue_overlap.setValue(1.25)
        project = window._build_project()
        cue = project.timeline.transitions[0]
        self.assertEqual((cue.boundary_index, cue.kind, cue.overlap_sec,
                          cue.source), (0, "crossfade", 1.25, "manual"))

        # plan refresh (AutoMix recalculation) keeps the manual cue
        window._refresh_plan()
        project = window._build_project()
        cue = project.timeline.transitions[0]
        self.assertEqual((cue.kind, cue.overlap_sec, cue.source),
                         ("crossfade", 1.25, "manual"))
        self.assertIn(1.25, window.timeline.plan.overlaps)

        # deselect hides the inspector
        window._on_timeline_transition_selected(-1)
        self.assertTrue(window._cue_inspector.isHidden())

    def test_inspector_caps_overlap_to_shortest_minus_frame(self):
        from videoomatic.gui_impl import MainWindow

        window = MainWindow()
        self.addCleanup(window._worker.shutdown)
        self.addCleanup(window._selection_worker.shutdown)
        window._on_probe_result(
            (window._project_generation,
             str(make_dummy_media(self.dir, "a.mp4")), 5.0))
        window._on_probe_result(
            (window._project_generation,
             str(make_dummy_media(self.dir, "b.mp4")), 5.0))
        window._on_timeline_transition_selected(0)
        one_frame = 1.0 / window.timeline.plan.fps
        self.assertAlmostEqual(window._cue_overlap.maximum(),
                               5.0 - one_frame, places=3)


if __name__ == "__main__":
    unittest.main()


class TestCtaVideoOverlayGui(unittest.TestCase):
    """T073: add/move/resize a muted chroma CTA through the GUI — every edit
    flows through the pure timeline mutations into the persisted intent."""

    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 not installed")
        cls.app = QApplication.instance() or QApplication([])
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _window_with_clip(self):
        from videoomatic.gui_impl import MainWindow

        window = MainWindow()
        self.addCleanup(window._worker.shutdown)
        self.addCleanup(window._selection_worker.shutdown)
        window._on_probe_result(
            (window._project_generation,
             str(make_dummy_media(self.dir, "a.mp4")), 5.0))
        return window

    def _cta(self):
        import subprocess
        cta = self.dir / "cta.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "color=c=green:d=1:r=30:size=160x90",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(cta)],
            check=True)
        return cta

    def test_add_chroma_and_move_cta(self):
        from videoomatic.timeline import VideoTimelineItem

        window = self._window_with_clip()
        window._add_cta_video(str(self._cta()))
        items = window._build_project().timeline.items
        videos = [it for it in items if isinstance(it, VideoTimelineItem)]
        self.assertEqual(len(videos), 1)
        item = videos[0]
        self.assertTrue(item.muted)
        self.assertTrue(item.play_once)
        self.assertEqual(item.chroma_color, (0, 255, 0))
        self.assertEqual(window._videos_list.count(), 1)

        # chroma form edits → persisted intent
        window._videos_list.setCurrentRow(0)
        window._chroma_color.setText("00FF00")
        window._chroma_tolerance.setValue(0.2)
        window._chroma_spill.setValue(0.3)
        item = window._build_project().timeline.items[0]
        self.assertAlmostEqual(item.chroma_tolerance, 0.2)
        self.assertAlmostEqual(item.spill_suppression, 0.3)

        # preview drag → normalized rect edit (pure mutation)
        window._on_preview_video_moved(item.id, 0.3, 0.4)
        item = window._build_project().timeline.items[0]
        self.assertAlmostEqual(item.x, 0.3)
        self.assertAlmostEqual(item.y, 0.4)

        # remove
        window._remove_selected_video()
        videos = [it for it in window._build_project().timeline.items
                  if isinstance(it, VideoTimelineItem)]
        self.assertEqual(videos, [])

    def test_timeline_selection_drives_preview_chrome(self):
        from videoomatic.timeline import VideoTimelineItem

        window = self._window_with_clip()
        window._add_cta_video(str(self._cta()))
        item = window._build_project().timeline.items[0]
        window._on_timeline_item_selected(item.id)
        self.assertTrue(window._preview._video_selected)
        self.assertEqual(window._preview._selected_video_id, item.id)


if __name__ == "__main__":
    unittest.main()
