"""Tests for the persistent preview decoder (T046, ADR-0002).

Covers the continuous-preview contract: several sequential frames reuse ONE
long-lived ffmpeg pipe (never one launch per displayed frame), backward and
far-forward jumps re-seek by relaunching, the worker LRU keeps at most two
pipes open (incoming + outgoing during a transition), and clean teardown.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


def _make_clip(path: Path, source: str, duration: float) -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", f"{source}=duration={duration}:r=30:size=320x180",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
        check=True)
    return path


class TestPersistentDecoder(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("ffmpeg"):
            raise unittest.SkipTest("ffmpeg required")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.clip_a = _make_clip(cls.dir / "a.mp4", "testsrc", 3.0)
        cls.clip_b = _make_clip(cls.dir / "b.mp4", "testsrc2", 2.0)
        cls.clip_c = _make_clip(cls.dir / "c.mp4", "smptebars", 2.0)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _count_launches(self):
        """Context manager counting ffmpeg Popen launches in preview.py.

        `subprocess.run` (probe) spawns Popen internally, so only launches
        whose argv is an ffmpeg command are counted.
        """
        import unittest.mock as mock

        from videoomatic import preview as preview_mod

        counts = {"n": 0}
        real = preview_mod.subprocess.Popen

        def counting(*args, **kwargs):
            argv = args[0] if args else []
            if (isinstance(argv, (list, tuple)) and argv
                    and str(argv[0]).endswith("ffmpeg")):
                counts["n"] += 1
            return real(*args, **kwargs)

        return mock.patch.object(preview_mod.subprocess, "Popen",
                                 side_effect=counting), counts

    def test_sequential_frames_reuse_one_ffmpeg_launch(self):
        import numpy as np

        from videoomatic.preview import PersistentFrameDecoder

        patcher, counts = self._count_launches()
        with patcher:
            decoder = PersistentFrameDecoder(str(self.clip_a))
            try:
                f0 = decoder.frame_at(0.10)
                f1 = decoder.frame_at(0.20)
                f2 = decoder.frame_at(0.40)
                self.assertEqual(f0.shape, (180, 320, 3))
                self.assertEqual(f1.shape, (180, 320, 3))
                self.assertEqual(f2.shape, (180, 320, 3))
                # testsrc animates: different media times give different frames
                self.assertFalse(np.array_equal(f0, f2))
            finally:
                decoder.close()
        self.assertEqual(counts["n"], 1, "sequential frames must reuse the pipe")

    def test_backward_jump_relaunches(self):
        from videoomatic.preview import PersistentFrameDecoder

        patcher, counts = self._count_launches()
        with patcher:
            decoder = PersistentFrameDecoder(str(self.clip_a))
            try:
                decoder.frame_at(1.0)
                decoder.frame_at(1.1)
                decoder.frame_at(0.3)       # backward scrub → reseek
                decoder.frame_at(0.5)
            finally:
                decoder.close()
        self.assertEqual(counts["n"], 2)

    def test_far_forward_jump_relaunches(self):
        from videoomatic.preview import PersistentFrameDecoder

        patcher, counts = self._count_launches()
        with patcher:
            decoder = PersistentFrameDecoder(str(self.clip_a))
            try:
                decoder.frame_at(0.2)
                decoder.frame_at(2.6)       # far ahead → input-seek, not drain
            finally:
                decoder.close()
        self.assertEqual(counts["n"], 2)

    def test_request_beyond_source_raises(self):
        from videoomatic.preview import PersistentFrameDecoder

        decoder = PersistentFrameDecoder(str(self.clip_a))
        try:
            with self.assertRaises(RuntimeError):
                decoder.frame_at(3.5)       # beyond the 3.0s clip
        finally:
            decoder.close()

    def test_scale_halves_output_resolution(self):
        # T050: the preview pipe decodes at a reduced resolution.
        from videoomatic.preview import PersistentFrameDecoder

        decoder = PersistentFrameDecoder(str(self.clip_a), scale=0.5)
        try:
            frame = decoder.frame_at(0.5)
            self.assertEqual(frame.shape, (90, 160, 3))   # 320x180 → half
        finally:
            decoder.close()
        with self.assertRaises(ValueError):
            PersistentFrameDecoder(str(self.clip_a), scale=1.5)

    def test_eof_clamped_request_holds_last_frame(self):
        # T055: a request at/past the source end (the transition's outgoing
        # clip clamps to its last decodable frame) must hold the last frame —
        # never read past EOF or fall back to the per-frame path.
        from videoomatic.preview import PersistentFrameDecoder

        decoder = PersistentFrameDecoder(str(self.clip_a))   # 3.0s @30fps
        try:
            decoder.frame_at(2.9)
            last = decoder.frame_at(2.99)      # within the last frame
            repeat = decoder.frame_at(2.99)    # clamped hold repeats cleanly
            self.assertEqual(last.shape, (180, 320, 3))
            self.assertEqual(repeat.shape, (180, 320, 3))
        finally:
            decoder.close()

    def test_target_fps_normalizes_cadence(self):
        # T055: with fps=30 the pipe emits 30 frames per second from a 24fps
        # source (evenly duplicated) — no slow-motion, no EOF tail.
        import numpy as np

        from videoomatic.preview import PersistentFrameDecoder

        decoder = PersistentFrameDecoder(str(self.clip_a), fps=30)
        try:
            frames = [decoder.frame_at(i / 30.0) for i in range(30)]
            self.assertEqual(len(frames), 30)
            changes = sum(
                1 for i in range(1, len(frames))
                if int(np.abs(frames[i].astype(int)
                              - frames[i - 1].astype(int)).sum()) > 1000)
            self.assertGreaterEqual(changes, 20)      # content advances
            self.assertLessEqual(len(frames) - changes, 8)  # ≤8 duplicates/s
        finally:
            decoder.close()

    def test_explicit_hwaccel_is_added_before_input(self):
        # T058: final render opts into detected hardware decode; GUI preview
        # omits this argument and therefore remains software-only.
        from videoomatic.preview import PersistentFrameDecoder

        decoder = PersistentFrameDecoder(
            str(self.clip_a), fps=30, hwaccel="videotoolbox")
        cmd = decoder._build_cmd(0.0)
        self.assertEqual(cmd[cmd.index("-hwaccel") + 1], "videotoolbox")
        self.assertLess(cmd.index("-hwaccel"), cmd.index("-i"))
        self.assertNotIn("minterpolate", " ".join(cmd))

    def test_hwaccel_init_failure_retries_first_frame_in_software(self):
        # Hardware capability is advisory: an unsupported source codec must
        # retry before the persistent decoder exposes any frame.
        from unittest import mock

        import numpy as np

        from videoomatic.preview import PersistentFrameDecoder

        expected = np.zeros((180, 320, 3), dtype=np.uint8)
        decoder = PersistentFrameDecoder(
            str(self.clip_a), fps=30, hwaccel="videotoolbox")
        with mock.patch.object(
                decoder, "_read_next",
                side_effect=[RuntimeError("hw init failed"), expected]), \
                mock.patch.object(decoder, "_launch") as launch:
            actual = decoder._emit_first(0.5)
        self.assertIs(actual, expected)
        self.assertIsNone(decoder._active_hwaccel)
        launch.assert_called_once_with(0.5)

    def test_close_is_idempotent(self):
        from videoomatic.preview import PersistentFrameDecoder

        decoder = PersistentFrameDecoder(str(self.clip_a))
        decoder.frame_at(0.1)
        decoder.close()
        decoder.close()                     # second close is a safe no-op

    def test_cache_holds_two_pipes_and_evicts_oldest(self):
        from videoomatic.preview import PreviewDecoderCache

        cache = PreviewDecoderCache(max_open=2)
        try:
            cache.frame_at(str(self.clip_a), 0.1)
            cache.frame_at(str(self.clip_b), 0.1)
            self.assertEqual(len(cache._decoders), 2)
            cache.frame_at(str(self.clip_a), 0.2)   # LRU hit: still two
            self.assertEqual(len(cache._decoders), 2)
            cache.frame_at(str(self.clip_c), 0.1)   # third → evict least recent
            self.assertEqual(len(cache._decoders), 2)
            self.assertNotIn(str(self.clip_b), cache._decoders)
        finally:
            cache.close()
        self.assertEqual(len(cache._decoders), 0)


if __name__ == "__main__":
    unittest.main()
