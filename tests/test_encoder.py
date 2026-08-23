"""Tests for videoomatic.encoder (Phase G, T032; spec E5, FR-E08).

Covers: rawvideo pipe → host codec + AAC from master.wav, atomic publish
(no `.tmp`), hw → software fallback (T031), cancellation cleanliness, and the
FrameWriter protocol (data-model).
"""

import json
import subprocess
import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path

import numpy as np

from videoomatic.encoder import (
    FrameWriter,
    _software_fallback,
    encode_frames,
    preflight_encoder,
)

W, H, FPS, N = 320, 180, 10, 12


def make_sine_wav(path: Path, freq: float = 440.0, duration: float = 1.0):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", f"sine=frequency={freq}:duration={duration}", str(path)],
        check=True)


def frame_factory(count: int = N):
    def frames():
        for i in range(count):
            frame = np.zeros((H, W, 3), dtype=np.uint8)
            frame[:, :, 0] = (i * 20) % 256
            yield frame
    return frames


def probe(path: Path) -> list[dict]:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_name,codec_type,width,height,duration,pix_fmt",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True)
    return json.loads(proc.stdout)["streams"]


def tmp_left(dir_path: Path) -> list[str]:
    return [p.name for p in dir_path.iterdir() if ".tmp" in p.name]


