"""Tests for the ADR-0009 temporal contract (T067).

Covers the stable-id timeline model, migration to/from the legacy
OverlayConfig/TransitionConfig, and — crucially — that migration preserves the
rendered output exactly (no visual change from the legacy path).
"""

import tempfile
import unittest
from pathlib import Path

import numpy as np

from videoomatic.models import (
    ClipConfig,
    ImageOverlay,
    OverlayConfig,
    Project,
    TransitionConfig,
    VoiceOverConfig,
)
from videoomatic.overlays import render_overlay_frame
from videoomatic.persistence import load_project, project_to_dict, save_project
from videoomatic.timeline import (
    ImageTimelineItem,
    TextTimelineItem,
    Timeline,
    TimelineSpan,
    TransitionCue,
    VideoTimelineItem,
    overlay_config_from_timeline,
    timeline_from_project,
    transition_for_boundary,
)


def _blank(h=1080, w=1920):
    return np.zeros((h, w, 3), dtype=np.uint8)


def _project(text="TITLE", images=(), transition=None, sources=3):
    clips = tuple(
        ClipConfig(source_path=f"s{i}.mp4", duration_sec=4.0)
        for i in range(sources))
    ov = OverlayConfig(
        text=text, text_position=None, text_anchor="center", text_x=0.5,
        text_y=0.5, text_color="#FFFFFF", text_duration_sec=8.0,
        images=tuple(images))
    return Project(
        name="t067", sources=clips,
        transition=transition or TransitionConfig(kind="crossfade", duration_sec=1.0),
        overlays=ov, voice_over=VoiceOverConfig())


class TestTimelineSpanValidation(unittest.TestCase):
    def test_valid_span(self):
        TimelineSpan(id="a", start_sec=0.0, end_sec=2.0).validate()

    def test_end_before_start(self):
        with self.assertRaises(Exception):
            TimelineSpan(id="a", start_sec=2.0, end_sec=1.0).validate()

    def test_negative_time(self):
        with self.assertRaises(Exception):
            TimelineSpan(id="a", start_sec=-0.5, end_sec=1.0).validate()

    def test_empty_id(self):
        with self.assertRaises(Exception):
            TimelineSpan(id="", start_sec=0.0, end_sec=1.0).validate()

    def test_bad_z_order(self):
        with self.assertRaises(Exception):
            TimelineSpan(id="a", start_sec=0.0, end_sec=1.0,
                         z_order=1.5).validate()


class TestItemValidation(unittest.TestCase):
    def test_text_anchor(self):
        with self.assertRaises(Exception):
            TextTimelineItem(id="t", start_sec=0.0, end_sec=1.0,
                             text_anchor="nope").validate()

    def test_image_delegates_to_image_overlay(self):
        # width must be in (0,1]; 0.0 is rejected by ImageOverlay rules.
        with self.assertRaises(Exception):
            ImageTimelineItem(id="i", start_sec=0.0, end_sec=1.0,
                              width=0.0).validate()

    def test_video_color(self):
        with self.assertRaises(Exception):
            VideoTimelineItem(id="v", start_sec=0.0, end_sec=1.0,
                              chroma_color=(0, 0, 300)).validate()


class TestMigrationFromProject(unittest.TestCase):
    def test_builds_items_and_transitions(self):
        img = ImageOverlay(path="logo.png", x=0.1, y=0.1, width=0.2,
                           z_order=3)
        tl = timeline_from_project(_project(images=(img,)))
        # text + 1 image = 2 items
        self.assertEqual(len(tl.items), 2)
        self.assertEqual({type(i).__name__ for i in tl.items},
                         {"TextTimelineItem", "ImageTimelineItem"})
        # 3 sources -> 2 boundaries -> 2 auto cues
        self.assertEqual(len(tl.transitions), 2)
        for c in tl.transitions:
            self.assertEqual(c.source, "auto")
            self.assertEqual(c.kind, "crossfade")
            self.assertEqual(c.overlap_sec, 1.0)
            self.assertEqual(c.boundary_index, tl.transitions.index(c))

    def test_stable_ids(self):
        tl = timeline_from_project(_project())
        self.assertEqual([i.id for i in tl.items], ["text-0"])
        self.assertEqual([c.id for c in tl.transitions],
                         ["transition-0", "transition-1"])

    def test_text_duration_honored(self):
        # Override the helper's overlays with an explicit text_duration_sec.
        p = _project()
        p = p.__class__(p.name, p.sources, p.transition,
                        OverlayConfig(text="Hi", text_anchor="center",
                                      text_x=0.5, text_y=0.5,
                                      text_duration_sec=5.0),
                        p.voice_over, p.output_dir, p.sync_to_bpm,
                        p.fade_in_sec, p.fade_out_sec, p.version, p.timeline)
        tl = timeline_from_project(p)
        item = next(i for i in tl.items if isinstance(i, TextTimelineItem))
        self.assertEqual(item.text_duration_sec, 5.0)
        self.assertEqual(item.end_sec, 5.0)


