"""Tests for videoomatic.bpm — beat snapping + detection wiring.

Detection itself is skipped when neither librosa nor aubio is installed;
snapping is pure and always tested.
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from videoomatic.bpm import detect_beat_info, snap_to_beat
from videoomatic.models import BeatInfo


class TestSnapToBeat(unittest.TestCase):
    def test_snaps_to_nearest(self):
        beats = (0.5, 1.0, 1.5, 2.0, 2.5)
        self.assertEqual(snap_to_beat(1.42, beats), 1.5)
        self.assertEqual(snap_to_beat(1.48, beats), 1.5)
        self.assertEqual(snap_to_beat(0.0, beats), 0.5)

    def test_empty_beats_returns_input(self):
        self.assertEqual(snap_to_beat(3.7, []), 3.7)
        self.assertEqual(snap_to_beat(3.7, ()), 3.7)

    def test_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            detect_beat_info("/nonexistent/audio.wav")

    def test_explicit_backend_never_silently_uses_another_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "audio.wav"
            audio.touch()
            aubio_result = BeatInfo(120.0, (0.5, 1.0), (0.5,))
            with (mock.patch("videoomatic.bpm._detect_librosa",
                             side_effect=RuntimeError("broken librosa")) as librosa,
                  mock.patch("videoomatic.bpm._detect_aubio",
                             return_value=aubio_result) as aubio):
                with self.assertRaises(RuntimeError):
                    detect_beat_info(audio, backend="librosa")
                aubio.assert_not_called()

                self.assertEqual(
                    detect_beat_info(audio, backend="aubio"), aubio_result)
                self.assertEqual(librosa.call_count, 1)
                aubio.assert_called_once()


if __name__ == "__main__":
    unittest.main()
