"""Tests for videoomatic.clip_analysis — pure numpy metrics (T002, ADR-0004).

Synthetic numpy arrays only: black, white, flat, checkerboard and shifted
frames. No media files, no cv2, no ffmpeg.
"""

import subprocess
import sys
import unittest
from pathlib import Path

import numpy as np

from videoomatic.clip_analysis import (
    clipped_highlight_ratio,
    dark_ratio,
    frame_difference,
    frame_pair_metrics,
    is_frozen,
    laplacian_variance,
    mean_luminance,
    to_gray,
)


def _gray(value: float, h: int = 8, w: int = 8) -> np.ndarray:
    """Uniform float32 gray frame in [0,1]."""
    return np.full((h, w), value, dtype=np.float32)


def _checkerboard(h: int = 16, w: int = 16) -> np.ndarray:
    """High-contrast checkerboard: maximum sharpness content."""
    base = np.zeros((h, w), dtype=np.float32)
    base[::2, ::2] = 1.0
    base[1::2, 1::2] = 1.0
    return base


class TestToGray(unittest.TestCase):
    def test_2d_passthrough_scaled(self):
        out = to_gray(np.full((4, 4), 128, dtype=np.uint8))
        self.assertAlmostEqual(float(out[0, 0]), 128 / 255, places=5)

    def test_2d_float_passthrough_kept(self):
        # float [0,1] input must NOT be re-scaled (review fix)
        out = to_gray(np.full((4, 4), 0.5, dtype=np.float32))
        self.assertAlmostEqual(float(out[0, 0]), 0.5, places=6)

    def test_near_black_uint8_scaled_correctly(self):
        # max=1 with uint8 must still scale (dtype-based, not value-based)
        out = to_gray(np.full((4, 4), 1, dtype=np.uint8))
        self.assertAlmostEqual(float(out[0, 0]), 1 / 255, places=6)

    def test_bgr_luma_coefficients(self):
        # BGR input (pipeline contract): channel 0 = Blue → 0.114,
        # channel 2 = Red → 0.299 (same as cv2.COLOR_BGR2GRAY).
        blue = np.zeros((2, 2, 3), dtype=np.uint8)
        blue[..., 0] = 255
        self.assertAlmostEqual(float(to_gray(blue)[0, 0]), 0.114, places=4)
        red = np.zeros((2, 2, 3), dtype=np.uint8)
        red[..., 2] = 255
        self.assertAlmostEqual(float(to_gray(red)[0, 0]), 0.299, places=4)
        green = np.zeros((2, 2, 3), dtype=np.uint8)
        green[..., 1] = 255
        self.assertAlmostEqual(float(to_gray(green)[0, 0]), 0.587, places=4)

    def test_4channel_uses_first_three(self):
        frame = np.zeros((2, 2, 4), dtype=np.uint8)
        frame[..., 0] = 255  # blue
        frame[..., 3] = 255  # alpha ignored
        out = to_gray(frame)
        self.assertAlmostEqual(float(out[0, 0]), 0.114, places=4)


class TestLuminanceMetrics(unittest.TestCase):
    def test_mean_luminance_extremes(self):
        self.assertAlmostEqual(mean_luminance(_gray(0.0)), 0.0)
        self.assertAlmostEqual(mean_luminance(_gray(1.0)), 1.0)

    def test_dark_ratio(self):
        self.assertAlmostEqual(dark_ratio(_gray(0.0)), 1.0)
        self.assertAlmostEqual(dark_ratio(_gray(1.0)), 0.0)
        self.assertAlmostEqual(dark_ratio(_gray(0.5)), 0.0)
        self.assertAlmostEqual(dark_ratio(_gray(0.02)), 1.0)
        # threshold equality does not count as dark (strict <)
        self.assertAlmostEqual(dark_ratio(_gray(0.05)), 0.0)
        self.assertAlmostEqual(dark_ratio(_gray(0.0499)), 1.0)

    def test_clipped_highlight_ratio(self):
        self.assertAlmostEqual(clipped_highlight_ratio(_gray(1.0)), 1.0)
        self.assertAlmostEqual(clipped_highlight_ratio(_gray(0.5)), 0.0)
        # 0.98 is the threshold: strictly-above counts, equal does not
        self.assertAlmostEqual(clipped_highlight_ratio(_gray(0.98)), 0.0)
        self.assertAlmostEqual(clipped_highlight_ratio(_gray(0.985)), 1.0)


