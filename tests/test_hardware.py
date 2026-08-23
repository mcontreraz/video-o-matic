"""Tests for videoomatic.hardware — multi-platform acceleration selection.

The pickers are pure functions over encoder/hwaccel sets, so they are fully
tested without FFmpeg or a GPU. `detect()` runs against the real host and is
only asserted for structure.
"""

import unittest

from videoomatic.hardware import (
    _HWACCELS,
    _pick_codec,
    _pick_hwaccel,
    _supports_hevc,
    detect,
    resolve_codec,
)


class TestCodecPickers(unittest.TestCase):
    def test_macos_prefers_videotoolbox(self):
        encoders = {"h264_videotoolbox", "libx264"}
        self.assertEqual(_pick_codec("macos", encoders), ("h264_videotoolbox", False))

    def test_macos_falls_back_to_software(self):
        self.assertEqual(_pick_codec("macos", {"libx264"}), ("libx264", False))

    def test_windows_prefers_nvenc(self):
        encoders = {"h264_nvenc", "h264_amf", "h264_qsv", "libx264"}
        self.assertEqual(_pick_codec("windows", encoders), ("h264_nvenc", False))

    def test_windows_falls_to_amf(self):
        self.assertEqual(_pick_codec("windows", {"h264_amf", "libx264"}), ("h264_amf", False))

    def test_windows_falls_to_qsv(self):
        self.assertEqual(_pick_codec("windows", {"h264_qsv", "libx264"}), ("h264_qsv", False))

    def test_linux_prefers_nvenc_then_vaapi(self):
        self.assertEqual(_pick_codec("linux", {"h264_nvenc", "libx264"}), ("h264_nvenc", False))
        self.assertEqual(_pick_codec("linux", {"h264_vaapi", "libx264"}), ("h264_vaapi", False))

    def test_unknown_platform_uses_software(self):
        self.assertEqual(_pick_codec("other", set()), ("libx264", False))

    def test_hevc_chain(self):
        self.assertEqual(_pick_codec("linux", {"hevc_nvenc", "libx265"}, prefer_hevc=True),
                         ("hevc_nvenc", True))
        self.assertEqual(_pick_codec("windows", {"libx265"}, prefer_hevc=True),
                         ("libx265", True))


class TestHevcDetection(unittest.TestCase):
    def test_videotoolbox_hevc_recognized(self):
        # hevc_videotoolbox has no "265" in its name — must be matched by prefix
        self.assertTrue(_supports_hevc({"hevc_videotoolbox", "h264_videotoolbox"}))
        self.assertTrue(_supports_hevc({"libx265"}))
        self.assertTrue(_supports_hevc({"hevc_nvenc"}))
        self.assertFalse(_supports_hevc({"h264_nvenc", "libx264"}))


class TestHwaccelPickers(unittest.TestCase):
    def test_platform_mapping(self):
        self.assertEqual(_HWACCELS["macos"], "videotoolbox")
        self.assertEqual(_HWACCELS["windows"], "d3d11va")
        self.assertEqual(_HWACCELS["linux"], "vaapi")

    def test_pick_when_available(self):
        self.assertEqual(_pick_hwaccel("macos", {"videotoolbox"}), "videotoolbox")
        self.assertEqual(_pick_hwaccel("windows", {"d3d11va"}), "d3d11va")
        self.assertEqual(_pick_hwaccel("linux", {"vaapi"}), "vaapi")

    def test_none_when_unavailable(self):
        self.assertIsNone(_pick_hwaccel("macos", {"d3d11va"}))
        self.assertIsNone(_pick_hwaccel("windows", set()))


class TestResolveCodec(unittest.TestCase):
    def test_macos_preference_stays_on_macos(self):
        encoders = {"h264_videotoolbox", "libx264"}
        self.assertEqual(resolve_codec("h264_videotoolbox", "macos", encoders),
                         "h264_videotoolbox")

    def test_macos_preference_becomes_nvenc_on_windows(self):
        encoders = {"h264_nvenc", "libx264"}
        self.assertEqual(resolve_codec("h264_videotoolbox", "windows", encoders),
                         "h264_nvenc")

    def test_macos_preference_falls_back_on_windows(self):
        self.assertEqual(resolve_codec("h264_videotoolbox", "windows", {"libx264"}),
                         "libx264")

    def test_hevc_preference_keeps_family(self):
        encoders = {"hevc_nvenc", "libx265"}
        self.assertEqual(resolve_codec("hevc_videotoolbox", "windows", encoders),
                         "hevc_nvenc")

    def test_x265_preference_keeps_hevc_family(self):
        encoders = {"hevc_nvenc", "libx264"}
        self.assertEqual(resolve_codec("libx265", "windows", encoders),
                         "hevc_nvenc")

    def test_explicit_available_codec_kept(self):
        self.assertEqual(resolve_codec("libx264", "windows", {"libx264"}), "libx264")


class TestDetect(unittest.TestCase):
    def test_structure(self):
        caps = detect()
        self.assertIn(caps.platform, ("macos", "windows", "linux", "other"))
        self.assertGreaterEqual(caps.cpu_cores, 1)
        self.assertGreaterEqual(caps.parallel_workers, 1)
        self.assertTrue(caps.encode_codec)
        self.assertTrue(caps.software_fallback)
        if caps.platform == "macos":
            self.assertEqual(caps.hwaccel, "videotoolbox" if caps.ffmpeg_available else None)
        self.assertIsInstance(caps.summary(), str)


if __name__ == "__main__":
    unittest.main()
