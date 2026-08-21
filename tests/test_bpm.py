"""Tests for videoomatic.bpm — beat snapping + detection wiring.

Detection itself is skipped when neither librosa nor aubio is installed;
snapping is pure and always tested.
"""

import unittest

from videoomatic.bpm import snap_to_beat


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
        from videoomatic.bpm import detect_beat_info
        with self.assertRaises(FileNotFoundError):
            detect_beat_info("/nonexistent/audio.wav")


if __name__ == "__main__":
    unittest.main()
