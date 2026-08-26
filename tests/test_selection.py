"""Tests for the T004 deterministic range selection (ADR-0004 §1/§4/§5/§8),
its PR #4/#6 review fixes, and the T005 selection_mode-aware wrapper (§2)."""

import unittest

from videoomatic.clip_analysis import (
    SelectionConfig,
    generate_candidates,
    select_clip_range,
    select_clip_range_for_config,
)
from videoomatic.models import (
    ClipAnalysis,
    ClipConfig,
    ClipRegion,
    OverlayConfig,
    ValidationError,
)

try:  # T003 sampler — merged into main
    from videoomatic.clip_analysis import sample_clip
    _HAVE_SAMPLER = True
except ImportError:  # pragma: no cover
    sample_clip = None
    _HAVE_SAMPLER = False


def make_analysis(*, duration=10.0, dark=0.1, motion=0.05, sharp=0.1,
                  scene=(), warnings=(), visual_start=0.0, visual_end=None,
                  n=None, interval=0.25) -> ClipAnalysis:
    """Build a ClipAnalysis with flat synthetic envelopes."""
    n = n or max(4, round(duration / interval) + 1)
    return ClipAnalysis(
        source_fingerprint="fp-test",
        analyzer_version="test",
        duration_sec=duration,
        audible_start_sec=0.0,
        audible_end_sec=duration,
        visual_start_sec=visual_start,
        visual_end_sec=visual_end if visual_end is not None else duration,
        scene_boundaries_sec=tuple(scene),
        motion_envelope=tuple(motion for _ in range(n)),
        sharpness_envelope=tuple(sharp for _ in range(n)),
        luminance_envelope=tuple(dark for _ in range(n)),
        warnings=tuple(warnings),
        sample_interval_sec=interval,
    )


class TestSelectClipRange(unittest.TestCase):
    def test_duration_preserved_and_fits(self):
        rng = select_clip_range(make_analysis(duration=10.0), 3.0)
        self.assertEqual(rng.duration_sec, 3.0)
        self.assertLessEqual(rng.start_sec + rng.duration_sec, 10.0 + 1e-6)
        self.assertTrue(rng.automatic)
        rng.validate()

    def test_duration_too_long_raises(self):
        with self.assertRaises(ValidationError):
            select_clip_range(make_analysis(duration=3.0), 5.0)

    def test_invalid_duration_raises(self):
        with self.assertRaises(ValidationError):
            select_clip_range(make_analysis(), 0.0)

    def test_black_leadin_selects_later(self):
        # first 2s near-black → selection must start after it
        n = 41  # 10s @ 0.25
        dark = tuple(0.95 for _ in range(8)) + tuple(0.1 for _ in range(n - 8))
        analysis = ClipAnalysis(
            source_fingerprint="fp", analyzer_version="t",
            duration_sec=10.0, audible_start_sec=0.0, audible_end_sec=10.0,
            visual_start_sec=2.0, visual_end_sec=10.0,
            motion_envelope=tuple(0.05 for _ in range(n)),
            sharpness_envelope=tuple(0.1 for _ in range(n)),
            luminance_envelope=dark,
        )
        rng = select_clip_range(analysis, 3.0)
        self.assertGreaterEqual(rng.start_sec, 1.5)

    def test_frozen_source_falls_back_earliest(self):
        analysis = make_analysis(duration=6.0, motion=0.0, dark=0.2)
        rng = select_clip_range(analysis, 3.0)
        self.assertTrue(any("fallback" in r for r in rng.reasons))
        rng.validate()

    def test_determinism(self):
        analysis = make_analysis(duration=10.0, motion=0.05)
        r1 = select_clip_range(analysis, 3.0)
        r2 = select_clip_range(analysis, 3.0)
        self.assertEqual(r1, r2)

    def test_tie_break_prefers_earlier_start(self):
        # uniform envelope → all candidates equal → earliest start wins
        rng = select_clip_range(make_analysis(duration=10.0), 3.0)
        self.assertEqual(rng.start_sec, 0.0)

    def test_scene_boundary_bonus(self):
        # boundary at 4.0 with otherwise uniform quality → candidate at 4.0 wins
        analysis = make_analysis(duration=10.0, scene=(4.0,))
        rng = select_clip_range(analysis, 2.0)
        self.assertAlmostEqual(rng.start_sec, 4.0, delta=0.35)

    def test_low_confidence_falls_back(self):
        # short envelope + decode warning → coverage*0.8 < LOW_CONFIDENCE_RATIO
        analysis = make_analysis(duration=6.0, n=4, warnings=("decode hiccup",))
        rng = select_clip_range(analysis, 3.0)
        self.assertTrue(any("fallback" in r for r in rng.reasons))

    def test_strict_raises_on_no_usable(self):
        analysis = make_analysis(duration=6.0, motion=0.0, dark=0.95)
        with self.assertRaises(ValidationError):
            select_clip_range(analysis, 3.0, strict=True)


