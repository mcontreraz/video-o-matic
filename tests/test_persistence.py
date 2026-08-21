"""Tests for videoomatic.persistence — atomic writes + tolerant project loading."""

import os
import tempfile
import unittest

from videoomatic.models import ClipConfig, OverlayConfig, Project, TransitionConfig, VoiceOverConfig
from videoomatic.persistence import (
    atomic_write,
    load_project,
    load_settings,
    project_from_dict,
    read_json,
    save_project,
)


class TestAtomicWrite(unittest.TestCase):
    def test_roundtrip_and_no_tmp_left(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "store.json")
            atomic_write(path, {"a": 1})
            self.assertTrue(os.path.isfile(path))
            self.assertFalse(os.path.isfile(path + ".tmp"))
            self.assertEqual(load_settings(path)["a"], 1)


class TestProjectPersistence(unittest.TestCase):
    def test_save_load_roundtrip(self):
        project = Project(
            name="mix",
            sources=[ClipConfig(source_path="s.mp4", duration_sec=5.0)],
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(),
            voice_over=VoiceOverConfig(),
            sync_to_bpm=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "project.json")
            save_project(project, path)
            loaded = load_project(path)
            self.assertEqual(loaded.name, "mix")
            self.assertEqual(loaded.sources[0].duration_sec, 5.0)
            self.assertIsInstance(loaded.sources, tuple)
            self.assertEqual(loaded.transition.kind, "cut")
            self.assertTrue(loaded.sync_to_bpm)
            self.assertEqual(loaded.version, 1)

    def test_loading_tolerates_missing_optional_fields(self):
        data = {"name": "lean", "sources": [{"source_path": "s.mp4", "duration_sec": 3.0}]}
        project = project_from_dict(data)
        self.assertEqual(project.name, "lean")
        self.assertEqual(project.transition.kind, "crossfade")  # default
        self.assertFalse(project.sync_to_bpm)                  # default
        self.assertIsNone(project.background_music)

    def test_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            load_project("/nonexistent/project.json")

    def test_corrupt_json_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bad.json")
            with open(path, "w") as f:
                f.write("{not json")
            self.assertIsNone(read_json(path))


if __name__ == "__main__":
    unittest.main()
