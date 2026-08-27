"""Tests for videoomatic.analysis (Phase E, T024; FR-E13/E19).

Pure metrics are always tested; full analysis integration runs on real
synthetic audio (librosa + ffmpeg) and skips gracefully when the backend or
ffmpeg is unavailable.
"""

import os
import statistics
import tempfile
import unittest
from pathlib import Path

import numpy as np

from videoomatic.analysis import (
    backend_signature,
    bpm_from_beats,
    normalize_beat_grid,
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


def make_tone(path: Path, freq: float, duration_sec: float, sr: int = 48000) -> None:
    """Fixed-frequency PCM WAV (deterministic size for in-place swap tests)."""
    import wave

    t = np.arange(int(sr * duration_sec)) / sr
    y = 0.5 * np.sin(2 * np.pi * freq * t)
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
        self.assertEqual(len(env), 2)               # one bucket per sample
        self.assertTrue(all(0.0 <= v <= 1.0 for v in env))

    def test_more_samples_than_buckets_caps_at_points(self):
        # PR #13 review: floor-division never exceeds the contract limit.
        self.assertEqual(len(waveform_envelope([1.0] * 700, points=512)), 512)
        self.assertEqual(len(waveform_envelope([1.0] * 70000, points=512)), 512)
        self.assertEqual(len(waveform_envelope([1.0] * 1024, points=512)), 512)

    def test_remainder_tail_peak_is_not_dropped(self):
        signal = [0.0] * 512 + [1.0]
        envelope = waveform_envelope(signal, points=512)
        self.assertEqual(len(envelope), 512)
        self.assertEqual(max(envelope), 1.0)


class TestBackendSignature(unittest.TestCase):
    def test_broken_backend_not_announced_by_shallow_import(self):
        # PR #13 review: an importable-but-broken librosa (numba runtime
        # failure on 3.14) must NOT be announced as available.
        import unittest.mock as mock

        import videoomatic.analysis as analysis

        class BrokenLibrosa:
            __version__ = "9.9.9"

            def load(self, *args, **kwargs):
                raise RuntimeError("cannot cache function ... no locator available")

            def util(self):
                raise AssertionError("must not reach example_audio_file")

        analysis.backend_signature.cache_clear()
        try:
            with mock.patch.dict("sys.modules", {"librosa": BrokenLibrosa()}):
                backend, _ = analysis.backend_signature()
            self.assertNotEqual(backend, "librosa")
        finally:
            analysis.backend_signature.cache_clear()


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

    def test_probe_failure_returns_full_range_fallback(self):
        # P3 / FR-E39: a failed ffprobe must not raise; the auto cue then keeps
        # the selected range as-is (full-range low-confidence analysis).
        import unittest.mock as mock

        with mock.patch("videoomatic.analysis.probe_audio_info",
                        return_value=None):
            analysis = analyze_audio(self.clicks)
        self.assertEqual(analysis.backend, "none")
        self.assertEqual(analysis.audible_start_sec, 0.0)
        self.assertEqual(analysis.audible_end_sec, 0.0)

    def test_no_backend_returns_full_range_fallback(self):
        # P3 / FR-E39: absent BPM backend degrades to full-range, not a crash.
        import unittest.mock as mock

        with mock.patch("videoomatic.analysis.backend_signature",
                        return_value=("none", "")):
            analysis = analyze_audio(self.clicks)
        self.assertEqual(analysis.backend, "none")
        self.assertEqual(analysis.audible_start_sec, 0.0)
        self.assertEqual(analysis.audible_end_sec, analysis.duration_sec)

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

    def test_in_place_content_replacement_invalidates_cache(self):
        # PR #13 review: the fingerprint is CONTENT, not path/size/mtime.
        # Regenerate the same path with a different tone (identical size) and
        # restore mtime → the fingerprint must change and the cache miss.
        import os as _os

        src = self.dir / "swap.wav"
        make_tone(src, 300.0, 2.0)
        with tempfile.TemporaryDirectory() as tmp:
            first = analyze_audio(src, cache_dir=tmp)
            stat_before = src.stat()
            make_tone(src, 400.0, 2.0)                       # same size, new content
            _os.utime(src, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
            second = analyze_audio(src, cache_dir=tmp)
            self.assertEqual(src.stat().st_size, stat_before.st_size)
            self.assertEqual(src.stat().st_mtime_ns, stat_before.st_mtime_ns)
            self.assertNotEqual(first.source_fingerprint, second.source_fingerprint)
            self.assertEqual(len(os.listdir(tmp)), 2)        # two cache entries

    def test_runtime_detection_failure_degrades_not_crashes(self):
        # PR #13 review: backend importable but detection raises at runtime →
        # low-confidence analysis, never a hard crash.
        import unittest.mock as mock

        with mock.patch("videoomatic.analysis.detect_beat_info",
                        side_effect=RuntimeError("numba: cannot cache function")):
            analysis = analyze_audio(self.clicks)
        analysis.validate()
        self.assertIsNone(analysis.bpm)
        self.assertEqual(analysis.tempo_confidence, 0.0)
        self.assertEqual(analysis.beats_sec, ())

    def test_sine_low_confidence_never_fabricated(self):
        path = self.dir / "sine.wav"
        make_sine(path)
        analysis = analyze_audio(path)
        analysis.validate()
        # A steady sine has no beats: bpm must be None or low confidence,
        # never a confident beat grid.
        if analysis.bpm is not None:
            self.assertLess(analysis.tempo_confidence, 0.6)


class TestAudibleBoundsConservative(unittest.TestCase):
    """T074 (FR-E39 / SC-E35): conservative edge-silence detection.

    Real ffmpeg `silencedetect` on synthetic PCM; skips without ffmpeg.
    """

    @classmethod
    def setUpClass(cls):
        import shutil

        if not shutil.which("ffmpeg"):
            raise unittest.SkipTest("ffmpeg required")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @staticmethod
    def _wav(path: Path, y: "np.ndarray", sr: int = 48000) -> None:
        import wave

        y = np.clip(y, -1.0, 1.0)
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes((y * 32767).astype(np.int16).tobytes())

    @staticmethod
    def _sine(dur: float, amp: float = 0.5, freq: float = 440.0,
              sr: int = 48000) -> "np.ndarray":
        t = np.arange(int(sr * dur)) / sr
        return amp * np.sin(2 * np.pi * freq * t)

    def test_real_silence_trimmed_to_first_audio(self):
        # 1.0 s of true silence, then 2.0 s of tone -> start ~ 1.0 s.
        from videoomatic.analysis import audible_bounds

        y = np.concatenate([np.zeros(int(48000 * 1.0)), self._sine(2.0)])
        p = self.dir / "lead_silence.wav"
        self._wav(p, y)
        start, end = audible_bounds(p, 3.0)
        self.assertAlmostEqual(start, 1.0, delta=FRAME_SEC)   # within 1 frame
        self.assertAlmostEqual(end, 3.0, delta=FRAME_SEC)

    def test_soft_acappella_intro_preserved(self):
        # -50 dBFS intro (amp 10**(-50/20)) for 1.5 s, then full tone. The
        # conservative -55 dBFS floor must NOT trim the soft intro: audio from t=0.
        from videoomatic.analysis import audible_bounds

        intro = self._sine(1.5, amp=10 ** (-50 / 20))
        body = self._sine(1.5, amp=0.5)
        p = self.dir / "soft_intro.wav"
        self._wav(p, np.concatenate([intro, body]))
        start, end = audible_bounds(p, 3.0)
        self.assertAlmostEqual(start, 0.0, delta=FRAME_SEC)   # intro kept
        self.assertAlmostEqual(end, 3.0, delta=FRAME_SEC)

    def test_total_silence_falls_back_full_range(self):
        # A fully silent clip has no audible bounds -> keep the full range.
        from videoomatic.analysis import audible_bounds

        p = self.dir / "all_silence.wav"
        self._wav(p, np.zeros(int(48000 * 3.0)))
        start, end = audible_bounds(p, 3.0)
        self.assertEqual((start, end), (0.0, 3.0))

    def test_audio_from_t0_not_trimmed(self):
        from videoomatic.analysis import audible_bounds

        p = self.dir / "from_t0.wav"
        self._wav(p, self._sine(3.0))
        start, end = audible_bounds(p, 3.0)
        self.assertAlmostEqual(start, 0.0, delta=FRAME_SEC)
        self.assertAlmostEqual(end, 3.0, delta=FRAME_SEC)

    def test_interior_pause_kept(self):
        # 0.3 s gap < SILENCE_MIN_DUR_SEC (0.5 s): interior pause is NOT trimmed.
        from videoomatic.analysis import audible_bounds

        y = np.concatenate([self._sine(0.5),
                            np.zeros(int(48000 * 0.3)),
                            self._sine(0.5)])
        p = self.dir / "interior_pause.wav"
        self._wav(p, y)
        start, end = audible_bounds(p, 1.3)
        self.assertAlmostEqual(start, 0.0, delta=FRAME_SEC)
        self.assertAlmostEqual(end, 1.3, delta=FRAME_SEC)

    def test_short_leading_silence_below_threshold_kept(self):
        # 0.3 s leading silence < 0.5 s min duration: must NOT be trimmed.
        from videoomatic.analysis import audible_bounds

        y = np.concatenate([np.zeros(int(48000 * 0.3)), self._sine(2.7)])
        p = self.dir / "short_lead.wav"
        self._wav(p, y)
        start, end = audible_bounds(p, 3.0)
        self.assertAlmostEqual(start, 0.0, delta=FRAME_SEC)
        self.assertAlmostEqual(end, 3.0, delta=FRAME_SEC)

    def test_long_leading_silence_at_threshold_trimmed(self):
        # 0.8 s leading silence >= 0.5 s min duration: trimmed to ~0.8 s.
        from videoomatic.analysis import audible_bounds

        y = np.concatenate([np.zeros(int(48000 * 0.8)), self._sine(2.2)])
        p = self.dir / "long_lead.wav"
        self._wav(p, y)
        start, end = audible_bounds(p, 3.0)
        self.assertAlmostEqual(start, 0.8, delta=FRAME_SEC)
        self.assertAlmostEqual(end, 3.0, delta=FRAME_SEC)

    def test_audible_bounds_in_range_trims_window_silence(self):
        # P1: a selected range that *begins inside* silence is cleaned, not just
        # the file edges. silence_intervals lists a 1.0-1.5 s gap; a window that
        # starts at 1.2 s (inside the gap) must shift its audible start to 1.5 s.
        from videoomatic.analysis import audible_bounds_in_range
        from videoomatic.models import AudioAnalysis

        analysis = AudioAnalysis(
            duration_sec=3.0,
            sample_rate=48000,
            audible_start_sec=0.0,
            audible_end_sec=3.0,
            silence_intervals=((1.0, 1.5),),
            backend="librosa",
            backend_version="test",
            source_fingerprint="fp",
            analysis_version="e-7",
        )
        a, b = audible_bounds_in_range(analysis, 1.2, 3.0)
        self.assertAlmostEqual(a, 1.5, delta=FRAME_SEC)
        self.assertAlmostEqual(b, 3.0, delta=FRAME_SEC)
        # No silence_intervals captured -> unknown interior silence, so the
        # selected range is returned unchanged (clamped to file audible bounds).
        from dataclasses import replace as _replace

        analysis2 = _replace(analysis, silence_intervals=())
        a2, b2 = audible_bounds_in_range(analysis2, 1.2, 3.0)
        self.assertAlmostEqual(a2, 1.2, delta=FRAME_SEC)
        self.assertAlmostEqual(b2, 3.0, delta=FRAME_SEC)


if __name__ == "__main__":
    unittest.main()


class TestAnalyzeSources(unittest.TestCase):
    """ADR-0008/T024a: N-track coordinator — per-source cached analysis."""

    @classmethod
    def setUpClass(cls):
        import shutil

        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            raise unittest.SkipTest("ffmpeg/ffprobe required")
        if backend_signature()[0] == "none":
            raise unittest.SkipTest("no BPM backend installed (librosa/aubio)")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        make_click_track(cls.dir / "a.wav", bpm=124.0, duration_sec=4.0)
        make_click_track(cls.dir / "b.wav", bpm=128.0, duration_sec=4.0)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _project(self, *paths):
        from videoomatic.models import (ClipConfig, OverlayConfig, Project,
                                        TransitionConfig, VoiceOverConfig)

        return Project(
            name="nt", sources=[ClipConfig(source_path=str(p), duration_sec=4.0)
                                for p in paths],
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(), voice_over=VoiceOverConfig())

    def test_two_decodable_tracks(self):
        from videoomatic.analysis import analyze_sources

        analyses = analyze_sources(self._project(self.dir / "a.wav",
                                                 self.dir / "b.wav"))
        self.assertEqual(len(analyses), 2)
        self.assertGreaterEqual(analyses[0].tempo_confidence, 0.5)

    def test_cached_per_source(self):
        from videoomatic.analysis import analyze_sources

        with tempfile.TemporaryDirectory() as tmp:
            first = analyze_sources(self._project(self.dir / "a.wav",
                                                  self.dir / "b.wav"),
                                    cache_dir=tmp)
            self.assertEqual(len(os.listdir(tmp)), 2)   # one entry per source
            second = analyze_sources(self._project(self.dir / "a.wav",
                                                   self.dir / "b.wav"),
                                     cache_dir=tmp)
            self.assertEqual(first, second)

    def test_requires_two_decodable_tracks(self):
        from videoomatic.analysis import analyze_sources

        silent = self.dir / "silent.wav"
        make_sine(silent, duration_sec=2.0)
        with self.assertRaises(ValueError):
            analyze_sources(self._project(silent))
class TestBpmFormula(unittest.TestCase):
    def test_bpm_is_sixty_over_median_seconds_per_beat(self):
        beats = tuple(i * 0.5 for i in range(8))
        self.assertEqual(bpm_from_beats(beats), 120.0)

    def test_half_tempo_is_doubled_and_grid_is_expanded(self):
        beats = tuple(round(i * (60.0 / 69.84), 6) for i in range(8))
        bpm = bpm_from_beats(beats)
        self.assertAlmostEqual(bpm, 139.68, places=2)
        normalized = normalize_beat_grid(beats, bpm)
        self.assertEqual(len(normalized), len(beats) * 2 - 1)
        intervals = [b - a for a, b in zip(normalized, normalized[1:])]
        self.assertAlmostEqual(60.0 / statistics.median(intervals), bpm,
                               places=2)

    def test_invalid_or_insufficient_grid_has_no_bpm(self):
        self.assertIsNone(bpm_from_beats(()))
        self.assertIsNone(bpm_from_beats((1.0,)))
