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
    add_item,
    move_item,
    new_item_id,
    overlay_config_from_timeline,
    remove_item,
    resolve_boundary_overlaps,
    set_item_z_order,
    timeline_from_project,
    transition_cue_for,
    transition_for_boundary,
    trim_item,
    upsert_transition_cue,
    validate_boundary_overlap,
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


# --------------------------------------------------------------------------- #
# T070 — pure temporal mutations (FR-E36): the GUI applies these to edit.
# --------------------------------------------------------------------------- #
class TestTimelineMutations(unittest.TestCase):
    def _tl(self):
        return Timeline(items=(
            TextTimelineItem(id="text-0", start_sec=0.0, end_sec=8.0,
                             text="T"),
            ImageTimelineItem(id="image-0", start_sec=2.0, end_sec=6.0,
                              path="p.png"),
        ), transitions=())

    def test_new_item_id_skips_used(self):
        self.assertEqual(new_item_id(self._tl(), "image"), "image-1")
        self.assertEqual(new_item_id(Timeline(), "text"), "text-0")

    def test_add_item_appends_and_validates(self):
        tl = add_item(self._tl(), VideoTimelineItem(
            id="video-0", start_sec=1.0, end_sec=3.0, path="cta.mp4"))
        self.assertEqual([it.id for it in tl.items],
                         ["text-0", "image-0", "video-0"])
        with self.assertRaises(Exception):
            add_item(tl, ImageTimelineItem(
                id="image-0", start_sec=0.0, end_sec=1.0, path="x.png"))

    def test_remove_item(self):
        tl = remove_item(self._tl(), "image-0")
        self.assertEqual([it.id for it in tl.items], ["text-0"])
        # unknown id is a no-op
        self.assertEqual(len(remove_item(tl, "nope").items), 1)

    def test_move_item_preserves_duration(self):
        tl = move_item(self._tl(), "image-0", 3.5)
        img = next(it for it in tl.items if it.id == "image-0")
        self.assertEqual((img.start_sec, img.end_sec), (3.5, 7.5))

    def test_move_item_clamps_to_zero(self):
        tl = move_item(self._tl(), "image-0", -1.0)
        img = next(it for it in tl.items if it.id == "image-0")
        self.assertEqual((img.start_sec, img.end_sec), (0.0, 4.0))

    def test_move_item_unknown_id_raises(self):
        with self.assertRaises(Exception):
            move_item(self._tl(), "ghost", 1.0)

    def test_trim_item_edges_are_independent(self):
        tl = trim_item(self._tl(), "image-0", start_sec=3.0)
        img = next(it for it in tl.items if it.id == "image-0")
        self.assertEqual((img.start_sec, img.end_sec), (3.0, 6.0))
        tl = trim_item(self._tl(), "image-0", end_sec=5.0)
        img = next(it for it in tl.items if it.id == "image-0")
        self.assertEqual((img.start_sec, img.end_sec), (2.0, 5.0))

    def test_trim_item_minimum_duration(self):
        tl = trim_item(self._tl(), "image-0", start_sec=9.0, minimum_sec=0.5)
        img = next(it for it in tl.items if it.id == "image-0")
        self.assertEqual((img.start_sec, img.end_sec), (5.5, 6.0))
        tl = trim_item(self._tl(), "image-0", end_sec=0.0, minimum_sec=0.5)
        img = next(it for it in tl.items if it.id == "image-0")
        self.assertEqual((img.start_sec, img.end_sec), (2.0, 2.5))

    def test_trim_item_never_stretches(self):
        # Only the touched edge moves — the other edge keeps its value.
        tl = trim_item(self._tl(), "text-0", start_sec=1.0)
        txt = next(it for it in tl.items if it.id == "text-0")
        self.assertEqual(txt.end_sec, 8.0)
        tl = trim_item(self._tl(), "text-0", end_sec=5.0)
        txt = next(it for it in tl.items if it.id == "text-0")
        self.assertEqual(txt.start_sec, 0.0)

    def test_set_z_order(self):
        tl = set_item_z_order(self._tl(), "image-0", 42)
        img = next(it for it in tl.items if it.id == "image-0")
        self.assertEqual(img.z_order, 42)

    def test_upsert_transition_cue_replaces(self):
        tl = Timeline(transitions=(
            TransitionCue(id="transition-0", boundary_index=0,
                          kind="crossfade", overlap_sec=1.0),))
        tl = upsert_transition_cue(tl, TransitionCue(
            id="transition-0", boundary_index=0, kind="crossfade",
            overlap_sec=2.5, source="manual"))
        self.assertEqual(len(tl.transitions), 1)
        self.assertEqual(tl.transitions[0].overlap_sec, 2.5)
        self.assertEqual(tl.transitions[0].source, "manual")

    def test_transition_cue_for(self):
        tl = Timeline(transitions=(
            TransitionCue(id="c0", boundary_index=0, kind="cut",
                          overlap_sec=0.0),))
        self.assertIsNotNone(transition_cue_for(tl, 0))
        self.assertIsNone(transition_cue_for(tl, 1))


