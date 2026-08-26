"""Tests for videoomatic.models — data contracts + semantic validation."""

import unittest

from videoomatic.models import (
    AudioAnalysis,
    BeatInfo,
    ClipAnalysis,
    ClipConfig,
    ClipRegion,
    ExportProfile,
    ImageOverlay,
    OverlayConfig,
    Project,
    SelectedClipRange,
    TransitionConfig,
    TransitionPlan,
    ValidationError,
    VoiceOverConfig,
)


def make_project(**overrides):
    defaults = dict(
        name="test",
        sources=[ClipConfig(source_path="a.mp4", duration_sec=5.0),
                 ClipConfig(source_path="b.mp4", duration_sec=5.0)],
        transition=TransitionConfig(kind="crossfade", duration_sec=0.5),
        overlays=OverlayConfig(text="MIX"),
        voice_over=VoiceOverConfig(),
    )
    defaults.update(overrides)
    return Project(**defaults)


class TestClipConfig(unittest.TestCase):
    def test_duration_must_be_positive(self):
        with self.assertRaises(ValidationError):
            ClipConfig(source_path="a.mp4", duration_sec=0).validate()

    def test_negative_offset_rejected(self):
        with self.assertRaises(ValidationError):
            ClipConfig(source_path="a.mp4", duration_sec=1, start_offset_sec=-1).validate()

    def test_selection_mode_defaults_auto(self):
        # T001 (ADR-0004): new projects default to automatic selection
        self.assertEqual(ClipConfig(source_path="a.mp4", duration_sec=1).selection_mode, "auto")

    def test_invalid_selection_mode_rejected(self):
        with self.assertRaises(ValidationError):
            ClipConfig(source_path="a.mp4", duration_sec=1, selection_mode="magic").validate()

    def test_fixed_selection_mode_accepted(self):
        ClipConfig(source_path="a.mp4", duration_sec=1, selection_mode="fixed").validate()  # no raise


class TestTransitionConfig(unittest.TestCase):
    def test_unknown_kind_rejected(self):
        with self.assertRaises(ValidationError):
            TransitionConfig(kind="teleport").validate()

    def test_known_kinds_accepted(self):
        for kind in ("cut", "crossfade", "fade-to-black", "wipe", "slide"):
            TransitionConfig(kind=kind).validate()  # no raise


class TestProject(unittest.TestCase):
    def test_empty_name_rejected(self):
        with self.assertRaises(ValidationError):
            make_project(name="  ").validate()

    def test_no_sources_rejected(self):
        with self.assertRaises(ValidationError):
            make_project(sources=[]).validate()

    def test_transition_longer_than_clip_rejected(self):
        with self.assertRaises(ValidationError):
            make_project(transition=TransitionConfig(kind="crossfade", duration_sec=5.0)).validate()

    def test_negative_global_fades_rejected(self):
        for kw in ({"fade_in_sec": -1.0}, {"fade_out_sec": -0.5}):
            with self.assertRaises(ValidationError):
                make_project(**kw).validate()

    def test_non_finite_global_fades_rejected(self):
        # PR #11 P1: NaN/±inf pasan las comparaciones de rango → rechazo explícito.
        for kw in ({"fade_in_sec": float("nan")}, {"fade_out_sec": float("nan")},
                   {"fade_in_sec": float("inf")}, {"fade_out_sec": float("-inf")}):
            with self.assertRaises(ValidationError):
                make_project(**kw).validate()

    def test_overlapping_global_fades_rejected(self):
        with self.assertRaises(ValidationError):
            make_project(fade_in_sec=6.0, fade_out_sec=6.0).validate()

    def test_global_fades_within_total_ok(self):
        make_project(fade_in_sec=1.0, fade_out_sec=2.0).validate()  # no raise

    def test_total_duration(self):
        project = make_project()
        self.assertAlmostEqual(project.total_duration_sec(), 10.0)

    def test_sources_are_immutable_tuple(self):
        project = make_project()
        self.assertIsInstance(project.sources, tuple)
        with self.assertRaises(AttributeError):
            project.sources.append(ClipConfig(source_path="c.mp4", duration_sec=1.0))  # type: ignore[attr-defined]

    def test_sources_tuple_even_when_list_passed(self):
        project = make_project(sources=[ClipConfig(source_path="a.mp4", duration_sec=2.0)])
        self.assertIsInstance(project.sources, tuple)


