"""Tests for videoomatic.models — data contracts + semantic validation."""

import unittest

from videoomatic.models import (
    BeatInfo,
    ClipConfig,
    ExportProfile,
    OverlayConfig,
    Project,
    TransitionConfig,
    ValidationError,
    VoiceOverConfig,
)


def make_project(**overrides):
    defaults = dict(
        name="test",
        sources=[ClipConfig(source_path="a.mp4", duration_sec=5.0),
                 ClipConfig(source_path="b.mp4", duration_sec=5.0)],
        transition=TransitionConfig(kind="crossfade", duration_sec=0.5),
        overlays=OverlayConfig(text="MIX"),
        voice_over=VoiceOverConfig(),
    )
    defaults.update(overrides)
    return Project(**defaults)


class TestClipConfig(unittest.TestCase):
    def test_duration_must_be_positive(self):
        with self.assertRaises(ValidationError):
            ClipConfig(source_path="a.mp4", duration_sec=0).validate()

    def test_negative_offset_rejected(self):
        with self.assertRaises(ValidationError):
            ClipConfig(source_path="a.mp4", duration_sec=1, start_offset_sec=-1).validate()


class TestTransitionConfig(unittest.TestCase):
    def test_unknown_kind_rejected(self):
        with self.assertRaises(ValidationError):
            TransitionConfig(kind="teleport").validate()

    def test_known_kinds_accepted(self):
        for kind in ("cut", "crossfade", "fade-to-black", "wipe", "slide"):
            TransitionConfig(kind=kind).validate()  # no raise


class TestProject(unittest.TestCase):
    def test_empty_name_rejected(self):
        with self.assertRaises(ValidationError):
            make_project(name="  ").validate()

    def test_no_sources_rejected(self):
        with self.assertRaises(ValidationError):
            make_project(sources=[]).validate()

    def test_transition_longer_than_clip_rejected(self):
        with self.assertRaises(ValidationError):
            make_project(transition=TransitionConfig(kind="crossfade", duration_sec=5.0)).validate()

    def test_total_duration(self):
        project = make_project()
        self.assertAlmostEqual(project.total_duration_sec(), 10.0)

    def test_sources_are_immutable_tuple(self):
        project = make_project()
        self.assertIsInstance(project.sources, tuple)
        with self.assertRaises(AttributeError):
            project.sources.append(ClipConfig(source_path="c.mp4", duration_sec=1.0))  # type: ignore[attr-defined]

    def test_sources_tuple_even_when_list_passed(self):
        project = make_project(sources=[ClipConfig(source_path="a.mp4", duration_sec=2.0)])
        self.assertIsInstance(project.sources, tuple)


class TestOverlayConfig(unittest.TestCase):
    def test_bad_position_rejected(self):
        with self.assertRaises(ValidationError):
            OverlayConfig(text_position="middle").validate()

    def test_defaults_valid(self):
        OverlayConfig().validate()  # no raise


class TestExportProfile(unittest.TestCase):
    def test_defaults_valid(self):
        ExportProfile(name="youtube", width=1920, height=1080).validate()

    def test_small_dimensions_rejected(self):
        with self.assertRaises(ValidationError):
            ExportProfile(name="x", width=1, height=1).validate()

    def test_bad_reframing_rejected(self):
        with self.assertRaises(ValidationError):
            ExportProfile(name="x", width=100, height=100, reframing="stretch").validate()

    def test_aspect_ratio(self):
        self.assertAlmostEqual(ExportProfile(name="tiktok", width=1080, height=1920).aspect_ratio, 0.5625)


class TestBeatInfo(unittest.TestCase):
    def setUp(self):
        self.info = BeatInfo(bpm=120.0, beats_sec=(0.0, 0.5, 1.0, 1.5, 2.0), downbeats_sec=(0.0, 1.0))

    def test_bars(self):
        self.assertEqual(self.info.bars, 2)

    def test_snap_rounds_to_nearest_beat(self):
        self.assertEqual(self.info.snap(0.46), 0.5)
        self.assertEqual(self.info.snap(1.51), 1.5)

    def test_snap_without_beats_returns_input(self):
        empty = BeatInfo(bpm=0.0, beats_sec=(), downbeats_sec=())
        self.assertEqual(empty.snap(3.3), 3.3)


if __name__ == "__main__":
    unittest.main()