class TestBoundaryOverlapResolution(unittest.TestCase):
    def _default(self):
        return TransitionConfig(kind="crossfade", duration_sec=1.0)

    def test_empty_timeline_inherits_default(self):
        resolved = resolve_boundary_overlaps(Timeline(), 3, self._default())
        self.assertEqual(resolved, (("crossfade", 1.0), ("crossfade", 1.0)))

    def test_manual_override_wins_and_auto_inherits(self):
        tl = Timeline(transitions=(
            TransitionCue(id="c0", boundary_index=0, kind="crossfade",
                          overlap_sec=2.5, source="manual"),))
        resolved = resolve_boundary_overlaps(tl, 3, self._default())
        self.assertEqual(resolved[0], ("crossfade", 2.5))
        self.assertEqual(resolved[1], ("crossfade", 1.0))

    def test_cut_boundary_forces_zero_overlap(self):
        tl = Timeline(transitions=(
            TransitionCue(id="c0", boundary_index=0, kind="cut",
                          overlap_sec=2.5, source="manual"),))
        resolved = resolve_boundary_overlaps(tl, 2, self._default())
        self.assertEqual(resolved, (("cut", 0.0),))

    def test_overlap_must_fit_both_clips(self):
        validate_boundary_overlap("crossfade", 1.0, 2.0, 3.0)
        with self.assertRaises(Exception):
            validate_boundary_overlap("crossfade", 2.0, 2.0, 3.0)
        with self.assertRaises(Exception):
            validate_boundary_overlap("crossfade", 2.5, 3.0, 2.0)
        with self.assertRaises(Exception):
            validate_boundary_overlap("cut", 1.0, 3.0, 3.0)
        validate_boundary_overlap("cut", 0.0, 3.0, 3.0)


# --------------------------------------------------------------------------- #
# T070 — cue windows painted on the shared plan clock (FR-E35).
# --------------------------------------------------------------------------- #
class TestCueWindows(unittest.TestCase):
    def _plan(self, starts=(0.0, 4.0), td=1.0, kind="crossfade"):
        from types import SimpleNamespace
        cuts = tuple(
            SimpleNamespace(start_sec=s, duration_sec=4.0, index=i,
                            snapped=False, media_duration_sec=4.0,
                            media_start_sec=0.0)
            for i, s in enumerate(starts))
        return SimpleNamespace(cuts=cuts, transition_kind=kind,
                               transition_duration_sec=td,
                               total_duration_sec=starts[-1] + 4.0)

    def test_phase_j_windows_follow_cues(self):
        from videoomatic.timeline_widget import cue_windows
        tl = Timeline(transitions=(
            TransitionCue(id="c0", boundary_index=0, kind="crossfade",
                          overlap_sec=1.5, source="manual"),))
        wins = cue_windows(self._plan(), tl,
                           TransitionConfig(kind="crossfade", duration_sec=1.0))
        self.assertEqual(len(wins), 1)
        self.assertEqual((wins[0].start_sec, wins[0].end_sec), (4.0, 5.5))
        self.assertEqual(wins[0].source, "manual")

    def test_phase_j_cut_boundary_is_a_point(self):
        from videoomatic.timeline_widget import cue_windows
        tl = Timeline(transitions=(
            TransitionCue(id="c0", boundary_index=0, kind="cut",
                          overlap_sec=1.5, source="manual"),))
        wins = cue_windows(self._plan(), tl,
                           TransitionConfig(kind="crossfade", duration_sec=1.0))
        self.assertEqual(len(wins), 1)
        self.assertEqual((wins[0].start_sec, wins[0].end_sec), (4.0, 4.0))

    def test_legacy_windows_are_centered(self):
        from videoomatic.timeline_widget import cue_windows
        wins = cue_windows(self._plan(), None,
                           TransitionConfig(kind="crossfade", duration_sec=1.0))
        self.assertEqual(len(wins), 1)
        self.assertEqual((wins[0].start_sec, wins[0].end_sec), (3.5, 4.5))
        self.assertEqual(wins[0].source, "legacy")

    def test_legacy_cut_has_no_windows(self):
        from videoomatic.timeline_widget import cue_windows
        wins = cue_windows(self._plan(kind="cut", td=0.0), None,
                           TransitionConfig(kind="cut", duration_sec=0.0))
        self.assertEqual(wins, ())