class TestOverlayConfig(unittest.TestCase):
    def test_bad_position_rejected(self):
        with self.assertRaises(ValidationError):
            OverlayConfig(text_position="middle").validate()

    def test_defaults_valid(self):
        OverlayConfig().validate()  # no raise

    def test_free_text_placement_validation(self):
        # T048 (ADR-0006 §3): anchor must be a valid preset and x/y normalized.
        with self.assertRaises(ValidationError):
            OverlayConfig(text_position=None, text_anchor="middle").validate()
        with self.assertRaises(ValidationError):
            OverlayConfig(text_position=None, text_x=1.5).validate()
        with self.assertRaises(ValidationError):
            OverlayConfig(text_position=None, text_y=-0.1).validate()
        OverlayConfig(text_position=None, text_anchor="top-right",
                      text_x=0.2, text_y=0.8).validate()  # no raise

    def test_preset_text_placement_map(self):
        # T048: legacy presets map to exact free placements (master margin).
        from videoomatic.models import preset_text_placement

        self.assertEqual(preset_text_placement("center"), ("center", 0.5, 0.5))
        anchor, x, y = preset_text_placement("bottom-center")
        self.assertEqual(anchor, "bottom-center")
        self.assertAlmostEqual(x, 0.5)
        self.assertAlmostEqual(y, 1.0 - 54 / 1080.0)
        with self.assertRaises(ValidationError):
            preset_text_placement("middle")

    def test_images_default_empty_and_tuple(self):
        self.assertEqual(OverlayConfig().images, ())
        config = OverlayConfig(images=[ImageOverlay(path="a.png")])
        self.assertIsInstance(config.images, tuple)
        self.assertEqual(config.images[0].path, "a.png")


class TestImageOverlay(unittest.TestCase):
    """ADR-0006: normalized-rect contract validation (T015)."""

    def test_defaults_valid(self):
        ImageOverlay(path="logo.png").validate()  # no raise

    def test_empty_path_rejected(self):
        with self.assertRaises(ValidationError):
            ImageOverlay(path="  ").validate()

    def test_rect_out_of_range_rejected(self):
        for kw in ({"x": -0.1}, {"x": 1.5}, {"y": -0.1}, {"y": 1.5}):
            with self.assertRaises(ValidationError):
                ImageOverlay(path="a.png", **kw).validate()

    def test_width_bounds_rejected(self):
        for kw in ({"width": 0.0}, {"width": -1.0}, {"width": 1.5}):
            with self.assertRaises(ValidationError):
                ImageOverlay(path="a.png", **kw).validate()

    def test_opacity_bounds_rejected(self):
        for kw in ({"opacity": -0.5}, {"opacity": 1.5}):
            with self.assertRaises(ValidationError):
                ImageOverlay(path="a.png", **kw).validate()

    def test_non_finite_fields_rejected(self):
        # Lección PR #11: NaN/inf pasan las comparaciones → rechazo explícito.
        for kw in ({"x": float("nan")}, {"y": float("inf")},
                   {"width": float("nan")}, {"opacity": float("-inf")},
                   {"start_sec": float("nan")}, {"end_sec": float("inf")}):
            with self.assertRaises(ValidationError):
                ImageOverlay(path="a.png", **kw).validate()

    def test_timing_window_rejected(self):
        with self.assertRaises(ValidationError):
            ImageOverlay(path="a.png", start_sec=5.0, end_sec=1.0).validate()

    def test_z_order_must_be_integer(self):
        for value in (True, 1.5, "front", float("nan")):
            with self.assertRaises(ValidationError):
                ImageOverlay(path="a.png", z_order=value).validate()

    def test_legacy_anchor_validation(self):
        ImageOverlay(path="a.png", legacy_anchor="bottom-right").validate()
        with self.assertRaises(ValidationError):
            ImageOverlay(path="a.png", legacy_anchor="middle").validate()

    def test_overlay_config_validates_images(self):
        bad = OverlayConfig(images=[ImageOverlay(path="a.png", opacity=2.0)])
        with self.assertRaises(ValidationError):
            bad.validate()


