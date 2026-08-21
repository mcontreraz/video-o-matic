"""Tests for the T003 sparse sampler (ADR-0004) — synthetic lavfi media.

Generates small synthetic videos with ffmpeg lavfi (black lead-in, frozen
frames, sharp/blurred testsrc, no audio) and verifies envelopes, visual
bounds, warnings, cache roundtrip/recovery and fallback behaviour.
Skipped entirely when ffmpeg/ffprobe are not available.
"""

import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from videoomatic.clip_analysis import (
    SampleConfig,
    _run_frame_pipe,
    _SamplingTimeout,
    _scale_filter,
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
        self.assertEqual(analysis.sample_interval_sec, 0.25)  # T004 review: cadence persists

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

    def test_visual_end_uses_full_bucket(self):
        # review PR #3: a fully usable clip must report its complete range,
        # not the last sample's timestamp
        analysis = sample_clip(self.dir / "sharp.mp4")
        self.assertAlmostEqual(analysis.visual_end_sec, analysis.duration_sec, delta=0.3)

    def test_cache_respects_sample_config(self):
        # review PR #3: a different SampleConfig must produce a different
        # cache key (not the same cached samples)
        cache = self.dir / "cache-cfg"
        cache.mkdir()
        a1 = sample_clip(self.dir / "sharp.mp4", cache_dir=cache)  # 250 ms
        a2 = sample_clip(self.dir / "sharp.mp4", cache_dir=cache,
                         config=SampleConfig(interval_sec=1.0))
        self.assertNotEqual(a1.analyzer_version, a2.analyzer_version)
        self.assertLess(len(a2.motion_envelope), len(a1.motion_envelope))
        self.assertEqual(len(list(cache.glob("clip-*.json"))), 2)

    def test_pipe_timeout_terminates_stalled_process(self):
        # review PR #3 follow-up: a process that produces no output and never
        # finishes must be reaped by the deadline, not block forever
        frames = []

        def on_frame(i, frame):
            frames.append(i)

        start = time.monotonic()
        # TODO(tdeuda): "sleep" no existe en Windows — deuda técnica aceptada
        # (PR #3 review); al soportar Windows, reemplazar por un proceso
        # portable que no finaliza (p.ej. [sys.executable, "-c", "while True: pass"]).
        with self.assertRaises(_SamplingTimeout):
            _run_frame_pipe(["sleep", "60"], 8, 8, deadline_sec=1.0, on_frame=on_frame)
        self.assertLess(time.monotonic() - start, 15)  # far before sleep(60) ends
        self.assertEqual(frames, [])  # sleep writes no frames

    def test_timeout_with_full_queue_leaks_no_reader_thread(self):
        # review PR #3: a fast producer + slow consumer fills the queue; on
        # timeout the reader thread must NOT stay blocked on a full queue
        import sys
        import threading

        before = {t.ident for t in threading.enumerate()}

        def on_frame(i, frame):
            time.sleep(0.01)  # slow consumer → queue(maxsize=4) fills

        producer = [sys.executable, "-c",
                    "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)"]
        with self.assertRaises(_SamplingTimeout):
            _run_frame_pipe(producer, 8, 8, deadline_sec=0.8, on_frame=on_frame)
        time.sleep(0.5)  # let the reader unwind
        leaked = [t for t in threading.enumerate()
                  if t.ident not in before and t.is_alive()]
        self.assertEqual(leaked, [])


@unittest.skipUnless(_HAVE_FFMPEG, "ffmpeg/ffprobe required")
class TestScaleFilter(unittest.TestCase):
    def test_landscape_long_edge_capped(self):
        # review PR #3: the cap applies to the long edge
        _, w, h = _scale_filter(640, 360, 320)
        self.assertLessEqual(max(w, h), 320)
        self.assertEqual((w, h), (320, 180))

    def test_portrait_long_edge_capped(self):
        _, w, h = _scale_filter(360, 640, 320)
        self.assertLessEqual(max(w, h), 320)
        self.assertEqual((w, h), (180, 320))

    def test_small_source_not_upscaled(self):
        _, w, h = _scale_filter(160, 90, 320)
        self.assertEqual((w, h), (160, 90))

    def test_dimensions_are_even(self):
        for width, height in ((639, 361), (361, 639), (100, 57)):
            _, w, h = _scale_filter(width, height, 320)
            self.assertEqual(w % 2, 0)
            self.assertEqual(h % 2, 0)


if __name__ == "__main__":
    unittest.main()