class TestPr4ReviewFixes(unittest.TestCase):
    """P1 findings from the PR #4 review."""

    def test_duration_single_source_of_truth(self):
        # P1 #1: a late scene boundary must not produce a range beyond the file
        # even when an old-style config carried a different duration
        analysis = make_analysis(duration=10.0, scene=(8.0,))
        rng = select_clip_range(analysis, 5.0)
        self.assertLessEqual(rng.start_sec + 5.0, 10.0 + 1e-6)
        self.assertNotEqual(rng.start_sec, 8.0)  # 8+5=13 > 10 → not a candidate

    def test_candidates_respect_visual_bounds(self):
        # P1 #2: scene boundary at 1.0 must not be selected when the usable
        # visual range starts at 2.0
        analysis = make_analysis(duration=10.0, scene=(1.0,), visual_start=2.0)
        rng = select_clip_range(analysis, 3.0)
        self.assertGreaterEqual(rng.start_sec, 1.99)

    def test_strict_rejects_all_dark_even_with_motion(self):
        # P1 #2: hard exclusion → ineligible; strict must raise, never accept
        analysis = make_analysis(duration=10.0, dark=0.95, motion=0.1, scene=(4.0,))
        with self.assertRaises(ValidationError):
            select_clip_range(analysis, 3.0, strict=True)
        self.assertEqual(generate_candidates(analysis, 3.0), ())  # no eligible

    def test_selection_config_validates_grid_step(self):
        # P1 #3: invalid grid must never hang the automix
        for bad in (0.0, -1.0, float("nan"), float("inf")):
            with self.assertRaises(ValidationError):
                SelectionConfig(grid_step_sec=bad)
        SelectionConfig(grid_step_sec=0.5).__post_init__()  # valid: no raise

    def test_cadence_comes_from_analysis(self):
        # P1 #4: envelopes sampled at interval 1.0 must map index i → t=i s
        analysis = make_analysis(duration=10.0, interval=1.0, n=11,
                                 visual_start=0.0)
        # motion rise at index 4 → candidate at t=4.0, not t=1.0
        motion = list(analysis.motion_envelope)
        motion[4] = 0.1
        analysis = ClipAnalysis(
            **{f: getattr(analysis, f) for f in (
                "source_fingerprint", "analyzer_version", "duration_sec",
                "audible_start_sec", "audible_end_sec", "visual_start_sec",
                "visual_end_sec", "scene_boundaries_sec",
                "sharpness_envelope", "luminance_envelope",
                "audio_energy_envelope", "regions", "warnings",
                "sample_interval_sec")},
            motion_envelope=tuple(motion),
        )
        starts = [r.start_sec for r in generate_candidates(analysis, 2.0)]
        self.assertIn(4.0, starts)

    def test_generate_candidates_contract(self):
        # P1 #5: generate_candidates returns ranked ClipRegion candidates and
        # select references candidate_index=0 (the top of the ranking)
        analysis = make_analysis(duration=10.0, motion=0.05)
        regions = generate_candidates(analysis, 3.0)
        self.assertIsInstance(regions, tuple)
        self.assertTrue(all(isinstance(r, ClipRegion) for r in regions))
        self.assertGreater(len(regions), 0)
        # decision references the top candidate
        rng = select_clip_range(analysis, 3.0)
        self.assertEqual(rng.candidate_index, 0)
        self.assertEqual(rng.start_sec, regions[0].start_sec)
        for r in regions:
            self.assertAlmostEqual(r.end_sec - r.start_sec, 3.0, places=3)

    def test_clip_region_components_are_semantic(self):
        # P1 review #6: visual_score/stability_score/confidence keep their real
        # meaning; the weighted total lives in SelectedClipRange.score
        analysis = make_analysis(duration=10.0, motion=0.05)
        rng = select_clip_range(analysis, 3.0)
        region = generate_candidates(analysis, 3.0)[0]
        # uniform motion → visual = mean_motion/MOTION_ACTIVE_REF = 0.5
        self.assertAlmostEqual(region.visual_score, 0.5, places=3)
        # uniform envelope → std 0 → stability 1.0
        self.assertAlmostEqual(region.stability_score, 1.0, places=3)
        self.assertAlmostEqual(region.confidence, 1.0, places=3)
        # score is the weighted total, not the visual component
        self.assertGreater(rng.score, region.visual_score)
        self.assertLessEqual(rng.score, 1.0)

    def test_candidate_index_stable_for_another_moment(self):
        # P1 #5: ranking is stable → "otro momento" can advance by index
        analysis = make_analysis(duration=10.0, motion=0.05)
        regions = generate_candidates(analysis, 2.0)
        self.assertEqual(len(regions), len(set(r.start_sec for r in regions)))