class TestAudioAnalysis(unittest.TestCase):
    """Phase E (T018): frozen contract validation."""

    def test_minimal_valid(self):
        AudioAnalysis(duration_sec=5.0, sample_rate=22050).validate()

    def test_bad_duration_rejected(self):
        for bad in (0.0, -1.0, float("nan"), float("inf")):
            with self.assertRaises(ValidationError):
                AudioAnalysis(duration_sec=bad, sample_rate=22050).validate()

    def test_bad_sample_rate_rejected(self):
        for bad in (0, -1, 22050.5):
            with self.assertRaises(ValidationError):
                AudioAnalysis(duration_sec=5.0, sample_rate=bad).validate()

    def test_beats_out_of_range_or_unsorted_rejected(self):
        with self.assertRaises(ValidationError):
            AudioAnalysis(duration_sec=5.0, sample_rate=22050,
                          beats_sec=(1.0, 6.0)).validate()     # > duration
        with self.assertRaises(ValidationError):
            AudioAnalysis(duration_sec=5.0, sample_rate=22050,
                          beats_sec=(2.0, 1.0)).validate()     # unsorted
        with self.assertRaises(ValidationError):
            AudioAnalysis(duration_sec=5.0, sample_rate=22050,
                          beats_sec=(1.0, float("nan"))).validate()

    def test_confidence_bounds_rejected(self):
        for bad in (-0.1, 1.5, float("nan")):
            with self.assertRaises(ValidationError):
                AudioAnalysis(duration_sec=5.0, sample_rate=22050,
                              tempo_confidence=bad).validate()

    def test_loudness_finite_or_none(self):
        AudioAnalysis(duration_sec=5.0, sample_rate=22050,
                      integrated_lufs=None, true_peak_dbtp=-1.0).validate()
        with self.assertRaises(ValidationError):
            AudioAnalysis(duration_sec=5.0, sample_rate=22050,
                          integrated_lufs=float("nan")).validate()

    def test_audible_bounds_order_rejected(self):
        with self.assertRaises(ValidationError):
            AudioAnalysis(duration_sec=5.0, sample_rate=22050,
                          audible_start_sec=4.0, audible_end_sec=2.0).validate()


class TestTransitionPlan(unittest.TestCase):
    """Phase E (T018): per-transition contract (MVP default-safe)."""

    def test_defaults_valid(self):
        TransitionPlan(outgoing_index=0, incoming_index=1,
                       outgoing_start_sec=0.0, incoming_start_sec=1.0,
                       duration_sec=0.5).validate()

    def test_non_finite_times_rejected(self):
        with self.assertRaises(ValidationError):
            TransitionPlan(outgoing_index=0, incoming_index=1,
                           outgoing_start_sec=float("nan"),
                           incoming_start_sec=1.0, duration_sec=0.5).validate()

    def test_bad_curve_rejected(self):
        with self.assertRaises(ValidationError):
            TransitionPlan(outgoing_index=0, incoming_index=1,
                           outgoing_start_sec=0.0, incoming_start_sec=1.0,
                           duration_sec=0.5, curve="smoothstep").validate()

    def test_negative_indices_rejected(self):
        with self.assertRaises(ValidationError):
            TransitionPlan(outgoing_index=-1, incoming_index=1,
                           outgoing_start_sec=0.0, incoming_start_sec=1.0,
                           duration_sec=0.5).validate()


