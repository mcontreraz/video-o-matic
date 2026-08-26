"""Tests for videoomatic.persistence — atomic writes + tolerant project loading."""

import json
import os
import tempfile
import unittest

from pathlib import Path

from videoomatic.models import (
    ClipAnalysis,
    ClipConfig,
    ClipRegion,
    ImageOverlay,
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
    image_overlay_from_dict,
    load_project,
    load_settings,
    project_from_dict,
    project_to_dict,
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
            self.assertEqual(loaded.version, 3)  # SCHEMA_VERSION v3 (ADR-0008)

    def test_wipe_direction_roundtrip(self):
        # P002 (T011): wipe_direction persists and defaults on legacy files.
        project = Project(
            name="wipe",
            sources=[ClipConfig(source_path="s.mp4", duration_sec=5.0)],
            transition=TransitionConfig(kind="wipe", duration_sec=0.5,
                                        wipe_direction="bottom-top"),
            overlays=OverlayConfig(),
            voice_over=VoiceOverConfig(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "project.json")
            save_project(project, path)
            loaded = load_project(path)
            self.assertEqual(loaded.transition.kind, "wipe")
            self.assertEqual(loaded.transition.wipe_direction, "bottom-top")

    def test_wipe_direction_defaults_on_legacy_json(self):
        # A legacy file without wipe_direction loads as "left-right".
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.json"
            path.write_text(json.dumps({
                "version": 2,
                "name": "legacy",
                "sources": [{"source_path": "s.mp4", "duration_sec": 5.0}],
                "transition": {"kind": "wipe", "duration_sec": 0.5},
            }))
            loaded = load_project(path)
            self.assertEqual(loaded.transition.wipe_direction, "left-right")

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
        # ADR-0008: background_music was removed from the schema (T024a).
        self.assertFalse(hasattr(project, "background_music"))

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
        data = {"version": 3, "name": "cur",
                "sources": [{"source_path": "s.mp4", "duration_sec": 3.0}]}
        project = project_from_dict(data)
        self.assertEqual(project.sources[0].selection_mode, "auto")
        self.assertEqual(project.version, 3)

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


class TestImageOverlayPersistence(unittest.TestCase):
    """ADR-0006 (T015): images round-trip + legacy logo_* migration (SC-E26)."""

    def test_images_roundtrip(self):
        project = Project(
            name="overlays",
            sources=[ClipConfig(source_path="s.mp4", duration_sec=5.0)],
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(images=[
                ImageOverlay(path="logo.png", x=0.1, y=0.2, width=0.3,
                             opacity=0.5, start_sec=1.0, end_sec=4.0, z_order=2),
                ImageOverlay(path="watermark.png", z_order=0),
            ]),
            voice_over=VoiceOverConfig(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "project.json")
            save_project(project, path)
            loaded = load_project(path)
        images = loaded.overlays.images
        self.assertEqual(len(images), 2)
        self.assertEqual(images[0].path, "logo.png")
        self.assertAlmostEqual(images[0].x, 0.1)
        self.assertAlmostEqual(images[0].opacity, 0.5)
        self.assertEqual(images[0].z_order, 2)
        self.assertEqual(images[0].start_sec, 1.0)
        self.assertEqual(images[0].end_sec, 4.0)
        self.assertEqual(images[1].path, "watermark.png")
        self.assertEqual(images[1].z_order, 0)

    def test_loading_tolerates_missing_images(self):
        data = {"name": "lean", "sources": [{"source_path": "s.mp4", "duration_sec": 3.0}]}
        loaded = project_from_dict(data)
        self.assertEqual(loaded.overlays.images, ())
        self.assertIsNone(loaded.overlays.logo_path)

    def test_text_position_migrates_to_free_placement(self):
        # T048 (ADR-0006 §3): a legacy preset loads as the equivalent free
        # placement (anchor + normalized x/y) with the master margin embedded.
        data = {
            "name": "legacy-text",
            "sources": [],
            "overlays": {"text": "TITLE", "text_position": "bottom-center"},
        }
        loaded = project_from_dict(data)
        self.assertIsNone(loaded.overlays.text_position)
        self.assertEqual(loaded.overlays.text_anchor, "bottom-center")
        self.assertAlmostEqual(loaded.overlays.text_x, 0.5)
        self.assertAlmostEqual(loaded.overlays.text_y, 1.0 - 54 / 1080.0)

    def test_free_text_placement_roundtrip(self):
        # T048: saves are canonical (text_position None) and survive a reload.
        project = Project(
            name="free-text",
            sources=[ClipConfig(source_path="s.mp4", duration_sec=5.0)],
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(text="TITLE", text_position=None,
                                   text_anchor="center",
                                   text_x=0.3, text_y=0.7),
            voice_over=VoiceOverConfig(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "project.json")
            save_project(project, path)
            loaded = load_project(path)
        self.assertEqual(loaded.overlays.text, "TITLE")
        self.assertIsNone(loaded.overlays.text_position)
        self.assertEqual(loaded.overlays.text_anchor, "center")
        self.assertAlmostEqual(loaded.overlays.text_x, 0.3)
        self.assertAlmostEqual(loaded.overlays.text_y, 0.7)

    def test_explicit_empty_images_wins_over_legacy_mirror(self):
        data = {
            "name": "deleted",
            "sources": [{"source_path": "s.mp4", "duration_sec": 3.0}],
            "overlays": {"images": [], "logo_path": "old.png"},
        }
        loaded = project_from_dict(data)
        self.assertEqual(loaded.overlays.images, ())
        self.assertIsNone(loaded.overlays.logo_path)

    def test_saving_empty_images_clears_legacy_view(self):
        project = Project(
            name="deleted",
            sources=[ClipConfig(source_path="s.mp4", duration_sec=3.0)],
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(images=(), logo_path="old.png"),
            voice_over=VoiceOverConfig(),
        )
        data = project_to_dict(project)
        self.assertEqual(data["overlays"]["images"], [])
        self.assertIsNone(data["overlays"]["logo_path"])
        self.assertEqual(project_from_dict(data).overlays.images, ())

    def test_legacy_logo_migrates_to_images0(self):
        # v1 shape: logo_* sin images → se sintetiza images[0] (SC-E26).
        data = {
            "name": "legacy",
            "sources": [{"source_path": "s.mp4", "duration_sec": 3.0}],
            "overlays": {
                "logo_path": "logo.png",
                "logo_position": "top-right",
                "logo_scale": 1.0,
            },
        }
        project = project_from_dict(data)
        images = project.overlays.images
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].path, "logo.png")
        self.assertAlmostEqual(images[0].width, 0.2)        # LOGO_WIDTH_NORM
        self.assertAlmostEqual(images[0].x, 0.8)            # top-right anchor
        self.assertAlmostEqual(images[0].y, 0.0)
        self.assertEqual(images[0].legacy_anchor, "top-right")

    def test_optional_times_are_normalized_to_float(self):
        overlay = image_overlay_from_dict({
            "path": "logo.png", "start_sec": "1.25", "end_sec": "2.5"
        })
        self.assertEqual(overlay.start_sec, 1.25)
        self.assertEqual(overlay.end_sec, 2.5)
        with self.assertRaises(ValueError):
            image_overlay_from_dict({"path": "logo.png", "start_sec": "later"})

    def test_save_rewrites_legacy_fields_from_images0(self):
        # ADR-0006 §2: al guardar, logo_* se reescriben desde images[0].
        overlays = OverlayConfig(images=[ImageOverlay(path="l.png", x=0.8, y=0.0,
                                                      width=0.2)])
        project = Project(name="x",
                          sources=[ClipConfig(source_path="s.mp4", duration_sec=3.0)],
                          transition=TransitionConfig(kind="cut", duration_sec=0.0),
                          overlays=overlays, voice_over=VoiceOverConfig())
        data = project_to_dict(project)
        ov = data["overlays"]
        self.assertEqual(ov["logo_path"], "l.png")
        self.assertEqual(ov["logo_position"], "top-right")
        self.assertAlmostEqual(ov["logo_scale"], 1.0)

    def test_legacy_roundtrip_preserves_migration(self):
        # Cargar legacy → guardar → recargar: images[0] idéntico en ambas vueltas.
        data = {
            "name": "legacy",
            "sources": [{"source_path": "s.mp4", "duration_sec": 3.0}],
            "overlays": {"logo_path": "logo.png",
                         "logo_position": "bottom-center", "logo_scale": 2.0},
        }
        first = project_from_dict(data)
        second = project_from_dict(project_to_dict(first))
        a, b = first.overlays.images[0], second.overlays.images[0]
        self.assertEqual(a.path, b.path)
        self.assertAlmostEqual(a.x, b.x)
        self.assertAlmostEqual(a.y, b.y)
        self.assertAlmostEqual(a.width, b.width)
        self.assertEqual(a.legacy_anchor, b.legacy_anchor)
        # width = 0.2 × 2.0 = 0.4, bottom-center → y = 1 − 0.4
        self.assertAlmostEqual(a.width, 0.4)
        self.assertAlmostEqual(a.y, 0.6)


if __name__ == "__main__":
    unittest.main()


class TestBgmMigration(unittest.TestCase):
    """ADR-0008/T024a: legacy `background_music` gets an EXPLICIT migration error."""

    def test_legacy_bgm_raises_migration_error(self):
        from videoomatic.models import MigrationError

        data = {
            "name": "legacy",
            "sources": [{"source_path": "s.mp4", "duration_sec": 3.0}],
            "background_music": "old/bgm.wav",
        }
        with self.assertRaises(MigrationError) as ctx:
            project_from_dict(data)
        message = str(ctx.exception)
        self.assertIn("background_music", message)
        self.assertIn("ingest", message)          # explicit migration path

    def test_schema_roundtrip_has_no_bgm_field(self):
        project = Project(
            name="ntrack",
            sources=[ClipConfig(source_path="s.mp4", duration_sec=3.0)],
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(), voice_over=VoiceOverConfig(),
        )
        data = project_to_dict(project)
        self.assertNotIn("background_music", data)
        loaded = project_from_dict(data)
        self.assertFalse(hasattr(loaded, "background_music"))
