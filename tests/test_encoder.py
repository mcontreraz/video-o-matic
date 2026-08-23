"""Tests for videoomatic.encoder (Phase G, T032; spec E5, FR-E08).

Covers: rawvideo pipe → host codec + AAC from master.wav, atomic publish
(no `.tmp`), hw → software fallback (T031), cancellation cleanliness, and the
FrameWriter protocol (data-model).
"""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

from videoomatic.encoder import (
    FrameWriter,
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
         "stream=codec_name,codec_type,width,height,duration",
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
        self.assertAlmostEqual(float(video["duration"]), N / FPS, places=1)
        self.assertEqual(audio["codec_name"], "aac")
        self.assertEqual(tmp_left(self.dir), [])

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
        encode_frames(frame_factory(), str(self.audio), out,
                      width=W, height=H, fps=FPS, codec="h264_nonexistent_xyz")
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
        encode_frames(frames, str(self.audio), out,
                      width=W, height=H, fps=FPS, codec="h264_nonexistent_xyz")
        self.assertGreaterEqual(len(calls), 2)   # first pass + fallback pass

    def test_failed_encode_preserves_previous_output(self):
        # E5-3: a failed render leaves no .tmp and the previous MP4 survives.
        import unittest.mock as mock

        previous = self.dir / "previous.mp4"
        previous.write_bytes(b"PREVIOUS-OUTPUT")
        with mock.patch("videoomatic.encoder.preflight_encoder",
                        return_value=False):
            with self.assertRaises(RuntimeError):
                encode_frames(frame_factory(3), str(self.audio), previous,
                              width=W, height=H, fps=FPS,
                              codec="h264_nonexistent_xyz")
        self.assertEqual(previous.read_bytes(), b"PREVIOUS-OUTPUT")
        self.assertEqual(tmp_left(self.dir), [])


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

    def test_frame_size_mismatch_rejected(self):
        writer = FrameWriter(self.dir / "s.mp4", width=W, height=H, fps=FPS,
                             codec="libx264")
        try:
            with self.assertRaises(ValueError):
                writer.write(np.zeros((4, 4, 3), dtype=np.uint8))
        finally:
            writer.cancel()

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
