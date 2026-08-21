"""Tests for the T004 deterministic range selection (ADR-0004 §4/§5/§8).

Pure tests over synthetic ClipAnalysis envelopes (no media), plus a guarded
end-to-end test against the real sampler that activates once T003 lands.
"""

import unittest

from videoomatic.clip_analysis import (
    SelectionConfig,
    select_clip_range,
)
from videoomatic.models import ClipAnalysis, ValidationError

try:  # T003 sampler — unavailable until PR #3 merges into main
    from videoomatic.clip_analysis import sample_clip
    _HAVE_SAMPLER = True
except ImportError:  # pragma: no cover
    sample_clip = None
    _HAVE_SAMPLER = False


def make_analysis(*, duration=10.0, dark=0.1, motion=0.05, sharp=0.1,
                  scene=(), warnings=(), visual_start=0.0, visual_end=None,
                  n=None) -> ClipAnalysis:
    """Build a ClipAnalysis with flat synthetic envelopes."""
    n = n or max(4, round(duration / 0.25) + 1)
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
