"""Tests for videoomatic.geometry — aspect math and reframing boxes."""

import unittest

from videoomatic.geometry import (
    center_crop_box,
    contain_scale,
    cover_crop_box,
    short_crop_from_16_9,
)


class TestContainScale(unittest.TestCase):
    def test_identity(self):
        scale, ox, oy = contain_scale(1920, 1080, 1920, 1080)
        self.assertAlmostEqual(scale, 1.0)
        self.assertEqual((ox, oy), (0, 0))

    def test_letterbox_centered(self):
        # 4:3 source into 16:9 frame → bars left/right (pillarbox), centered
        scale, ox, oy = contain_scale(1600, 1200, 1920, 1080)
        self.assertAlmostEqual(scale, 0.9)
        self.assertEqual(ox, int((1920 - 1600 * 0.9) / 2))
        self.assertEqual(oy, 0)


class TestCoverCrop(unittest.TestCase):
    def test_16_9_to_9_16_crops_width(self):
        # doc: 1920x1080 master → 607x1080 center crop for the 9:16 export
        x, y, w, h = center_crop_box(1920, 1080, 1080, 1920)
        self.assertEqual((x, y), (656, 0))
        self.assertEqual(w, 607)
        self.assertEqual(h, 1080)

    def test_9_16_to_16_9_crops_height(self):
        # 1080x1920 source → target 16:9 → crop height to 607, centered at y=656
        x, y, w, h = center_crop_box(1080, 1920, 1920, 1080)
        self.assertEqual((x, y), (0, 656))
        self.assertEqual(w, 1080)
        self.assertEqual(h, 607)

    def test_matching_aspect_no_crop(self):
        x, y, w, h = cover_crop_box(1920, 1080, 1920 / 1080)
        self.assertEqual((x, y, w, h), (0, 0, 1920, 1080))

    def test_short_crop_convenience(self):
        self.assertEqual(short_crop_from_16_9(), (656, 0, 607, 1080))

    def test_invalid_inputs_rejected(self):
        with self.assertRaises(ValueError):
            cover_crop_box(0, 1080, 0.5625)
        with self.assertRaises(ValueError):
            cover_crop_box(1920, 1080, 0)


if __name__ == "__main__":
    unittest.main()