class TestRenderParity(unittest.TestCase):
    """Migration must not change the rendered frame (FR-E39 / SC-E25 spirit)."""

    def _render(self, overlays, total=8.0):
        frame = _blank()
        proj = Project(
            name="p", sources=(ClipConfig("a.mp4", 4.0),),
            transition=TransitionConfig(), overlays=overlays,
            voice_over=VoiceOverConfig())
        return render_overlay_frame(frame, proj, time_sec=2.0, total_sec=total)

    def test_text_parity(self):
        original = _project(text="TITLE").overlays
        reconstructed = overlay_config_from_timeline(
            timeline_from_project(_project(text="TITLE")))
        a = self._render(original)
        b = self._render(reconstructed)
        self.assertTrue(np.array_equal(a, b), "text overlay output changed")

    def test_image_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            from PIL import Image

            png = Path(tmp) / "logo.png"
            Image.new("RGBA", (64, 64), (255, 0, 0, 255)).save(png)
            img = ImageOverlay(path=str(png), x=0.1, y=0.1, width=0.2,
                               z_order=1, start_sec=0.0, end_sec=None)
            original = _project(images=(img,)).overlays
            reconstructed = overlay_config_from_timeline(
                timeline_from_project(_project(images=(img,))))
            a = self._render(original)
            b = self._render(reconstructed)
            self.assertTrue(np.array_equal(a, b), "image overlay output changed")


class TestTransitionCueResolution(unittest.TestCase):
    def test_auto_default_used(self):
        tl = timeline_from_project(_project(transition=TransitionConfig(
            kind="wipe", duration_sec=0.8)))
        self.assertEqual(transition_for_boundary(tl, 0, tl and TransitionConfig()),
                         ("wipe", 0.8))

    def test_manual_override_wins(self):
        tl = timeline_from_project(_project())
        tl = Timeline(items=tl.items, transitions=(
            TransitionCue(id="m", boundary_index=0, kind="cut",
                          overlap_sec=0.0, source="manual"),))
        self.assertEqual(transition_for_boundary(tl, 0, TransitionConfig(
            kind="crossfade", duration_sec=1.0)), ("cut", 0.0))

    def test_missing_boundary_falls_back(self):
        tl = timeline_from_project(_project(sources=2))  # only 1 cue
        self.assertEqual(transition_for_boundary(tl, 5, TransitionConfig(
            kind="crossfade", duration_sec=1.0)), ("crossfade", 1.0))

    def test_manual_wins_over_auto_on_same_boundary(self):
        # T067 review P1: a manual edit must not be discarded by an auto cue
        # sharing the boundary. Reproduces the reported ('crossfade', 20.0)
        # instead of ('cut', 0.0) regression.
        auto = TransitionCue(id="a", boundary_index=0, kind="crossfade",
                             overlap_sec=20.0, source="auto")
        manual = TransitionCue(id="m", boundary_index=0, kind="cut",
                              overlap_sec=0.0, source="manual")
        tl = Timeline(transitions=(auto, manual))
        self.assertEqual(transition_for_boundary(
            tl, 0, TransitionConfig(kind="crossfade", duration_sec=1.0)),
            ("cut", 0.0))

    def test_only_one_cue_per_boundary(self):
        # T067 review P1: enforce a single cue per boundary so resolution is
        # deterministic; a manual edit replaces — not stacks with — the auto cue.
        tl = Timeline(transitions=(
            TransitionCue(id="a", boundary_index=0, kind="cut", overlap_sec=1.0),
            TransitionCue(id="m", boundary_index=0, kind="cut", overlap_sec=0.0,
                          source="manual")))
        with self.assertRaises(Exception):
            tl.validate()


