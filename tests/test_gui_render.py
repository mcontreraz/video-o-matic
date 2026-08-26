"""T041/T044 — GUI render wiring + product acceptance (SC-E27).

Covers, on real ffmpeg media (offscreen Qt):
- the "Automix & Render" button enables once clips are added
- RenderWorker renders the N-track automix off the Qt thread: both MP4s are
  produced (h264+AAC), progress reaches 100 and the result is surfaced
- cancellation leaves no partial files
- render failure (missing source) surfaces in the status bar, no crash
- smoke launch: `python -m videoomatic gui` exits cleanly headless
"""

import os
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402


def wait_for(condition, timeout=10.0):
    import time

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    deadline = time.time() + timeout
    while time.time() < deadline:
        if app is not None:
            app.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    if app is not None:
        app.processEvents()
    return condition()


def make_click_clip(path: Path, bpm: float, duration: float = 2.0,
                    color: str = "red"):
    """Video with a metronomic click audio track at `bpm` (decodable)."""
    import wave

    sr = 22050
    beat = 60.0 / bpm
    t = np.arange(int(sr * duration)) / sr
    y = np.zeros_like(t)
    click_len = int(0.02 * sr)
    click = np.exp(-np.arange(click_len) / (0.005 * sr)) * 0.8
    pos = 0.0
    while pos < duration:
        s = int(pos * sr)
        end = min(s + click_len, len(y))
        y[s:end] += click[:end - s]
        pos += beat
    wav = path.with_suffix(".wav")
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((y * 32767).astype(np.int16).tobytes())
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i", f"color=c={color}:d={duration}:r=30:size=320x180",
         "-i", str(wav), "-shortest", "-c:v", "libx264", "-c:a", "aac",
         "-pix_fmt", "yuv420p", str(path)], check=True)


class TestGuiRenderWiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            raise unittest.SkipTest("ffmpeg/ffprobe required")
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 not installed")
        try:
            from videoomatic.analysis import backend_signature
        except ImportError:  # pragma: no cover
            raise unittest.SkipTest("analysis unavailable")
        if backend_signature()[0] == "none":
            raise unittest.SkipTest("no BPM backend")
        cls.app = QApplication.instance() or QApplication([])
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.c124 = cls.dir / "c124.mp4"
        cls.c128 = cls.dir / "c128.mp4"
        make_click_clip(cls.c124, 124.0, color="red")
        make_click_clip(cls.c128, 128.0, color="blue")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _window(self):
        from videoomatic.gui_impl import MainWindow

        window = MainWindow()
        self.addCleanup(window._worker.shutdown)
        self.addCleanup(window._selection_worker.shutdown)
        return window

    def test_render_button_enables_with_clips(self):
        from videoomatic.gui_impl import MainWindow

        window = self._window()
        self.assertFalse(window._render_btn.isEnabled())
        window._on_probe_result(
            (window._project_generation, str(self.c124), 2.0))
        self.assertTrue(window._render_btn.isEnabled())
        window._worker.shutdown()

    def test_render_worker_produces_single_16_9_mp4(self):
        # T044/T053 product acceptance: ingesta → Automix & Render → ONE 16:9
        # MP4 (the tiktok 9:16 output was removed per product request).
        from videoomatic.gui_impl import RenderWorker

        proj = _project(self.c124, self.c128)
        out = self.dir / "gui-out"
        worker = RenderWorker(proj, out_dir=str(out))
        progress = []
        worker.progress.connect(lambda v: progress.append(v))
        result_holder = {}
        worker.finished_ok.connect(lambda r: result_holder.setdefault("r", r))
        worker.failed.connect(lambda e: result_holder.setdefault("e", e))
        worker.start()
        # Full 1080p render with N-track retiming takes ~65s on a fast host;
        # allow generous headroom for slower CI runners.
        ok = wait_for(lambda: "r" in result_holder or "e" in result_holder,
                      timeout=180)
        worker.wait()
        self.assertTrue(ok, f"render never finished: {result_holder}")
        self.assertNotIn("e", result_holder)
        result = result_holder["r"]
        self.assertEqual(len(result.outputs), 1)          # single 16:9
        for mp4 in result.outputs:
            self.assertGreater(Path(mp4).stat().st_size, 0)
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries",
                 "stream=codec_type,codec_name", "-of", "csv=p=0", mp4],
                capture_output=True, text=True)
            self.assertIn("h264", probe.stdout)
            self.assertIn("aac", probe.stdout)
        dims = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=width,height", "-of", "csv=p=0", result.outputs[0]],
            capture_output=True, text=True)
        self.assertIn("1920", dims.stdout)
        self.assertIn("1080", dims.stdout)
        self.assertTrue(progress)
        self.assertAlmostEqual(progress[-1], 100.0, delta=0.5)

    def test_render_worker_output_cadence_follows_source(self):
        # T056: a 24fps source renders a 24fps output — uniform cadence, no
        # 3:2 pulldown judder (the user's "frizeos").
        from videoomatic.gui_impl import RenderWorker
        from videoomatic.models import (ClipConfig, OverlayConfig, Project,
                                        TransitionConfig, VoiceOverConfig)

        src = self.dir / "cadence24.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "testsrc=duration=3:r=24:size=320x180",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
             "-c:v", "libx264", "-c:a", "aac", "-shortest", str(src)],
            check=True)
        proj = Project(name="cadence", sources=[
            ClipConfig(source_path=str(src), duration_sec=3.0)],
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(), voice_over=VoiceOverConfig())
        out = self.dir / "cadence-out"
        worker = RenderWorker(proj, out_dir=str(out), smooth=False)
        holder = {}
        worker.finished_ok.connect(lambda r: holder.setdefault("r", r))
        worker.failed.connect(lambda e: holder.setdefault("e", e))
        worker.start()
        ok = wait_for(lambda: "r" in holder or "e" in holder, timeout=120)
        worker.wait()
        self.assertTrue(ok, holder)
        self.assertNotIn("e", holder)
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=r_frame_rate", "-of", "csv=p=0",
             holder["r"].outputs[0]], capture_output=True, text=True)
        self.assertIn("24", probe.stdout)   # uniform 24fps output

    def test_render_worker_smooth_motion_interpolates_to_60fps(self):
        # T057: smooth motion interpolates a 24fps source to a 60fps output.
        from videoomatic.gui_impl import RenderWorker
        from videoomatic.models import (ClipConfig, OverlayConfig, Project,
                                        TransitionConfig, VoiceOverConfig)

        src = self.dir / "smooth24.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "testsrc=duration=2:r=24:size=320x180",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
             "-c:v", "libx264", "-c:a", "aac", "-shortest", str(src)],
            check=True)
        proj = Project(name="smooth", sources=[
            ClipConfig(source_path=str(src), duration_sec=2.0)],
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(), voice_over=VoiceOverConfig())
        out = self.dir / "smooth-out"
        worker = RenderWorker(proj, out_dir=str(out), smooth=True)
        holder = {}
        worker.finished_ok.connect(lambda r: holder.setdefault("r", r))
        worker.failed.connect(lambda e: holder.setdefault("e", e))
        worker.start()
        ok = wait_for(lambda: "r" in holder or "e" in holder, timeout=120)
        worker.wait()
        self.assertTrue(ok, holder)
        self.assertNotIn("e", holder)
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=r_frame_rate", "-of", "csv=p=0",
             holder["r"].outputs[0]], capture_output=True, text=True)
        self.assertIn("60", probe.stdout)   # interpolated to 60fps

    def test_render_worker_cancellation_leaves_nothing(self):
        from videoomatic.gui_impl import RenderWorker

        proj = _project(self.c124, self.c128)
        out = self.dir / "gui-cancel"
        worker = RenderWorker(proj, out_dir=str(out))
        worker.cancel()          # cancel before the first frame
        cancelled = []
        worker.cancelled.connect(lambda: cancelled.append(True))
        worker.start()
        ok = wait_for(lambda: cancelled, timeout=30)
        worker.wait()
        self.assertTrue(ok)
        self.assertEqual(list(out.glob("*.mp4")), [])
        self.assertEqual(list(out.glob("*.tmp")), [])

    def test_render_worker_failure_surfaces(self):
        from videoomatic.gui_impl import RenderWorker

        missing = self.dir / "missing.mp4"
        proj = _project(self.c124, missing)
        out = self.dir / "gui-fail"
        worker = RenderWorker(proj, out_dir=str(out))
        errors = []
        worker.failed.connect(lambda e: errors.append(e))
        worker.start()
        ok = wait_for(lambda: errors, timeout=60)
        worker.wait()
        self.assertTrue(ok, "failure never surfaced")
        self.assertTrue(errors[0])

    def test_main_window_render_button_starts_worker(self):
        # Wiring: clicking the button runs a RenderWorker that resets the UI.
        from videoomatic.gui_impl import MainWindow

        window = self._window()
        window._on_probe_result(
            (window._project_generation, str(self.c124), 2.0))
        window._on_probe_result(
            (window._project_generation, str(self.c128), 2.0))
        window.project = _project(self.c124, self.c128)
        window._render_btn.click()
        ok = wait_for(
            lambda: "render ok" in window.statusBar().currentMessage()
            or "render failed" in window.statusBar().currentMessage(),
            timeout=180)
        self.assertTrue(ok,
                        f"render status never settled: "
                        f"{window.statusBar().currentMessage()}")
        self.assertIn("render ok", window.statusBar().currentMessage())
        window._worker.shutdown()

    def test_legacy_bgm_project_rejected_with_clear_message(self):
        # T038a (ADR-0008): a project carrying `background_music` is rejected
        # with an explicit MigrationError message, never silently re-used.
        from unittest.mock import patch

        from videoomatic.gui_impl import MainWindow

        legacy = self.dir / "legacy.json"
        legacy.write_text(json.dumps({
            "version": 2,
            "name": "legacy",
            "sources": [{"source_path": str(self.c124),
                         "duration_sec": 2.0}],
            "background_music": "bgm.wav",
        }))
        window = self._window()
        with patch("videoomatic.gui_impl.QMessageBox.warning") as warn:
            ok = window._load_from(str(legacy))
        self.assertFalse(ok)
        self.assertTrue(warn.called)
        message = warn.call_args[0][2]
        self.assertIn("background_music", message)
        self.assertIn("ADR-0008", message)
        window._worker.shutdown()


def _project(*clips):
    from videoomatic.models import (
        ClipConfig, OverlayConfig, Project, TransitionConfig, VoiceOverConfig,
    )

    return Project(
        name="gui-e2e",
        sources=[ClipConfig(source_path=str(p), duration_sec=2.0)
                 for p in clips],
        transition=TransitionConfig(kind="crossfade", duration_sec=0.5),
        overlays=OverlayConfig(),
        voice_over=VoiceOverConfig(),
    )


class TestGuiSmokeLaunch(unittest.TestCase):
    """T041: `python -m videoomatic gui` launches headless and exits cleanly."""

    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            raise unittest.SkipTest("PySide6 not installed")
        cls.app = QApplication.instance() or QApplication([])

    def test_offscreen_smoke_launch(self):
        env = dict(os.environ, VIDEOOMATIC_GUI_SMOKE="1")
        proc = subprocess.run(
            [sys.executable, "-m", "videoomatic", "gui"],
            capture_output=True, text=True, env=env, timeout=60,
            cwd=Path(__file__).resolve().parent.parent)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)


if __name__ == "__main__":
    unittest.main()