class TestPr6ReviewFixes(unittest.TestCase):
    """P1/P2 findings from the PR #6 review."""

    def test_fallback_to_zero_when_no_visual_range_fits(self):
        # P1 #1: visual 8..9 + D=3 → no complete range fits → 0.0, distinct reason
        analysis = make_analysis(duration=10.0, visual_start=8.0, visual_end=9.0)
        rng = select_clip_range(analysis, 3.0)
        self.assertEqual(rng.start_sec, 0.0)
        self.assertTrue(any("no complete visual range" in r for r in rng.reasons))

    def test_non_finite_duration_rejected(self):
        # P1 #3: NaN/inf must be ValidationError, never internal failures
        analysis = make_analysis(duration=10.0)
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValidationError):
                generate_candidates(analysis, bad)
            with self.assertRaises(ValidationError):
                select_clip_range(analysis, bad)
        with self.assertRaises(ValidationError):
            select_clip_range(analysis, 3.0, clip_index=-1)

    def test_analysis_validate_called(self):
        # P1 #3: an invalid analysis payload is rejected up front
        bad = make_analysis(duration=10.0)
        bad = ClipAnalysis(**{f: getattr(bad, f) for f in (
            "source_fingerprint", "analyzer_version", "duration_sec",
            "audible_start_sec", "audible_end_sec", "visual_start_sec",
            "visual_end_sec", "scene_boundaries_sec", "motion_envelope",
            "sharpness_envelope", "luminance_envelope", "audio_energy_envelope",
            "regions", "warnings")},
            sample_interval_sec=0.0)  # invalid cadence
        with self.assertRaises(ValidationError):
            generate_candidates(bad, 3.0)

    def test_boundary_tolerance_is_effective(self):
        # P2: two configs with different tolerances must rank differently
        analysis = make_analysis(duration=10.0, scene=(4.0,), visual_start=0.0)
        tight = SelectionConfig(boundary_tolerance_sec=0.0)
        wide = SelectionConfig(boundary_tolerance_sec=1.5)
        rng_tight = select_clip_range(analysis, 2.0, config=tight)
        rng_wide = select_clip_range(analysis, 2.0, config=wide)
        # boundary at 4.0: tight gives the scene bonus only at 4.0; wide gives
        # it to any start within 1.5s (3.0, 4.0, 5.0) → earliest-with-bonus
        # wins (3.0). Same score, different chosen start ⇒ tolerance is
        # effective (P2).
        self.assertEqual(rng_tight.start_sec, 4.0)
        self.assertEqual(rng_wide.start_sec, 3.0)
        self.assertAlmostEqual(rng_tight.score, rng_wide.score, places=3)