class TestEncodeFrames(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import shutil

        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            raise unittest.SkipTest("ffmpeg/ffprobe required")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.audio = cls.dir / "master.wav"
        make_sine_wav(cls.audio)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_encode_with_aac_audio(self):
        out = self.dir / "mix.mp4"
        encode_frames(frame_factory(), str(self.audio), out,
                      width=W, height=H, fps=FPS)
        streams = probe(out)
        video = next(s for s in streams if s["codec_type"] == "video")
        audio = next(s for s in streams if s["codec_type"] == "audio")
        self.assertIn(video["codec_name"], ("h264", "hevc", "h265"))
        self.assertEqual(video["width"], W)
        self.assertEqual(video["height"], H)
        self.assertEqual(video["pix_fmt"], "yuv420p")
        self.assertAlmostEqual(float(video["duration"]), N / FPS, places=1)
        self.assertEqual(audio["codec_name"], "aac")
        self.assertAlmostEqual(float(audio["duration"]), N / FPS, places=1)
        self.assertEqual(tmp_left(self.dir), [])

    def test_long_audio_is_trimmed_to_video_clock(self):
        audio = self.dir / "long.wav"
        make_sine_wav(audio, duration=2.0)
        out = self.dir / "long_audio.mp4"
        encode_frames(frame_factory(10), str(audio), out,
                      width=W, height=H, fps=FPS)
        streams = probe(out)
        video = next(s for s in streams if s["codec_type"] == "video")
        mixed_audio = next(s for s in streams if s["codec_type"] == "audio")
        self.assertAlmostEqual(float(video["duration"]), 1.0, places=1)
        self.assertAlmostEqual(float(mixed_audio["duration"]), 1.0, places=1)

    def test_video_only_without_audio(self):
        out = self.dir / "video_only.mp4"
        encode_frames(frame_factory(5), None, out, width=W, height=H, fps=FPS)
        streams = probe(out)
        self.assertEqual(len(streams), 1)
        self.assertEqual(streams[0]["codec_type"], "video")
        self.assertEqual(tmp_left(self.dir), [])

    def test_software_fallback_on_failing_codec(self):
        # T031: a bogus preferred codec fails → the pass re-runs with libx264.
        out = self.dir / "fallback.mp4"
        with mock.patch("videoomatic.hardware.resolve_codec",
                        return_value="h264_nonexistent_xyz"):
            encode_frames(frame_factory(), str(self.audio), out,
                          width=W, height=H, fps=FPS,
                          codec="h264_nonexistent_xyz")
        video = next(s for s in probe(out) if s["codec_type"] == "video")
        self.assertEqual(video["codec_name"], "h264")   # libx264 produced it
        self.assertEqual(tmp_left(self.dir), [])

    def test_fallback_reruns_frame_factory(self):
        calls = []

        def frames():
            calls.append(1)
            for i in range(N):
                yield np.full((H, W, 3), i, dtype=np.uint8)

        out = self.dir / "rerun.mp4"
        with mock.patch("videoomatic.hardware.resolve_codec",
                        return_value="h264_nonexistent_xyz"):
            encode_frames(frames, str(self.audio), out,
                          width=W, height=H, fps=FPS,
                          codec="h264_nonexistent_xyz")
        self.assertGreaterEqual(len(calls), 2)   # first pass + fallback pass

    def test_failed_encode_preserves_previous_output(self):
        # E5-3: a failed render leaves no .tmp and the previous MP4 survives.
        previous = self.dir / "previous.mp4"
        previous.write_bytes(b"PREVIOUS-OUTPUT")
        with mock.patch("videoomatic.hardware.resolve_codec",
                        return_value="h264_nonexistent_xyz"), \
             mock.patch("videoomatic.encoder.preflight_encoder",
                        return_value=False):
            with self.assertRaises(RuntimeError):
                encode_frames(frame_factory(3), str(self.audio), previous,
                              width=W, height=H, fps=FPS,
                              codec="h264_nonexistent_xyz")
        self.assertEqual(previous.read_bytes(), b"PREVIOUS-OUTPUT")
        self.assertEqual(tmp_left(self.dir), [])

    def test_one_shot_iterator_is_rejected_before_encode(self):
        out = self.dir / "one_shot.mp4"
        frames = frame_factory(2)()
        with self.assertRaisesRegex(TypeError, "callable or re-iterable"):
            encode_frames(frames, None, out, width=W, height=H, fps=FPS)
        self.assertFalse(out.exists())

    def test_explicit_platform_codec_is_resolved(self):
        import videoomatic.hardware as hardware

        out = self.dir / "resolved.mp4"
        with mock.patch("videoomatic.hardware.resolve_codec",
                        wraps=hardware.resolve_codec) as resolve:
            encode_frames(frame_factory(2), None, out, width=W, height=H,
                          fps=FPS, codec="h264_videotoolbox")
        resolve.assert_called_once()
        self.assertTrue(out.exists())

    def test_hevc_uses_matching_software_family(self):
        self.assertEqual(_software_fallback("hevc_videotoolbox"), "libx265")
        self.assertEqual(_software_fallback("h264_nvenc"), "libx264")


class TestFrameWriter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import shutil

        if not (shutil.which("ffmpeg")):
            raise unittest.SkipTest("ffmpeg required")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_protocol_write_close_publish(self):
        out = self.dir / "w.mp4"
        writer = FrameWriter(out, width=W, height=H, fps=FPS, codec="libx264")
        for i in range(N):
            writer.write(np.full((H, W, 3), i, dtype=np.uint8))
        writer.close()
        published = writer.publish()          # atomic rename after close
        self.assertEqual(published, str(out))
        self.assertTrue(out.exists())
        self.assertEqual(tmp_left(self.dir), [])

    def test_cancel_leaves_no_tmp_and_no_output(self):
        out = self.dir / "c.mp4"
        writer = FrameWriter(out, width=W, height=H, fps=FPS, codec="libx264")
        writer.write(np.zeros((H, W, 3), dtype=np.uint8))
        writer.cancel()
        self.assertFalse(out.exists())
        self.assertEqual(tmp_left(self.dir), [])
        self.assertIsNone(writer.publish())

    def test_publish_before_close_is_rejected(self):
        out = self.dir / "early.mp4"
        writer = FrameWriter(out, width=W, height=H, fps=FPS,
                             codec="libx264")
        try:
            writer.write(np.zeros((H, W, 3), dtype=np.uint8))
            with self.assertRaisesRegex(RuntimeError, "before close"):
                writer.publish()
        finally:
            writer.cancel()
        self.assertFalse(out.exists())
        self.assertEqual(tmp_left(self.dir), [])

    def test_frame_size_mismatch_rejected(self):
        writer = FrameWriter(self.dir / "s.mp4", width=W, height=H, fps=FPS,
                             codec="libx264")
        try:
            with self.assertRaises(ValueError):
                writer.write(np.zeros((4, 4, 3), dtype=np.uint8))
        finally:
            writer.cancel()

    def test_frame_dtype_mismatch_rejected(self):
        writer = FrameWriter(self.dir / "dtype.mp4", width=W, height=H,
                             fps=FPS, codec="libx264")
        try:
            with self.assertRaisesRegex(ValueError, "uint8 BGR"):
                writer.write(np.zeros((H, W, 3), dtype=np.float32))
        finally:
            writer.cancel()

    def test_frame_layout_mismatch_rejected(self):
        writer = FrameWriter(self.dir / "layout.mp4", width=W, height=H,
                             fps=FPS, codec="libx264")
        try:
            with self.assertRaisesRegex(ValueError, "uint8 BGR"):
                writer.write(np.zeros((H, W, 4), dtype=np.uint8))
        finally:
            writer.cancel()

    def test_odd_dimensions_rejected_before_process_start(self):
        with mock.patch("videoomatic.encoder.subprocess.Popen") as popen:
            with self.assertRaisesRegex(ValueError, "positive even"):
                FrameWriter(self.dir / "odd.mp4", width=321, height=H,
                            fps=FPS, codec="libx264")
        popen.assert_not_called()

    def test_close_timeout_kills_process_and_cleans_tmp(self):
        process = mock.Mock()
        process.stdin = mock.Mock()
        process.stderr = mock.Mock()
        process.poll.return_value = None
        process.communicate.side_effect = [
            subprocess.TimeoutExpired("ffmpeg", 30),
            (b"", b"stuck encoder"),
        ]
        out = self.dir / "timeout.mp4"
        with mock.patch("videoomatic.encoder.subprocess.Popen",
                        return_value=process):
            writer = FrameWriter(out, width=W, height=H, fps=FPS,
                                 codec="libx264")
        writer.tmp_path.write_bytes(b"partial")
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            writer.close()
        process.kill.assert_called_once()
        self.assertFalse(writer.tmp_path.exists())

    def test_write_after_close_rejected(self):
        writer = FrameWriter(self.dir / "a.mp4", width=W, height=H, fps=FPS,
                             codec="libx264")
        writer.write(np.zeros((H, W, 3), dtype=np.uint8))
        writer.close()
        with self.assertRaises(RuntimeError):
            writer.write(np.zeros((H, W, 3), dtype=np.uint8))

    def test_context_manager_exception_cancels(self):
        out = self.dir / "ctx.mp4"
        with self.assertRaises(RuntimeError):
            with FrameWriter(out, width=W, height=H, fps=FPS,
                             codec="libx264") as writer:
                writer.write(np.zeros((H, W, 3), dtype=np.uint8))
                raise RuntimeError("boom")
        self.assertFalse(out.exists())
        self.assertEqual(tmp_left(self.dir), [])

    def test_preflight_encoder(self):
        self.assertTrue(preflight_encoder("libx264"))
        self.assertFalse(preflight_encoder("no_such_encoder_xyz"))


if __name__ == "__main__":
    unittest.main()
