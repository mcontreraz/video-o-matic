"""Tests for videoomatic.persistence — atomic writes + tolerant project loading."""

import os
import tempfile
import unittest

from videoomatic.models import (
    ClipAnalysis,
    ClipConfig,
    ClipRegion,
    OverlayConfig,
    Project,
    SelectedClipRange,
    TransitionConfig,
    VoiceOverConfig,
)
from videoomatic.persistence import (
    atomic_write,
    clip_analysis_from_dict,
    clip_analysis_to_dict,
    load_project,
    load_settings,
    project_from_dict,
    read_json,
    save_project,
    selected_clip_range_from_dict,
    selected_clip_range_to_dict,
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
            self.assertEqual(loaded.fade_in_sec, 0.0)   # default when absent
            self.assertEqual(loaded.fade_out_sec, 0.0)
            self.assertEqual(loaded.version, 2)  # SCHEMA_VERSION after PR #1

    def test_global_fades_roundtrip(self):
        project = Project(
            name="fades",
            sources=[ClipConfig(source_path="s.mp4", duration_sec=5.0)],
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(),
            voice_over=VoiceOverConfig(),
            fade_in_sec=1.25,
            fade_out_sec=0.75,
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "project.json")
            save_project(project, path)
            loaded = load_project(path)
            self.assertEqual(loaded.fade_in_sec, 1.25)
            self.assertEqual(loaded.fade_out_sec, 0.75)

    def test_loading_tolerates_missing_fades(self):
        data = {"name": "lean", "sources": [{"source_path": "s.mp4", "duration_sec": 3.0}]}
        project = project_from_dict(data)
        self.assertEqual(project.fade_in_sec, 0.0)
        self.assertEqual(project.fade_out_sec, 0.0)

    def test_non_finite_fades_load_but_fail_validation(self):
        # PR #11 P1: NaN/±inf sobreviven la carga tolerante (JSON de Python los
        # acepta), así que validate() — no el loader — debe rechazarlos.
        import math

        from videoomatic.models import ValidationError

        for bad in (float("nan"), float("inf"), float("-inf")):
            data = {
                "name": "nan",
                "sources": [{"source_path": "s.mp4", "duration_sec": 3.0}],
                "fade_in_sec": bad,
            }
            project = project_from_dict(data)
            self.assertFalse(math.isfinite(project.fade_in_sec))
            with self.assertRaises(ValidationError):
                project.validate()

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


class TestSelectionModePersistence(unittest.TestCase):
    """T001 (ADR-0004): selection_mode roundtrip + v1 migration."""

    def _project(self, **clip_overrides):
        clip = dict(source_path="s.mp4", duration_sec=3.0)
        clip.update(clip_overrides)
        return Project(
            name="sel",
            sources=[ClipConfig(**clip)],
            transition=TransitionConfig(),
            overlays=OverlayConfig(),
            voice_over=VoiceOverConfig(),
        )

    def test_selection_mode_roundtrip(self):
        project = self._project(selection_mode="fixed")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p.json")
            save_project(project, path)
            loaded = load_project(path)
            self.assertEqual(loaded.sources[0].selection_mode, "fixed")

    def test_new_projects_serialize_auto(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p.json")
            save_project(self._project(), path)  # default selection_mode="auto"
            loaded = load_project(path)
            self.assertEqual(loaded.sources[0].selection_mode, "auto")

    def test_v1_project_without_selection_mode_migrates_to_fixed(self):
        # v1 JSON has no selection_mode key → must load as "fixed" (exact offsets)
        data = {"name": "v1", "sources": [{"source_path": "s.mp4", "duration_sec": 3.0}]}
        project = project_from_dict(data)
        self.assertEqual(project.sources[0].selection_mode, "fixed")
        self.assertEqual(project.sources[0].start_offset_sec, 0.0)
        self.assertEqual(project.version, 1)  # declared version preserved

    def test_current_schema_without_selection_mode_defaults_auto(self):
        # PR #1: a current-schema project missing the field is NOT legacy
        data = {"version": 2, "name": "cur",
                "sources": [{"source_path": "s.mp4", "duration_sec": 3.0}]}
        project = project_from_dict(data)
        self.assertEqual(project.sources[0].selection_mode, "auto")
        self.assertEqual(project.version, 2)

    def test_explicit_selection_mode_wins_over_migration(self):
        legacy = {"version": 1, "name": "l",
                  "sources": [{"source_path": "s.mp4", "duration_sec": 3.0,
                               "selection_mode": "auto"}]}
        self.assertEqual(project_from_dict(legacy).sources[0].selection_mode, "auto")
        current = {"version": 2, "name": "c",
                   "sources": [{"source_path": "s.mp4", "duration_sec": 3.0,
                                "selection_mode": "fixed"}]}
        self.assertEqual(project_from_dict(current).sources[0].selection_mode, "fixed")


class TestClipAnalysisPersistence(unittest.TestCase):
    """T001 (ADR-0004): analysis/selection serializers roundtrip."""

    def _analysis(self):
        return ClipAnalysis(
            source_fingerprint="fp-abc123",
            analyzer_version="clip-1",
            duration_sec=10.0,
            audible_start_sec=1.0,
            audible_end_sec=9.0,
            visual_start_sec=0.5,
            visual_end_sec=9.5,
            scene_boundaries_sec=(2.0, 4.0, 6.0),
            motion_envelope=(0.1, 0.2, 0.3),
            sharpness_envelope=(0.9, 0.8),
            luminance_envelope=(0.5, 0.6),
            audio_energy_envelope=(0.0, 0.7),
            regions=(
                ClipRegion(start_sec=2.0, end_sec=7.0, visual_score=0.8,
                           audio_score=0.6, stability_score=0.7, confidence=0.9,
                           reasons=("motion",)),
            ),
            warnings=("decode hiccup",),
        )

    def test_clip_analysis_roundtrip(self):
        analysis = self._analysis()
        loaded = clip_analysis_from_dict(clip_analysis_to_dict(analysis))
        self.assertEqual(loaded.source_fingerprint, "fp-abc123")
        self.assertEqual(loaded.scene_boundaries_sec, (2.0, 4.0, 6.0))
        self.assertEqual(len(loaded.regions), 1)
        region = loaded.regions[0]
        self.assertAlmostEqual(region.duration_sec, 5.0)
        self.assertEqual(region.reasons, ("motion",))
        self.assertEqual(loaded.warnings, ("decode hiccup",))

    def test_selected_clip_range_roundtrip(self):
        rng = SelectedClipRange(
            clip_index=2, start_sec=1.5, duration_sec=5.0, automatic=True,
            candidate_index=3, score=0.92, reasons=("best-motion",),
        )
        loaded = selected_clip_range_from_dict(selected_clip_range_to_dict(rng))
        self.assertEqual(loaded.clip_index, 2)
        self.assertEqual(loaded.start_sec, 1.5)
        self.assertEqual(loaded.duration_sec, 5.0)
        self.assertTrue(loaded.automatic)
        self.assertEqual(loaded.candidate_index, 3)
        self.assertAlmostEqual(loaded.score, 0.92)
        self.assertEqual(loaded.reasons, ("best-motion",))


if __name__ == "__main__":
    unittest.main()
