"""Tests for videoomatic.formats — export profile registry + file loading."""

import os
import tempfile
import unittest

from videoomatic.formats import (
    DEFAULT_CONFIG_PATH,
    default_profiles,
    load_profiles,
    profile_by_name,
)


class TestFormats(unittest.TestCase):
    def test_default_profiles_present(self):
        names = [p.name for p in default_profiles()]
        self.assertIn("youtube", names)
        self.assertEqual(names, ["youtube"])   # T053: single 16:9 default

    def test_youtube_profile_dimensions(self):
        profile = profile_by_name("youtube")
        self.assertEqual((profile.width, profile.height), (1920, 1080))

    def test_default_is_single_16_9_youtube(self):
        # T053: the default export is ONE 16:9 video — no 9:16 tiktok output.
        profiles = default_profiles()
        self.assertEqual(len(profiles), 1)
        self.assertEqual((profiles[0].width, profiles[0].height), (1920, 1080))
        with self.assertRaises(KeyError):
            profile_by_name("tiktok")     # removed from the default profiles

    def test_unknown_profile_raises(self):
        with self.assertRaises(KeyError):
            profile_by_name("vimeo")

    def test_load_from_config_file(self):
        if not DEFAULT_CONFIG_PATH.is_file():
            self.skipTest("config/export_profiles.json not present")
        profiles = load_profiles()
        self.assertGreaterEqual(len(profiles), 1)   # T053: single 16:9 default
        self.assertIn("youtube", [p.name for p in profiles])

    def test_load_from_custom_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "profiles.json")
            with open(path, "w") as f:
                f.write('{"version": 1, "profiles": ['
                        '{"name": "custom", "width": 640, "height": 360, "reframing": "letterbox"}]}')
            profiles = load_profiles(path)
            self.assertEqual(len(profiles), 1)
            self.assertEqual(profiles[0].name, "custom")
            self.assertEqual(profiles[0].reframing, "letterbox")

    def test_corrupt_file_falls_back_to_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bad.json")
            with open(path, "w") as f:
                f.write("nope")
            profiles = load_profiles(path)
            self.assertEqual(len(profiles), len(default_profiles()))


if __name__ == "__main__":
    unittest.main()
