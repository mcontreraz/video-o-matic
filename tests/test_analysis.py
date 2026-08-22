"""Tests for videoomatic.analysis (Phase E, T024; FR-E13/E19).

Pure metrics are always tested; full analysis integration runs on real
synthetic audio (librosa + ffmpeg) and skips gracefully when the backend or
ffmpeg is unavailable.
"""

import os
import tempfile
import unittest
from pathlib import Path

import numpy as np

from videoomatic.analysis import (
    backend_signature,
    probe_loudness,
    tempo_confidence,
    waveform_envelope,
)
from videoomatic.analysis import analyze_audio

FRAME_SEC = 1.0 / 30.0   # SC-E10: cuts within one frame of the beat


def make_click_track(path: Path, bpm: float = 120.0, duration_sec: float = 4.0,
                     sr: int = 22050) -> None:
    """Metronomic click track: a decaying burst every beat."""
    import wave

    beat = 60.0 / bpm
    t = np.arange(int(sr * duration_sec)) / sr
    y = np.zeros_like(t)
    click_len = int(0.02 * sr)
    click = np.exp(-np.arange(click_len) / (0.005 * sr)) * 0.8
    pos = 0.0
    while pos < duration_sec:
        s = int(pos * sr)
        end = min(s + click_len, len(y))
        y[s:end] += click[:end - s]
        pos += beat
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((y * 32767).astype(np.int16).tobytes())


def make_sine(path: Path, duration_sec: float = 3.0, sr: int = 22050) -> None:
    import wave

    t = np.arange(int(sr * duration_sec)) / sr
    y = 0.5 * np.sin(2 * np.pi * 440 * t)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((y * 32767).astype(np.int16).tobytes())


class TestTempoConfidence(unittest.TestCase):
    def test_perfect_grid_scores_high(self):
        beats = tuple(round(i * 0.5, 3) for i in range(1, 21))
        self.assertGreater(tempo_confidence(beats), 0.9)

    def test_irregular_grid_scores_low(self):
        beats = (0.5, 1.0, 1.6, 2.1, 3.0, 3.4, 4.2, 5.0)
        self.assertLess(tempo_confidence(beats), 0.7)

    def test_few_beats_score_zero(self):
        self.assertEqual(tempo_confidence(()), 0.0)
        self.assertEqual(tempo_confidence((0.5, 1.0, 1.5)), 0.0)

    def test_bounds(self):
        beats = tuple(round(i * 0.5, 3) for i in range(1, 21))
        conf = tempo_confidence(beats)
        self.assertGreaterEqual(conf, 0.0)
        self.assertLessEqual(conf, 1.0)


class TestWaveformEnvelope(unittest.TestCase):
    def test_empty_is_empty(self):
        self.assertEqual(waveform_envelope([]), ())

    def test_normalized_and_bucketed(self):
        y = [0.0] * 100 + [1.0] * 100
        env = waveform_envelope(y, points=10)
        self.assertEqual(len(env), 10)
        self.assertAlmostEqual(max(env), 1.0)       # normalized
        self.assertEqual(min(env), 0.0)

    def test_fewer_samples_than_buckets(self):
        env = waveform_envelope([0.1, 0.2], points=512)
        self.assertLessEqual(len(env), 512)
        self.assertTrue(all(0.0 <= v <= 1.0 for v in env))


class TestProbeLoudness(unittest.TestCase):
    def test_sine_loudness(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sine.wav"
            make_sine(path)
            lufs, peak = probe_loudness(path)
            self.assertIsNotNone(lufs)
            self.assertIsNotNone(peak)
            self.assertLess(lufs, 0.0)              # below full scale
            self.assertGreater(peak, -60.0)         # audible
            self.assertLess(peak, 1.0)

    def test_missing_file_returns_none(self):
        self.assertEqual(probe_loudness(Path("/nonexistent/x.wav")), (None, None))


class TestAnalyzeAudio(unittest.TestCase):
    """Real-backend integration (skips when librosa/aubio or ffmpeg absent)."""

    @classmethod
    def setUpClass(cls):
        import shutil

        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            raise unittest.SkipTest("ffmpeg/ffprobe required")
        if backend_signature()[0] == "none":
            raise unittest.SkipTest("no BPM backend installed (librosa/aubio)")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.clicks = cls.dir / "clicks120.wav"
        make_click_track(cls.clicks, bpm=120.0)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_click_track_120bpm(self):
        analysis = analyze_audio(self.clicks)
        analysis.validate()
        self.assertIsNotNone(analysis.bpm)
        self.assertGreater(analysis.tempo_confidence, 0.5)   # metronomic grid
        # BPM ≈ 120 (music prior 90–160; halving lock is avoided).
        self.assertGreater(analysis.bpm, 100.0)
        self.assertLess(analysis.bpm, 135.0)
        # Real beat timestamps near the 0.5 s grid, within one frame (SC-E10).
        self.assertGreaterEqual(len(analysis.beats_sec), 4)
        for beat in analysis.beats_sec:
            nearest = round(beat / 0.5) * 0.5
            self.assertLess(abs(beat - nearest), FRAME_SEC)
        self.assertEqual(analysis.duration_sec, 4.0)
        self.assertEqual(analysis.sample_rate, 22050)
        self.assertEqual(len(analysis.waveform), 512)
        self.assertEqual(analysis.backend, "librosa")
        self.assertTrue(analysis.audible_end_sec <= 4.0)
        self.assertGreaterEqual(analysis.integrated_lufs, -60.0)

    def test_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            analyze_audio(self.dir / "missing.wav")

    def test_deterministic(self):
        a = analyze_audio(self.clicks)
        b = analyze_audio(self.clicks)
        self.assertEqual(a, b)

    def test_cache_hit_skips_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            analyze_audio(self.clicks, cache_dir=tmp)   # populate
            files = os.listdir(tmp)
            self.assertEqual(len(files), 1)
            self.assertIn("analysis-", files[0])
            self.assertIn(backend_signature()[0], files[0])
            import unittest.mock as mock
            with mock.patch("videoomatic.analysis.detect_beat_info",
                            side_effect=AssertionError("must hit cache")):
                cached = analyze_audio(self.clicks, cache_dir=tmp)
            self.assertIsNotNone(cached.bpm)

    def test_corrupt_cache_is_a_miss(self):
        with tempfile.TemporaryDirectory() as tmp:
            analyze_audio(self.clicks, cache_dir=tmp)
            cache_file = Path(tmp) / os.listdir(tmp)[0]
            cache_file.write_text("{not json")
            fresh = analyze_audio(self.clicks, cache_dir=tmp)   # recomputes
            self.assertIsNotNone(fresh.bpm)

    def test_sine_low_confidence_never_fabricated(self):
        path = self.dir / "sine.wav"
        make_sine(path)
        analysis = analyze_audio(path)
        analysis.validate()
        # A steady sine has no beats: bpm must be None or low confidence,
        # never a confident beat grid.
        if analysis.bpm is not None:
            self.assertLess(analysis.tempo_confidence, 0.6)


if __name__ == "__main__":
    unittest.main()
