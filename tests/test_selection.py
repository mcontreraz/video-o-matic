"""Tests for the T004 deterministic range selection (ADR-0004 §1/§4/§5/§8)
and its PR #4 review fixes (candidates contract, bounds, cadence, config)."""

import unittest

from videoomatic.clip_analysis import (
    SelectionConfig,
    generate_candidates,
    select_clip_range,
)
from videoomatic.models import ClipAnalysis, ClipRegion, ValidationError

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
        # ordered by score desc, confidence desc, earlier start
        scores = [r.visual_score for r in regions]
        self.assertEqual(scores, sorted(scores, reverse=True))
        # decision references the top candidate
        rng = select_clip_range(analysis, 3.0)
        self.assertEqual(rng.candidate_index, 0)
        self.assertEqual(rng.start_sec, regions[0].start_sec)
        for r in regions:
            self.assertAlmostEqual(r.end_sec - r.start_sec, 3.0, places=3)

    def test_candidate_index_stable_for_another_moment(self):
        # P1 #5: ranking is stable → "otro momento" can advance by index
        analysis = make_analysis(duration=10.0, motion=0.05)
        regions = generate_candidates(analysis, 2.0)
        self.assertEqual(len(regions), len(set(r.start_sec for r in regions)))


@unittest.skipIf(not _HAVE_SAMPLER, "T003 sampler not merged yet")
class TestSelectionWithSampler(unittest.TestCase):
    def test_black_leadin_video_selects_usable_range(self):
        import shutil
        import subprocess
        import tempfile
        from pathlib import Path

        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            self.skipTest("ffmpeg/ffprobe required")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "leadin.mp4"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "color=c=black:d=2:r=30:size=640x360",
                "-f", "lavfi", "-i", "testsrc2=duration=3:r=30:size=640x360",
                "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0",
                "-pix_fmt", "yuv420p", "-c:v", "libx264", str(src),
            ], check=True)
            analysis = sample_clip(src)
            rng = select_clip_range(analysis, 2.0)
            self.assertGreaterEqual(rng.start_sec, 1.5)


if __name__ == "__main__":
    unittest.main()
