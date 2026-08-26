"""Tests for the T007 streaming trimmer (ADR-0001/0004, FR-E01/E02/E03).

Generates a small synthetic source with ffmpeg lavfi and verifies exact
segment extraction (±1 frame), fps normalization, fit validation and decode
error handling. Skipped entirely when ffmpeg/ffprobe are not available.
"""

import io
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from videoomatic.trimmer import extract_segment, probe

_HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


@unittest.skipUnless(_HAVE_FFMPEG, "ffmpeg/ffprobe required")
class TestExtractSegment(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        # 10s, 640x360 @ 30fps, with audio so MediaInfo.has_audio is true
        subprocess.run([
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=duration=10:r=30:size=640x360",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
            "-c:v", "libx264", "-c:a", "aac", "-shortest",
            str(cls.dir / "source.mp4"),
        ], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_segment_exact_duration(self):
        # 3s from offset 2s @30fps → 90 frames ±1
        frames = list(extract_segment(self.dir / "source.mp4", 2.0, 3.0))
        self.assertGreaterEqual(len(frames), 89)
        self.assertLessEqual(len(frames), 91)
        self.assertEqual(frames[0].shape, (360, 640, 3))
        self.assertEqual(frames[0].dtype, np.uint8)

    def test_scale_halves_output_resolution(self):
        # T050: the preview decodes at a reduced resolution (0.5 → 320x180).
        frames = list(extract_segment(self.dir / "source.mp4", 2.0, 1.0,
                                      scale=0.5))
        self.assertTrue(frames)
        self.assertEqual(frames[0].shape, (180, 320, 3))

    def test_scale_validation(self):
        with self.assertRaises(ValueError):
            list(extract_segment(self.dir / "source.mp4", 0.0, 1.0, scale=0.0))
        with self.assertRaises(ValueError):
            list(extract_segment(self.dir / "source.mp4", 0.0, 1.0, scale=1.5))

    def test_zero_offset_full_range(self):
        frames = list(extract_segment(self.dir / "source.mp4", 0.0, 2.0))
        self.assertGreaterEqual(len(frames), 59)
        self.assertLessEqual(len(frames), 61)

    def test_fps_normalization(self):
        # 30fps source requested at 24fps → 3s = 72 frames ±1
        frames = list(extract_segment(self.dir / "source.mp4", 1.0, 3.0, fps=24))
        self.assertGreaterEqual(len(frames), 71)
        self.assertLessEqual(len(frames), 73)

    def test_segment_beyond_source_raises(self):
        with self.assertRaises(ValueError):
            extract_segment(self.dir / "source.mp4", 8.0, 5.0)  # 8+5=13 > 10

    def test_negative_start_raises(self):
        with self.assertRaises(ValueError):
            extract_segment(self.dir / "source.mp4", -0.5, 2.0)

    def test_non_positive_duration_raises(self):
        with self.assertRaises(ValueError):
            extract_segment(self.dir / "source.mp4", 0.0, 0.0)

    def test_missing_source_raises(self):
        with self.assertRaises(FileNotFoundError):
            extract_segment(self.dir / "missing.mp4", 0.0, 1.0)

    def test_streaming_lazy(self):
        # the generator must not read everything eagerly
        gen = extract_segment(self.dir / "source.mp4", 0.0, 1.0)
        first = next(gen)
        self.assertEqual(first.shape, (360, 640, 3))
        gen.close()


class TestPr7ReviewFixes(unittest.TestCase):
    """P1/P2 findings from the PR #7 review."""

    # -- mocks ---------------------------------------------------------------
    @staticmethod
    def _fake_info(**over):
        base = dict(duration_sec=2.0, width=320, height=240, fps=30.0,
                    has_audio=False, variable_fps=False, rotation_deg=0,
                    display_width=320, display_height=240)
        base.update(over)
        return SimpleNamespace(**base)

    @staticmethod
    def _fake_proc_ok(frames=3, frame_bytes=320 * 240 * 3):
        chunks = [b"\x00" * frame_bytes] * frames

        class FakeStdout:
            def __init__(self, data):
                self.data = data
                self.i = 0

            def read(self, n):
                if self.i >= len(self.data):
                    return b""
                chunk = self.data[self.i]
                self.i += 1
                return chunk

            def close(self):
                return None

        def factory(cmd, stdout=None, stderr=None):
            return SimpleNamespace(stdout=FakeStdout(chunks), stderr=io.BytesIO(b""),
                                   returncode=0, poll=lambda: 0,
                                   wait=lambda *a, **k: None,
                                   terminate=lambda: None, kill=lambda: None)
        return factory

    def test_hw_failure_retries_software(self):
        # P1 FR-E02: hw run fails before frames → retry without -hwaccel
        calls = []

        class FailThenOk:
            def __init__(self, cmd, stdout=None, stderr=None):
                calls.append(cmd)
                if len(calls) == 1:
                    self.stdout = _EOF()
                    self.stderr = io.BytesIO(b"hw init failed")
                    self.returncode = 1
                else:
                    self.stdout = _Chunks([b"\x00" * (320 * 240 * 3)] * 3)
                    self.stderr = io.BytesIO(b"")
                    self.returncode = 0

            def poll(self):
                return self.returncode

            def wait(self, *a, **k):
                return self.returncode

            def terminate(self):
                return None

            def kill(self):
                return None

        class _EOF:
            def read(self, n):
                return b""

            def close(self):
                return None

        class _Chunks:
            def __init__(self, data):
                self.data = data
                self.i = 0

            def read(self, n):
                if self.i >= len(self.data):
                    return b""
                c = self.data[self.i]
                self.i += 1
                return c

            def close(self):
                return None

        with mock.patch("videoomatic.trimmer.probe",
                        return_value=self._fake_info()), \
             mock.patch("videoomatic.hardware.detect",
                        return_value=SimpleNamespace(hwaccel="videotoolbox")), \
             mock.patch("videoomatic.trimmer.subprocess.Popen", side_effect=FailThenOk):
            frames = list(extract_segment("fake.mp4", 0.0, 0.1))
        self.assertEqual(len(frames), 3)
        self.assertIn("-hwaccel", calls[0])
        self.assertNotIn("-hwaccel", calls[1])

    def test_vfr_applies_fps_even_when_average_matches(self):
        # P1 FR-E01: VFR source whose avg fps == target still gets the filter
        with mock.patch("videoomatic.trimmer.probe",
                        return_value=self._fake_info(fps=30.0, variable_fps=True)), \
             mock.patch("videoomatic.hardware.detect",
                        return_value=SimpleNamespace(hwaccel=None)), \
             mock.patch("videoomatic.trimmer.subprocess.Popen",
                        side_effect=self._fake_proc_ok()) as popen:
            list(extract_segment("fake.mp4", 0.0, 1.0, fps=30))
        cmd = popen.call_args[0][0]
        self.assertIn("-vf", cmd)
        self.assertTrue(any("fps=30" in a for a in cmd))

    def test_non_finite_and_invalid_fps_rejected(self):
        # P2: NaN/inf must fail semantically before reaching FFmpeg
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                extract_segment("fake.mp4", bad, 1.0)
            with self.assertRaises(ValueError):
                extract_segment("fake.mp4", 0.0, bad)
        for bad_fps in (0, -5, 1.5, True):
            with self.assertRaises(ValueError):
                extract_segment("fake.mp4", 0.0, 1.0, fps=bad_fps)

    def test_display_matrix_rotation_is_applied(self):
        # P1: a real Display Matrix must produce upright visual dimensions.
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            self.skipTest("ffmpeg/ffprobe required")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base.mp4"
            src = Path(tmp) / "rot.mp4"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc2=duration=2:r=30:size=320x240",
                "-c:v", "libx264", str(base),
            ], check=True)
            rotated = subprocess.run([
                "ffmpeg", "-y", "-v", "error", "-display_rotation:v:0", "90",
                "-i", str(base), "-c", "copy", str(src),
            ], capture_output=True, text=True)
            if rotated.returncode != 0:
                self.skipTest("ffmpeg lacks -display_rotation support")
            info = probe(src)
            self.assertIsNotNone(info)
            self.assertEqual(info.rotation_deg, 90)
            self.assertEqual((info.display_width, info.display_height), (240, 320))
            frames = list(extract_segment(src, 0.0, 0.5))
            self.assertEqual(frames[0].shape, (320, 240, 3))


