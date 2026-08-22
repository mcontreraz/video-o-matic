"""CLI validation regressions for project assets."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from videoomatic.cli import EXIT_VALIDATION, _cmd_validate
from videoomatic.models import (
    ClipConfig,
    ImageOverlay,
    OverlayConfig,
    Project,
    TransitionConfig,
    VoiceOverConfig,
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


if __name__ == "__main__":
    unittest.main()
