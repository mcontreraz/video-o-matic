"""Tests for the PySide6 GUI shell (Phase I-1, T040).

Covers: import-safety without Qt, offscreen launch, clip add/remove/reorder,
project build + atomic save/load round-trip, and that the timeline preview
paints the REAL plan (Director.plan) — sequence preview, not sample data.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# Qt must never see a display; the offscreen platform is set before import.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def make_dummy_media(dir_path: Path, name: str) -> Path:
    """A tiny file that probes as None (duration defaults to 5.0s)."""
    path = dir_path / name
    path.write_bytes(b"dummy-media")
    return path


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

    def _window(self):
        from videoomatic.gui_impl import MainWindow
        from videoomatic.models import Project

        return MainWindow(project=Project(name="t"))

    def test_offscreen_smoke_launch(self):
        # `python -m videoomatic gui` must start and quit cleanly headless.
        env = dict(os.environ, VIDEOOMATIC_GUI_SMOKE="1")
        proc = subprocess.run(
            [sys.executable, "-m", "videoomatic", "gui"],
            capture_output=True, text=True, env=env, timeout=60,
            cwd=Path(__file__).resolve().parent.parent)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_empty_project_plan_preview(self):
        from videoomatic.gui_impl import MainWindow

        window = MainWindow(project=None)   # default untitled project
        self.assertIsNotNone(window.timeline.plan)
        self.assertEqual(window.timeline.plan.total_duration_sec, 0.0)
        # Painting must not crash on the empty plan.
        from PySide6.QtGui import QPixmap

        pixmap = QPixmap(400, 200)
        window.timeline.render(pixmap)
        self.assertFalse(pixmap.isNull())

    def test_add_remove_reorder_clips(self):
        from videoomatic.gui_impl import MainWindow

        a = make_dummy_media(self.dir, "a.mp4")
        b = make_dummy_media(self.dir, "b.mp4")
        c = make_dummy_media(self.dir, "c.mp4")
        window = MainWindow()
        for path in (a, b, c):
            window._add_clip_path(str(path))
        self.assertEqual(window._clips.count(), 3)
        self.assertAlmostEqual(window._build_project().total_duration_sec(),
                               15.0)      # 3 × 5.0s default (unprobeable)

        # reorder: move row 2 up → [a, c, b]
        from PySide6.QtCore import Qt

        window._clips.setCurrentRow(2)
        window._move_selected(-1)
        order = [window._clips.item(i).data(Qt.UserRole).source_path
                 for i in range(window._clips.count())]
        self.assertEqual(order, [str(a), str(c), str(b)])

        # remove selected
        window._clips.setCurrentRow(1)
        window._remove_selected()
        self.assertEqual(window._clips.count(), 2)

    def test_project_roundtrip_via_ui(self):
        from videoomatic.gui_impl import MainWindow

        a = make_dummy_media(self.dir, "clipA.mp4")
        b = make_dummy_media(self.dir, "clipB.mp4")
        window = MainWindow()
        window._add_clip_path(str(a))
        window._add_clip_path(str(b))
        window._name_edit.setText("roundtrip")
        window._transition_kind.setCurrentIndex(1)      # crossfade
        window._transition_dur.setValue(1.0)
        window._fade_in.setValue(0.5)
        window._fade_out.setValue(1.0)

        path = self.dir / "project.json"
        window._save_to(str(path))
        self.assertTrue(path.exists())

        window2 = MainWindow()
        window2._load_from(str(path))
        self.assertEqual(window2.project.name, "roundtrip")
        self.assertEqual(len(window2.project.sources), 2)
        self.assertEqual(window2.project.sources[0].source_path, str(a))
        self.assertEqual(window2.project.transition.kind, "crossfade")
        self.assertEqual(window2.project.transition.duration_sec, 1.0)
        self.assertEqual(window2.project.fade_in_sec, 0.5)
        self.assertEqual(window2.project.fade_out_sec, 1.0)
        # UI controls synced back
        self.assertEqual(window2._name_edit.text(), "roundtrip")
        self.assertEqual(window2._clips.count(), 2)
        # Plan preview reflects the loaded project.
        self.assertAlmostEqual(window2.timeline.plan.total_duration_sec, 10.0)

    def test_timeline_uses_real_plan_not_sample(self):
        from videoomatic.gui_impl import MainWindow

        a = make_dummy_media(self.dir, "p1.mp4")
        b = make_dummy_media(self.dir, "p2.mp4")
        window = MainWindow()
        window._add_clip_path(str(a))
        window._add_clip_path(str(b))
        plan = window.timeline.plan
        self.assertEqual(len(plan.cuts), 2)
        self.assertEqual(plan.cuts[0].start_sec, 0.0)
        self.assertEqual(plan.cuts[1].start_sec, 5.0)   # real cumulative cut
        self.assertAlmostEqual(plan.total_duration_sec, 10.0)


if __name__ == "__main__":
    unittest.main()