class TestVideoTimelineItemFields(unittest.TestCase):
    """T067 review P1-2: VideoTimelineItem must carry the FR-E37 fields."""

    def test_defaults_are_valid(self):
        VideoTimelineItem(id="v", start_sec=0.0, end_sec=1.0,
                          path="cta.mp4").validate()

    def test_rect_source_and_opacity_validation(self):
        with self.assertRaises(Exception):
            VideoTimelineItem(id="v", start_sec=0.0, end_sec=1.0, path="c.mp4",
                              x=1.5).validate()
        with self.assertRaises(Exception):
            VideoTimelineItem(id="v", start_sec=0.0, end_sec=1.0, path="c.mp4",
                              width=0.0).validate()
        with self.assertRaises(Exception):
            VideoTimelineItem(id="v", start_sec=0.0, end_sec=1.0, path="c.mp4",
                              width=1.5).validate()
        with self.assertRaises(Exception):
            VideoTimelineItem(id="v", start_sec=0.0, end_sec=1.0, path="c.mp4",
                              width=999).validate()
        # normalized full-frame width is allowed
        VideoTimelineItem(id="v", start_sec=0.0, end_sec=1.0, path="c.mp4",
                          width=1.0).validate()
        with self.assertRaises(Exception):
            VideoTimelineItem(id="v", start_sec=0.0, end_sec=1.0, path="c.mp4",
                              opacity=2.0).validate()
        with self.assertRaises(Exception):
            VideoTimelineItem(id="v", start_sec=0.0, end_sec=1.0, path="c.mp4",
                              source_start_sec=-1.0).validate()

    def test_dict_roundtrip_keeps_new_fields(self):
        v = VideoTimelineItem(id="v", start_sec=0.0, end_sec=1.0, path="c.mp4",
                              x=0.2, y=0.3, width=0.4, opacity=0.5,
                              source_start_sec=1.5)
        restored = Timeline.from_dict(Timeline(items=(v,)).to_dict()).items[0]
        self.assertEqual(restored.x, 0.2)
        self.assertEqual(restored.y, 0.3)
        self.assertEqual(restored.width, 0.4)
        self.assertEqual(restored.opacity, 0.5)
        self.assertEqual(restored.source_start_sec, 1.5)


class TestMigrationWindowPreservation(unittest.TestCase):
    """T067 review P2-2: a [0,0) window must stay (0.0, 0.0), not (None, None)."""

    def test_zero_window_preserved(self):
        it = ImageTimelineItem(id="i", start_sec=0.0, end_sec=0.0, path="x.png",
                               width=0.2)
        ov = overlay_config_from_timeline(Timeline(items=(it,))).images[0]
        self.assertEqual(ov.start_sec, 0.0)
        self.assertEqual(ov.end_sec, 0.0)


class TestTimelineSerialization(unittest.TestCase):
    def test_roundtrip(self):
        img = ImageOverlay(path="logo.png", x=0.1, y=0.2, width=0.25,
                           opacity=0.5, z_order=2)
        tl = timeline_from_project(_project(images=(img,)))
        restored = Timeline.from_dict(tl.to_dict())
        self.assertEqual(restored, tl)
        restored.validate()

    def test_project_persistence_keeps_timeline(self):
        tl = timeline_from_project(_project())
        p = _project()
        p = p.__class__(p.name, p.sources, p.transition, p.overlays,
                        p.voice_over, p.output_dir, p.sync_to_bpm,
                        p.fade_in_sec, p.fade_out_sec, p.version, tl)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "proj.json"
            save_project(p, path)
            loaded = load_project(path)
        self.assertIsNotNone(loaded.timeline)
        self.assertEqual(loaded.timeline, tl)

    def test_present_corrupt_timeline_surfaces(self):
        # T067 review P2-1: a present (non-legacy) timeline that fails validation
        # must raise, not silently revert to the legacy default and lose intent.
        import json

        data = project_to_dict(_project())
        data["timeline"] = {
            "items": [{"type": "image", "id": "i", "start_sec": 1.0,
                       "end_sec": 0.0, "z_order": 0}],
            "transitions": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "proj.json"
            path.write_text(json.dumps(data))
            with self.assertRaises(Exception):
                load_project(path)

    def test_absent_timeline_still_legacy_none(self):
        # Absence remains tolerated (legacy projects open without a timeline).
        data = project_to_dict(_project())
        self.assertNotIn("timeline", data)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "proj.json"
            save_project(_project(), path)
            self.assertIsNone(load_project(path).timeline)

    def test_present_mistyped_timeline_surfaces(self):
        # PR #45 P2: present but mistyped timelines (not absence) must raise.
        import json

        for bad in ([], "broken", 42):
            data = project_to_dict(_project())
            data["timeline"] = bad
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "proj.json"
                path.write_text(json.dumps(data))
                with self.assertRaises(Exception):
                    load_project(path)

    def test_empty_present_timeline_is_empty_not_none(self):
        # A present empty object is a valid (empty) timeline, not legacy None.
        import json

        data = project_to_dict(_project())
        data["timeline"] = {}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "proj.json"
            path.write_text(json.dumps(data))
            loaded = load_project(path)
        self.assertIsNotNone(loaded.timeline)
        self.assertEqual(loaded.timeline.items, ())
        self.assertEqual(loaded.timeline.transitions, ())


if __name__ == "__main__":
    unittest.main()