class TestPhaseBClose(unittest.TestCase):
    """T008/T009 — cierre de Phase B: VFR real + hwaccel en el comando (SC-E01)."""

    @classmethod
    def setUpClass(cls):
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            raise unittest.SkipTest("ffmpeg/ffprobe required")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        # fuente VFR real: 1s @25fps (rojo) + 2s @30fps (azul) concatenados.
        # `-fps_mode vfr` fuerza timestamps VFR explícitamente en la salida —
        # sin él, algunos builds de FFmpeg normalizan el concat a CFR y
        # `probe().variable_fps` queda False (CI Ubuntu fallaba aquí).
        subprocess.run([
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=red:duration=1:r=25:size=320x240",
            "-f", "lavfi", "-i", "color=c=blue:duration=2:r=30:size=320x240",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-fps_mode", "vfr",
            str(cls.dir / "vfr.mp4"),
        ], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_vfr_real_media_normalized_to_fps(self):
        # T008 FR-E01: fuente VFR real → normalizada al fps objetivo (SC-E01).
        # Intervalo NO trivial [0.5, 2.0) que cruza el cambio de cadencia
        # (t=1.0: 25fps → 30fps); ambos tramos distinguibles (rojo/azul) para
        # verificar que el primer y último frame pertenecen al rango pedido —
        # una regresión que ignorara `start_sec` no pasaría.
        from videoomatic.trimmer import probe

        info = probe(self.dir / "vfr.mp4")
        # variable_fps ≡ r_frame_rate != avg_frame_rate (ver probe())
        self.assertTrue(info.variable_fps,
                        "fixture must stay VFR (r_frame_rate != avg_frame_rate)")
        frames = list(extract_segment(self.dir / "vfr.mp4", 0.5, 1.5, fps=30))
        # SC-E01 estricto: error < 1 frame → |N/fps − duration| < 1/fps.
        self.assertLess(abs(len(frames) / 30.0 - 1.5), 1.0 / 30.0)
        # El rango pedido arranca en el tramo rojo (t<1.0) y termina en el azul.
        self.assertGreater(np.mean(frames[0][..., 2]), np.mean(frames[0][..., 0]))
        self.assertGreater(np.mean(frames[-1][..., 0]), np.mean(frames[-1][..., 2]))
        # Ambos tramos presentes → el segmento cruza el cambio de cadencia.
        reds = sum(np.mean(f[..., 2]) > np.mean(f[..., 0]) for f in frames)
        self.assertGreater(reds, 0)
        self.assertGreater(len(frames) - reds, 0)
        # [0.5, 2.0) contiene 0.5 s rojos y 1.0 s azules a 30 fps.
        # Si `start_sec` se ignorara, la proporción se invertiría (30/15) y
        # estas aserciones fallarían aunque primer/último color aún coincidan.
        self.assertLessEqual(abs(reds - 15), 1)
        self.assertLessEqual(abs((len(frames) - reds) - 30), 1)
        self.assertEqual(frames[0].shape, (240, 320, 3))

    def test_hwaccel_included_in_command_when_available(self):
        # T009: el comando incluye -hwaccel <detectado> cuando hardware lo anuncia
        with mock.patch("videoomatic.hardware.detect",
                        return_value=SimpleNamespace(hwaccel="videotoolbox")), \
             mock.patch("videoomatic.trimmer.probe",
                        return_value=TestPr7ReviewFixes._fake_info()), \
             mock.patch("videoomatic.trimmer.subprocess.Popen",
                        side_effect=TestPr7ReviewFixes._fake_proc_ok()) as popen:
            list(extract_segment("fake.mp4", 0.0, 0.5))
        cmd = popen.call_args[0][0]
        self.assertIn("-hwaccel", cmd)
        self.assertIn("videotoolbox", cmd)


if __name__ == "__main__":
    unittest.main()
