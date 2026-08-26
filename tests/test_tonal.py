"""Tests for P003a — tonal.py (key K-S, onsets, phrases, downbeats).

Covers:
- Krumhansl-Schmuckler key-profile correlation over synthetic chroma:
  a C-major arpeggio estimates C major, a C-minor one estimates C minor
- honest degradation: empty/non-finite chroma → low-confidence KeyEstimate
- onset/phrase/downbeat detection on real audio (librosa, lazy)
- analyze_audio integration fills key/onsets/phrases/downbeats
"""

import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

from videoomatic.models import KeyEstimate
from videoomatic.tonal import (
    chroma_mean_from_audio, detect_onsets, detect_phrase_boundaries,
    estimate_key, heuristic_downbeats,
)


def _arpeggio(path: Path, notes_hz: list[float], dur: float = 6.0,
              sr: int = 22050, note_sec: float = 1.5):
    """Sparse arpeggio: one sustained note every `note_sec` (clear onsets)."""
    t = np.arange(int(sr * dur)) / sr
    y = np.zeros_like(t)
    for i, freq in enumerate(notes_hz):
        s = int(i * note_sec * sr)
        e = int((i * note_sec + note_sec * 0.8) * sr)
        if e > len(y):
            break
        y[s:e] += 0.5 * np.sin(2 * np.pi * freq * t[s:e])
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((y * 30000).astype(np.int16).tobytes())


C_MAJOR = (261.63, 329.63, 392.00)      # C E G
C_MINOR = (261.63, 311.13, 392.00)      # C Eb G


class TestKeyEstimate(unittest.TestCase):
    def test_c_major_arpeggio_estimates_c_major(self):
        key = estimate_key([1.0, 0.0, 0.0, 0.0, 0.7, 0.0, 0.0, 0.8, 0.0, 0.0, 0.0, 0.0])
        self.assertEqual(key.tonic, "C")
        self.assertEqual(key.mode, "major")
        self.assertGreater(key.confidence, 0.5)

    def test_c_minor_profile_estimates_c_minor(self):
        key = estimate_key([1.0, 0.0, 0.0, 0.7, 0.0, 0.0, 0.0, 0.8, 0.0, 0.0, 0.0, 0.0])
        self.assertEqual(key.tonic, "C")
        self.assertEqual(key.mode, "minor")
        self.assertGreater(key.confidence, 0.5)

    def test_empty_chroma_is_honest_low_confidence(self):
        key = estimate_key([])
        self.assertIsNone(key.tonic)
        self.assertIsNone(key.mode)
        self.assertEqual(key.confidence, 0.0)

    def test_non_finite_chroma_is_honest(self):
        key = estimate_key([np.nan] * 12)
        self.assertIsNone(key.tonic)
        self.assertEqual(key.confidence, 0.0)

    def test_silent_chroma_is_honest(self):
        key = estimate_key([0.0] * 12)
        self.assertIsNone(key.tonic)
        self.assertEqual(key.confidence, 0.0)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
class TestTonalOnAudio(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from videoomatic.analysis import backend_signature
        except ImportError:  # pragma: no cover
            raise unittest.SkipTest("analysis unavailable")
        if backend_signature()[0] != "librosa":
            raise unittest.SkipTest("librosa backend required for tonal")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        _arpeggio(cls.dir / "cmajor.wav", list(C_MAJOR))
        _arpeggio(cls.dir / "cminor.wav", list(C_MINOR))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_chroma_mean_and_key_on_audio(self):
        chroma = chroma_mean_from_audio(self.dir / "cmajor.wav")
        self.assertIsNotNone(chroma)
        self.assertEqual(len(chroma), 12)
        key = estimate_key(chroma)
        self.assertEqual(key.tonic, "C")
        self.assertEqual(key.mode, "major")
        self.assertGreater(key.confidence, 0.3)

    def test_minor_audio_estimates_minor(self):
        chroma = chroma_mean_from_audio(self.dir / "cminor.wav")
        key = estimate_key(chroma)
        self.assertEqual(key.tonic, "C")
        self.assertEqual(key.mode, "minor")

    def test_onsets_detected(self):
        onsets = detect_onsets(self.dir / "cmajor.wav")
        self.assertGreaterEqual(len(onsets), 3)
        self.assertTrue(all(t >= 0.0 for t in onsets))

    def test_phrase_boundaries_honest(self):
        # Homogeneous arpeggio → no strong boundaries (may be () or sparse).
        boundaries = detect_phrase_boundaries(self.dir / "cmajor.wav")
        self.assertIsInstance(boundaries, tuple)

    def test_heuristic_downbeats(self):
        beats = (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0)
        self.assertEqual(heuristic_downbeats(beats), (0.5, 2.5))
        self.assertEqual(heuristic_downbeats(()), ())

    def test_analyze_audio_integration(self):
        from videoomatic.analysis import analyze_audio

        a = analyze_audio(self.dir / "cmajor.wav")
        self.assertEqual(a.key.tonic, "C")
        self.assertGreaterEqual(len(a.onsets_sec), 3)
        # Downbeats come from the detected beats (4/4 heuristic).
        self.assertGreaterEqual(len(a.downbeats_sec), 1)


if __name__ == "__main__":
    import wave  # noqa: F401 - used by helper above
    unittest.main()
