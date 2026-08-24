"""CLI validation regressions for project assets."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from videoomatic.cli import EXIT_OK, EXIT_VALIDATION, _build_parser, _cmd_plan, _cmd_validate
from videoomatic.models import (
    ClipConfig,
    ImageOverlay,
    OverlayConfig,
    Project,
    TransitionConfig,
    VoiceOverConfig,
    AudioAnalysis,
)
from videoomatic.persistence import save_project


class TestValidateImageOverlays(unittest.TestCase):
    def test_missing_second_image_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.mp4"
            first = root / "first.png"
            source.touch()
            first.touch()
            project = Project(
                name="assets",
                sources=(ClipConfig(str(source), 1.0),),
                transition=TransitionConfig("cut", 0.0),
                overlays=OverlayConfig(images=(
                    ImageOverlay(str(first)),
                    ImageOverlay(str(root / "missing-second.png")),
                )),
                voice_over=VoiceOverConfig(),
            )
            project_path = root / "project.json"
            save_project(project, project_path)
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                result = _cmd_validate(SimpleNamespace(
                    project_json=str(project_path), no_probe=True
                ))
            self.assertEqual(result, EXIT_VALIDATION)
            self.assertIn("missing-second.png", output.getvalue())


class TestNTrackPlanCommand(unittest.TestCase):
    def test_parser_no_longer_exposes_bgm_audio_override(self):
        with self.assertRaises(SystemExit):
            _build_parser().parse_args(["plan", "project.json", "--audio", "x.wav"])

    def test_plan_analyzes_all_sources_and_reports_phase_status(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = Project(
                name="automix",
                sources=(ClipConfig(str(root / "a.mp4"), 4.0),
                         ClipConfig(str(root / "b.mp4"), 4.0)),
                transition=TransitionConfig("crossfade", 1.0),
                overlays=OverlayConfig(), voice_over=VoiceOverConfig(),
                sync_to_bpm=True,
            )
            path = root / "project.json"
            save_project(project, path)

            def analysis(bpm):
                return AudioAnalysis(
                    duration_sec=8.0, sample_rate=22050, bpm=bpm,
                    tempo_confidence=0.99,
                    beats_sec=tuple(i * 60.0 / bpm for i in range(16)),
                    backend="fixture")

            out = io.StringIO()
            with (patch("videoomatic.analysis.analyze_sources",
                        return_value=(analysis(128.0), analysis(124.0))) as analyze,
                  patch("videoomatic.audio.phase_lock_backend_available",
                        return_value=True)):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    result = _cmd_plan(SimpleNamespace(
                        project_json=str(path), cache_dir=str(root / "cache")))
            self.assertEqual(result, EXIT_OK)
            analyze.assert_called_once()
            self.assertIn("transition 1: phase locked", out.getvalue())


if __name__ == "__main__":
    unittest.main()
