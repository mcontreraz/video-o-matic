"""Tests for the T007 streaming trimmer (ADR-0001/0004, FR-E01/E02/E03).

Generates a small synthetic source with ffmpeg lavfi and verifies exact
segment extraction (±1 frame), fps normalization, fit validation and decode
error handling. Skipped entirely when ffmpeg/ffprobe are not available.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

from videoomatic.trimmer import extract_segment

_HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


@unittest.skipUnless(_HAVE_FFMPEG, "ffmpeg/ffprobe required")
class TestExtractSegment(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        # 10s, 640x360 @ 30fps, with audio so MediaInfo.has_audio is true
        subprocess.run([
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=duration=10:r=30:size=640x360",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
            "-c:v", "libx264", "-c:a", "aac", "-shortest",
            str(cls.dir / "source.mp4"),
        ], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_segment_exact_duration(self):
        # 3s from offset 2s @30fps → 90 frames ±1
        frames = list(extract_segment(self.dir / "source.mp4", 2.0, 3.0))
        self.assertGreaterEqual(len(frames), 89)
        self.assertLessEqual(len(frames), 91)
        self.assertEqual(frames[0].shape, (360, 640, 3))
        self.assertEqual(frames[0].dtype, np.uint8)

    def test_zero_offset_full_range(self):
        frames = list(extract_segment(self.dir / "source.mp4", 0.0, 2.0))
        self.assertGreaterEqual(len(frames), 59)
        self.assertLessEqual(len(frames), 61)

    def test_fps_normalization(self):
        # 30fps source requested at 24fps → 3s = 72 frames ±1
        frames = list(extract_segment(self.dir / "source.mp4", 1.0, 3.0, fps=24))
        self.assertGreaterEqual(len(frames), 71)
        self.assertLessEqual(len(frames), 73)

    def test_segment_beyond_source_raises(self):
        with self.assertRaises(ValueError):
            extract_segment(self.dir / "source.mp4", 8.0, 5.0)  # 8+5=13 > 10

    def test_negative_start_raises(self):
        with self.assertRaises(ValueError):
            extract_segment(self.dir / "source.mp4", -0.5, 2.0)

    def test_non_positive_duration_raises(self):
        with self.assertRaises(ValueError):
            extract_segment(self.dir / "source.mp4", 0.0, 0.0)

    def test_missing_source_raises(self):
        with self.assertRaises(FileNotFoundError):
            extract_segment(self.dir / "missing.mp4", 0.0, 1.0)

    def test_streaming_lazy(self):
        # the generator must not read everything eagerly
        gen = extract_segment(self.dir / "source.mp4", 0.0, 1.0)
        first = next(gen)
        self.assertEqual(first.shape, (360, 640, 3))
        gen.close()


if __name__ == "__main__":
    unittest.main()