class TestExportProfile(unittest.TestCase):
    def test_defaults_valid(self):
        ExportProfile(name="youtube", width=1920, height=1080).validate()

    def test_small_dimensions_rejected(self):
        with self.assertRaises(ValidationError):
            ExportProfile(name="x", width=1, height=1).validate()

    def test_bad_reframing_rejected(self):
        with self.assertRaises(ValidationError):
            ExportProfile(name="x", width=100, height=100, reframing="stretch").validate()

    def test_aspect_ratio(self):
        self.assertAlmostEqual(ExportProfile(name="tiktok", width=1080, height=1920).aspect_ratio, 0.5625)


class TestClipSelectionContracts(unittest.TestCase):
    """T001 (ADR-0004): frozen clip-region/analysis/selection contracts."""

    def _region(self, **overrides):
        defaults = dict(start_sec=1.0, end_sec=4.0, visual_score=0.5,
                        audio_score=0.5, stability_score=0.5, confidence=0.8)
        defaults.update(overrides)
        return ClipRegion(**defaults)

    def test_clip_region_duration_property(self):
        self.assertAlmostEqual(self._region().duration_sec, 3.0)

    def test_clip_region_valid(self):
        self._region().validate()  # no raise

    def test_clip_region_bad_range_rejected(self):
        with self.assertRaises(ValidationError):
            self._region(start_sec=4.0, end_sec=1.0).validate()

    def test_clip_region_score_out_of_range_rejected(self):
        with self.assertRaises(ValidationError):
            self._region(visual_score=1.5).validate()
        with self.assertRaises(ValidationError):
            self._region(confidence=-0.1).validate()

    def test_clip_analysis_defaults_are_tuples(self):
        analysis = ClipAnalysis(
            source_fingerprint="fp", analyzer_version="1", duration_sec=10.0,
            audible_start_sec=1.0, audible_end_sec=9.0,
            visual_start_sec=0.5, visual_end_sec=9.5,
        )
        self.assertIsInstance(analysis.regions, tuple)
        self.assertIsInstance(analysis.motion_envelope, tuple)

    def test_selected_clip_range_valid(self):
        rng = SelectedClipRange(clip_index=0, start_sec=2.0, duration_sec=5.0, automatic=True)
        rng.validate()
        self.assertEqual(rng.candidate_index, 0)

    def test_selected_clip_range_validation(self):
        with self.assertRaises(ValidationError):
            SelectedClipRange(clip_index=-1, start_sec=0.0, duration_sec=1.0, automatic=False).validate()
        with self.assertRaises(ValidationError):
            SelectedClipRange(clip_index=0, start_sec=0.0, duration_sec=0.0, automatic=False).validate()
        with self.assertRaises(ValidationError):
            SelectedClipRange(clip_index=0, start_sec=0.0, duration_sec=1.0,
                              automatic=False, score=2.0).validate()

    def test_clip_region_negative_start_rejected(self):
        with self.assertRaises(ValidationError):
            self._region(start_sec=-0.5).validate()

    def test_clip_region_nan_inf_rejected(self):
        # NaN comparisons are False — finiteness must be checked explicitly
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValidationError):
                self._region(start_sec=value).validate()
            with self.assertRaises(ValidationError):
                self._region(end_sec=value).validate()

    def test_selected_clip_range_nan_inf_rejected(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValidationError):
                SelectedClipRange(clip_index=0, start_sec=value, duration_sec=3.0,
                                  automatic=False).validate()
            with self.assertRaises(ValidationError):
                SelectedClipRange(clip_index=0, start_sec=0.0, duration_sec=value,
                                  automatic=False).validate()

    def test_selected_clip_range_negative_start_and_index_rejected(self):
        with self.assertRaises(ValidationError):
            SelectedClipRange(clip_index=0, start_sec=-1.0, duration_sec=3.0,
                              automatic=False).validate()
        with self.assertRaises(ValidationError):
            SelectedClipRange(clip_index=0, start_sec=0.0, duration_sec=3.0,
                              automatic=False, candidate_index=-1).validate()

    def test_clip_analysis_validation_accepts_valid_payload(self):
        ClipAnalysis(
            source_fingerprint="fp", analyzer_version="1", duration_sec=10.0,
            audible_start_sec=1.0, audible_end_sec=9.0,
            visual_start_sec=0.5, visual_end_sec=9.5,
        ).validate()  # no raise

    def test_clip_analysis_validation_rejects_bad_payloads(self):
        base = dict(source_fingerprint="fp", analyzer_version="1", duration_sec=10.0,
                    audible_start_sec=1.0, audible_end_sec=9.0,
                    visual_start_sec=0.5, visual_end_sec=9.5)
        with self.assertRaises(ValidationError):  # duración negativa
            ClipAnalysis(**{**base, "duration_sec": -1.0}).validate()
        with self.assertRaises(ValidationError):  # duración NaN
            ClipAnalysis(**{**base, "duration_sec": float("nan")}).validate()
        with self.assertRaises(ValidationError):  # bounds invertidos
            ClipAnalysis(**{**base, "audible_start_sec": 9.0, "audible_end_sec": 1.0}).validate()
        with self.assertRaises(ValidationError):  # bounds fuera de la fuente
            ClipAnalysis(**{**base, "visual_end_sec": 11.0}).validate()
        with self.assertRaises(ValidationError):  # región que excede la duración
            ClipAnalysis(**base, regions=(
                ClipRegion(start_sec=9.9, end_sec=10.5, visual_score=0.5,
                           audio_score=0.5, stability_score=0.5, confidence=0.8),
            )).validate()

    def test_deep_immutability_with_lists(self):
        # P2 review: caller-provided lists must become tuples everywhere
        region = ClipRegion(start_sec=1.0, end_sec=3.0, visual_score=0.5,
                            audio_score=0.5, stability_score=0.5, confidence=0.8,
                            reasons=["a", "b"])
        self.assertIsInstance(region.reasons, tuple)
        analysis = ClipAnalysis(
            source_fingerprint="fp", analyzer_version="1", duration_sec=10.0,
            audible_start_sec=1.0, audible_end_sec=9.0,
            visual_start_sec=0.5, visual_end_sec=9.5,
            scene_boundaries_sec=[2.0, 4.0], regions=[region], warnings=["w"],
        )
        self.assertIsInstance(analysis.scene_boundaries_sec, tuple)
        self.assertIsInstance(analysis.regions, tuple)
        self.assertIsInstance(analysis.warnings, tuple)
        self.assertIsInstance(analysis.regions[0].reasons, tuple)
        rng = SelectedClipRange(clip_index=0, start_sec=0.0, duration_sec=3.0,
                                automatic=True, reasons=["x"])
        self.assertIsInstance(rng.reasons, tuple)


class TestBeatInfo(unittest.TestCase):
    def setUp(self):
        self.info = BeatInfo(bpm=120.0, beats_sec=(0.0, 0.5, 1.0, 1.5, 2.0), downbeats_sec=(0.0, 1.0))

    def test_bars(self):
        self.assertEqual(self.info.bars, 2)

    def test_snap_rounds_to_nearest_beat(self):
        self.assertEqual(self.info.snap(0.46), 0.5)
        self.assertEqual(self.info.snap(1.51), 1.5)

    def test_snap_without_beats_returns_input(self):
        empty = BeatInfo(bpm=0.0, beats_sec=(), downbeats_sec=())
        self.assertEqual(empty.snap(3.3), 3.3)


if __name__ == "__main__":
    unittest.main()