@unittest.skipIf(not _HAVE_SAMPLER, "T003 sampler not merged yet")
class TestSelectionWithSampler(unittest.TestCase):
    """T006 — end-to-end: real sampler → selection (SC-E20..E24)."""

    def _leadin_video(self, tmp, *, frozen: bool = False):
        import shutil
        import subprocess
        from pathlib import Path

        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            self.skipTest("ffmpeg/ffprobe required")
        src = Path(tmp) / ("frozen_leadin.mp4" if frozen else "leadin.mp4")
        lead = "color=c=0x336699:d=2:r=30:size=640x360" if frozen \
            else "color=c=black:d=2:r=30:size=640x360"
        subprocess.run([
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", lead,
            "-f", "lavfi", "-i", "testsrc2=duration=3:r=30:size=640x360",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0",
            "-pix_fmt", "yuv420p", "-c:v", "libx264", str(src),
        ], check=True)
        return src

    def test_black_leadin_video_selects_usable_range(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            src = self._leadin_video(tmp)
            analysis = sample_clip(src)
            rng = select_clip_range(analysis, 2.0)
            self.assertGreaterEqual(rng.start_sec, 1.5)
            self.assertTrue(rng.automatic)

    def test_frozen_leadin_video_selects_later_range(self):
        # P1 review #9 / SC-E20: ADR-0004 exige black OR frozen lead-in.
        # 2s estático (color, no negro) + 3s testsrc2 → el rango elegido debe
        # saltarse el tramo congelado.
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            src = self._leadin_video(tmp, frozen=True)
            analysis = sample_clip(src)
            rng = select_clip_range(analysis, 2.0)
            self.assertGreaterEqual(rng.start_sec, 1.5)
            self.assertTrue(rng.automatic)

    def test_fixed_override_exact_with_real_sampler(self):
        # T006: selection_mode=fixed sobre análisis real conserva el offset
        # SIN cuantizar (P2 review #9: 0.751234 detectaría un round(value,3))
        import tempfile

        offset = 0.751234
        with tempfile.TemporaryDirectory() as tmp:
            src = self._leadin_video(tmp)
            analysis = sample_clip(src)
            clip = ClipConfig(source_path=str(src), duration_sec=2.0,
                              start_offset_sec=offset, selection_mode="fixed")
            rng = select_clip_range_for_config(analysis, clip)
            self.assertFalse(rng.automatic)
            self.assertEqual(rng.start_sec, offset)  # exacto, sin cuantizar
            self.assertEqual(rng.duration_sec, 2.0)
            rng.validate()

    def test_fixed_override_from_migrated_v1_project(self):
        # SC-E21 end-to-end: un proyecto v1 (sin selection_mode → migra a
        # fixed) con offset > 3 decimales conserva exactamente el offset
        import json
        import tempfile
        from pathlib import Path

        from videoomatic.persistence import load_project

        offset = 0.751234
        with tempfile.TemporaryDirectory() as tmp:
            src = self._leadin_video(tmp)
            project_path = Path(tmp) / "project.json"
            project_path.write_text(json.dumps({
                "name": "v1",
                "sources": [{"source_path": str(src), "duration_sec": 2.0,
                             "start_offset_sec": offset}],  # sin selection_mode
            }))
            project = load_project(project_path)
            clip = project.sources[0]
            self.assertEqual(clip.selection_mode, "fixed")  # migración v1
            analysis = sample_clip(src)
            rng = select_clip_range_for_config(analysis, clip)
            self.assertFalse(rng.automatic)
            self.assertEqual(rng.start_sec, offset)


class TestSelectForConfig(unittest.TestCase):
    """T005 — selection_mode-aware wrapper (ADR-0004 §2)."""

    def _clip(self, *, selection_mode="auto", start_offset=0.0, duration=3.0):
        return ClipConfig(source_path="s.mp4", duration_sec=duration,
                          start_offset_sec=start_offset,
                          selection_mode=selection_mode)

    def test_fixed_wins_exactly(self):
        analysis = make_analysis(duration=10.0)
        rng = select_clip_range_for_config(
            analysis, self._clip(selection_mode="fixed", start_offset=4.0))
        self.assertFalse(rng.automatic)
        self.assertEqual(rng.start_sec, 4.0)
        self.assertEqual(rng.duration_sec, 3.0)
        self.assertEqual(rng.reasons, ("fixed offset (selection_mode=fixed)",))
        rng.validate()

    def test_fixed_negative_offset_rejected(self):
        analysis = make_analysis(duration=10.0)
        with self.assertRaises(ValidationError):
            select_clip_range_for_config(
                analysis, self._clip(selection_mode="fixed", start_offset=-1.0))

    def test_fixed_does_not_fit_raises(self):
        analysis = make_analysis(duration=5.0)
        with self.assertRaises(ValidationError):
            select_clip_range_for_config(
                analysis, self._clip(selection_mode="fixed", start_offset=4.0, duration=3.0))

    def test_auto_delegates_to_scorer(self):
        analysis = make_analysis(duration=10.0)
        rng = select_clip_range_for_config(analysis, self._clip(selection_mode="auto"))
        auto = select_clip_range(analysis, 3.0)
        self.assertTrue(rng.automatic)
        self.assertEqual(rng.start_sec, auto.start_sec)
        self.assertEqual(rng.duration_sec, 3.0)

    def test_auto_low_confidence_uses_manual_offset_fallback(self):
        # frozen source → scorer falls back; manual offset fits → it is used,
        # but the decision stays automatic=True (P1 review #5)
        analysis = make_analysis(duration=6.0, motion=0.0, dark=0.2)
        rng = select_clip_range_for_config(
            analysis, self._clip(selection_mode="auto", start_offset=2.0, duration=3.0))
        self.assertTrue(rng.automatic)
        self.assertEqual(rng.start_sec, 2.0)
        self.assertTrue(any("manual offset fallback" in r for r in rng.reasons))

    def test_auto_fallback_offset_that_does_not_fit_ignored(self):
        analysis = make_analysis(duration=6.0, motion=0.0, dark=0.2)
        rng = select_clip_range_for_config(
            analysis, self._clip(selection_mode="auto", start_offset=5.0, duration=3.0))
        # offset 5.0 + 3.0 > 6.0 → not used; scorer fallback (earliest usable)
        self.assertTrue(rng.automatic)
        self.assertTrue(any("fallback" in r for r in rng.reasons))


class TestPr5ReviewFixes(unittest.TestCase):
    """P1 findings from the PR #5 review."""

    def _clip(self, *, selection_mode="auto", start_offset=0.0, duration=3.0):
        return ClipConfig(source_path="s.mp4", duration_sec=duration,
                          start_offset_sec=start_offset,
                          selection_mode=selection_mode)

    def test_fixed_preserves_offset_exactly(self):
        # P1 #1: fixed must copy the float unmodified — no quantization here
        analysis = make_analysis(duration=10.0)
        rng = select_clip_range_for_config(
            analysis, self._clip(selection_mode="fixed", start_offset=1.23456))
        self.assertEqual(rng.start_sec, 1.23456)
        self.assertFalse(rng.automatic)

    def test_auto_fallback_keeps_automatic_flag(self):
        # P1 #2: automatic=False is reserved for honored fixed offsets
        analysis = make_analysis(duration=6.0, motion=0.0, dark=0.2)
        rng = select_clip_range_for_config(
            analysis, self._clip(selection_mode="auto", start_offset=2.0, duration=3.0))
        self.assertTrue(rng.automatic)
        self.assertTrue(any("fallback" in r for r in rng.reasons))

    def test_non_finite_inputs_rejected(self):
        # P1 #3: NaN/inf must never produce an invalid contract
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValidationError):
                select_clip_range_for_config(
                    make_analysis(duration=10.0),
                    self._clip(selection_mode="fixed", start_offset=bad))
            with self.assertRaises(ValidationError):
                select_clip_range_for_config(
                    make_analysis(duration=10.0),
                    self._clip(selection_mode="auto", start_offset=bad))
            with self.assertRaises(ValidationError):
                select_clip_range_for_config(
                    make_analysis(duration=10.0),
                    self._clip(selection_mode="fixed", duration=bad))

    def test_negative_clip_index_rejected(self):
        with self.assertRaises(ValidationError):
            select_clip_range_for_config(
                make_analysis(duration=10.0),
                self._clip(selection_mode="fixed"), clip_index=-1)


