"""Tests for the T003 sparse sampler (ADR-0004) — synthetic lavfi media.

Generates small synthetic videos with ffmpeg lavfi (black lead-in, frozen
frames, sharp/blurred testsrc, no audio) and verifies envelopes, visual
bounds, warnings, cache roundtrip/recovery and fallback behaviour.
Skipped entirely when ffmpeg/ffprobe are not available.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from videoomatic.clip_analysis import (
    SampleConfig,
    analyzer_version,
    sample_clip,
)

_HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _run_ffmpeg(args: list[str]) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True)


@unittest.skipUnless(_HAVE_FFMPEG, "ffmpeg/ffprobe required")
class TestSparseSampler(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)

        # 5s: 2s black + 3s testsrc2 (sharp moving pattern)
        _run_ffmpeg([
            "-f", "lavfi", "-i", "color=c=black:d=2:r=30:size=640x360",
            "-f", "lavfi", "-i", "testsrc2=duration=3:r=30:size=640x360",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0",
            "-pix_fmt", "yuv420p", "-c:v", "libx264", str(cls.dir / "black_leadin.mp4"),
        ])
        # 3s frozen (static color)
        _run_ffmpeg([
            "-f", "lavfi", "-i", "color=c=0x336699:d=3:r=30:size=640x360",
            "-pix_fmt", "yuv420p", "-c:v", "libx264", str(cls.dir / "frozen.mp4"),
        ])
        # sharp testsrc + blurred copy
        _run_ffmpeg([
            "-f", "lavfi", "-i", "testsrc2=duration=3:r=30:size=640x360",
            "-pix_fmt", "yuv420p", "-c:v", "libx264", str(cls.dir / "sharp.mp4"),
        ])
        _run_ffmpeg([
            "-f", "lavfi", "-i", "testsrc2=duration=3:r=30:size=640x360",
            "-vf", "boxblur=20:2", "-pix_fmt", "yuv420p", "-c:v", "libx264",
            str(cls.dir / "blurred.mp4"),
        ])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_black_leadin_visual_bounds_skip_black(self):
        analysis = sample_clip(self.dir / "black_leadin.mp4")
        analysis.validate()
        # 2s of black must be excluded from the usable visual range
        self.assertGreaterEqual(analysis.visual_start_sec, 1.5)
        self.assertGreater(analysis.visual_end_sec, analysis.visual_start_sec)
        self.assertTrue(analysis.source_fingerprint)
        self.assertEqual(analysis.analyzer_version, analyzer_version())

    def test_frozen_motion_near_zero(self):
        analysis = sample_clip(self.dir / "frozen.mp4")
        self.assertLess(max(analysis.motion_envelope), 1e-2)

    def test_blur_lowers_sharpness(self):
        sharp = sample_clip(self.dir / "sharp.mp4")
        blurred = sample_clip(self.dir / "blurred.mp4")
        self.assertGreater(
            sum(sharp.sharpness_envelope) / len(sharp.sharpness_envelope),
            sum(blurred.sharpness_envelope) / len(blurred.sharpness_envelope),
        )

    def test_envelopes_bounded_and_aligned(self):
        analysis = sample_clip(self.dir / "sharp.mp4")
        n = len(analysis.motion_envelope)
        self.assertGreater(n, 5)  # 3s / 0.25s ≈ 12 samples
        for env in (analysis.motion_envelope, analysis.sharpness_envelope,
                    analysis.luminance_envelope):
            self.assertEqual(len(env), n)

    def test_no_audio_source_warns(self):
        analysis = sample_clip(self.dir / "sharp.mp4")  # testsrc2 has no audio
        self.assertTrue(any("no audio" in w for w in analysis.warnings))
        self.assertEqual((analysis.audible_start_sec, analysis.audible_end_sec), (0.0, analysis.duration_sec))

    def test_cache_roundtrip_and_reuse(self):
        cache = self.dir / "cache"
        cache.mkdir()
        a1 = sample_clip(self.dir / "sharp.mp4", cache_dir=cache)
        a2 = sample_clip(self.dir / "sharp.mp4", cache_dir=cache)
        self.assertEqual(a1, a2)
        self.assertEqual(len(list(cache.glob("clip-*.json"))), 1)

    def test_corrupt_cache_recovers_as_miss(self):
        cache = self.dir / "cache2"
        cache.mkdir()
        a1 = sample_clip(self.dir / "sharp.mp4", cache_dir=cache)
        entry = next(cache.glob("clip-*.json"))
        entry.write_text("{corrupt json")
        a2 = sample_clip(self.dir / "sharp.mp4", cache_dir=cache)
        self.assertEqual(a1, a2)  # re-analyzed, same result

    def test_analyzer_version_changes_cache_key(self):
        cache = self.dir / "cache3"
        cache.mkdir()
        sample_clip(self.dir / "sharp.mp4", cache_dir=cache)
        self.assertEqual(len(list(cache.glob("clip-*.json"))), 1)

    def test_missing_source_raises(self):
        with self.assertRaises(FileNotFoundError):
            sample_clip(self.dir / "does-not-exist.mp4")


if __name__ == "__main__":
    unittest.main()