class TestMotionMetrics(unittest.TestCase):
    def test_frame_difference_identical_is_zero(self):
        a = _checkerboard()
        self.assertAlmostEqual(frame_difference(a, a), 0.0)

    def test_frame_difference_shifted_is_positive(self):
        a = _checkerboard()
        b = np.roll(a, 1, axis=1)
        self.assertGreater(frame_difference(a, b), 0.0)

    def test_is_frozen(self):
        a = _gray(0.3)
        self.assertTrue(is_frozen(a, a.copy()))
        self.assertFalse(is_frozen(a, _gray(0.7)))


class TestSharpnessMetric(unittest.TestCase):
    def test_flat_image_laplacian_zero(self):
        self.assertAlmostEqual(laplacian_variance(_gray(0.4)), 0.0, places=6)

    def test_checkerboard_is_sharp(self):
        self.assertGreater(laplacian_variance(_checkerboard()), 0.01)

    def test_degenerate_frames_return_zero_not_nan(self):
        # independent review: dimension < 3 → empty interior → 0.0, never NaN
        self.assertEqual(laplacian_variance(np.zeros((2, 5), dtype=np.float32)), 0.0)
        self.assertEqual(laplacian_variance(np.zeros((1, 8), dtype=np.float32)), 0.0)

    def test_blur_reduces_sharpness(self):
        sharp = _checkerboard()
        # 3x3 box blur via numpy convolution-free slicing (uniform neighbour mix)
        blurred = np.full_like(sharp, 0.0, dtype=np.float64)
        blurred[1:-1, 1:-1] = (
            sharp[:-2, :-2] + sharp[:-2, 1:-1] + sharp[:-2, 2:]
            + sharp[1:-1, :-2] + sharp[1:-1, 1:-1] + sharp[1:-1, 2:]
            + sharp[2:, :-2] + sharp[2:, 1:-1] + sharp[2:, 2:]
        ) / 9.0
        self.assertGreater(laplacian_variance(sharp), laplacian_variance(blurred))


class TestComposite(unittest.TestCase):
    def test_frame_pair_metrics_keys_and_types(self):
        prev = _gray(0.1)
        curr = _gray(0.9)
        metrics = frame_pair_metrics(prev, curr)
        for key in ("luminance", "dark_ratio", "highlight_ratio", "motion",
                    "sharpness"):
            self.assertIn(key, metrics)
            self.assertIsInstance(metrics[key], float)
        self.assertIn("frozen", metrics)
        self.assertIsInstance(metrics["frozen"], bool)
        self.assertFalse(metrics["frozen"])
        self.assertGreater(metrics["motion"], 0.0)

    def test_accepts_3d_frames(self):
        frame = np.full((4, 4, 3), 200, dtype=np.uint8)
        metrics = frame_pair_metrics(frame, frame)
        self.assertAlmostEqual(metrics["motion"], 0.0)


class TestImportSafety(unittest.TestCase):
    def test_module_imports_without_numpy(self):
        # AGENTS rule: module import must not require numpy (lazy import inside
        # functions; types only under TYPE_CHECKING).
        code = (
            "import sys; sys.modules['numpy'] = None; "
            "import videoomatic.clip_analysis as m; print(m.METRICS_VERSION)"
        )
        repo_root = str(Path(__file__).resolve().parent.parent)
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, cwd=repo_root, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("t002-1", result.stdout)


if __name__ == "__main__":
    unittest.main()