# --------------------------------------------------------------------------- #
# P001a — audio scoring + multiple highlights ("otro momento")
# --------------------------------------------------------------------------- #
def make_audio(*, duration=10.0, onsets=(), phrases=()) -> "AudioAnalysis":
    from videoomatic.models import AudioAnalysis

    return AudioAnalysis(
        duration_sec=duration, sample_rate=48000, bpm=120.0,
        tempo_confidence=0.9, onsets_sec=tuple(onsets),
        phrase_boundaries_sec=tuple(phrases),
        audible_start_sec=0.0, audible_end_sec=duration,
        backend="test", analysis_version="test", source_fingerprint="fp-audio",
    )


class TestP001aAudioScoring(unittest.TestCase):
    def test_audio_interest_ranks_onset_dense_window_first(self):
        # Flat visuals everywhere → with audio_weight the window holding most
        # onsets (4–7s) must win the ranking.
        analysis = make_analysis(duration=10.0, motion=0.05)
        audio = make_audio(
            duration=10.0,
            onsets=(4.1, 4.3, 4.6, 4.9, 5.2, 5.5, 5.8, 6.1, 6.4, 6.7),
            phrases=(5.0,),
        )
        cfg = SelectionConfig(audio_weight=1.0)
        regions = generate_candidates(analysis, 3.0, config=cfg, audio=audio)
        self.assertTrue(regions)
        top = regions[0]
        self.assertGreater(top.audio_score, 0.0)
        self.assertGreaterEqual(top.start_sec, 2.0)   # onset-dense, not 0.0
        # Without audio the ranking is unchanged (flat visuals → earliest grid).
        base = generate_candidates(analysis, 3.0, config=SelectionConfig())
        self.assertLessEqual(base[0].start_sec, 1.0)
        self.assertEqual(base[0].audio_score, 0.0)

    def test_audio_score_reported_on_selected_range(self):
        analysis = make_analysis(duration=10.0, motion=0.05)
        audio = make_audio(duration=10.0, onsets=(5.0, 5.2, 5.4, 5.6, 5.8))
        rng = select_clip_range(
            analysis, 3.0, config=SelectionConfig(audio_weight=1.0), audio=audio)
        self.assertGreater(rng.score, 0.0)

    def test_audio_weight_validation(self):
        with self.assertRaises(ValidationError):
            SelectionConfig(audio_weight=-0.1)
        with self.assertRaises(ValidationError):
            SelectionConfig(audio_weight=float("nan"))

    def test_candidate_index_selects_next_highlight(self):
        # "otro momento": candidate_index picks the N-th ranked region.
        analysis = make_analysis(duration=10.0, motion=0.05,
                                 scene=(0.5, 3.0, 6.0))
        first = select_clip_range(analysis, 3.0)
        second = select_clip_range(analysis, 3.0, candidate_index=1)
        self.assertNotEqual(first.start_sec, second.start_sec)
        self.assertEqual(second.candidate_index, 1)
        self.assertTrue(any("candidate #1" in r for r in second.reasons))
        # candidate_index beyond the ranking falls back to the best, honest.
        beyond = select_clip_range(analysis, 3.0, candidate_index=99)
        self.assertEqual(beyond.start_sec, first.start_sec)
        self.assertEqual(beyond.candidate_index, 0)
        self.assertTrue(any("beyond ranking" in r for r in beyond.reasons))

    def test_select_all_ranges_honors_fixed_and_auto(self):
        from videoomatic.models import Project, TransitionConfig, VoiceOverConfig
        from videoomatic.clip_analysis import select_all_ranges

        analysis = make_analysis(duration=10.0, motion=0.05)
        audio = make_audio(duration=10.0, onsets=(5.0, 5.2, 5.4, 5.6, 5.8))
        project = Project(
            name="p001",
            sources=[
                ClipConfig(source_path="a.mp4", duration_sec=3.0,
                           selection_mode="auto"),
                ClipConfig(source_path="b.mp4", duration_sec=3.0,
                           selection_mode="fixed", start_offset_sec=4.5),
            ],
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(), voice_over=VoiceOverConfig())
        ranges = select_all_ranges(
            project, (analysis, analysis), audio_analyses=(audio, audio),
            config=SelectionConfig(audio_weight=1.0),
            candidate_indices=(0, 0))
        self.assertEqual(len(ranges), 2)
        self.assertTrue(ranges[0].automatic)
        self.assertGreaterEqual(ranges[0].start_sec, 3.0)   # onset-dense
        self.assertFalse(ranges[1].automatic)               # fixed honored
        self.assertEqual(ranges[1].start_sec, 4.5)
        self.assertEqual(ranges[1].duration_sec, 3.0)

    def test_candidate_indices_forwarded(self):
        from videoomatic.models import Project, TransitionConfig, VoiceOverConfig
        from videoomatic.clip_analysis import select_all_ranges

        analysis = make_analysis(duration=10.0, motion=0.05, scene=(0.5, 3.0, 6.0))
        project = Project(
            name="p001b",
            sources=[ClipConfig(source_path="a.mp4", duration_sec=3.0,
                                selection_mode="auto")],
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(), voice_over=VoiceOverConfig())
        r0 = select_all_ranges(project, (analysis,), candidate_indices=(0,))
        r1 = select_all_ranges(project, (analysis,), candidate_indices=(1,))
        self.assertNotEqual(r0[0].start_sec, r1[0].start_sec)

if __name__ == "__main__":
    unittest.main()
