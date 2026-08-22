"""Tests for videoomatic.composer (blends) and renderer.resolve_segment (T012).

Covers Phase C acceptance (SC-E02/E03/E04/E14, FR-E04/E05):
- cut / crossfade alpha math at p=0/0.5/1 and clamping
- blend dispatch incl. post-MVP NotImplementedError (P002)
- segment resolution: sequential timeline, window [C−td/2, C+td/2] centered on
  the cut, global fades, clamping and BPM-snapped plans.
"""

import unittest

import numpy as np

from videoomatic.composer import blend, crossfade, cut
from videoomatic.models import (
    BeatInfo,
    ClipConfig,
    ExportProfile,
    OverlayConfig,
    Project,
    TransitionConfig,
    VoiceOverConfig,
)
from videoomatic.renderer import Cut, Director, Plan

YOUTUBE = ExportProfile(name="youtube", width=1920, height=1080)


def frame(value: int, shape=(4, 6, 3)) -> np.ndarray:
    """A solid BGR-ish frame with pixel value `value` in every channel."""
    return np.full(shape, value, dtype=np.uint8)


# --------------------------------------------------------------------------- #
# Composer blends (T010, SC-E03)
# --------------------------------------------------------------------------- #
class TestBlends(unittest.TestCase):
    def test_cut_returns_incoming_regardless_of_progress(self):
        out, inc = frame(10), frame(200)
        for p in (0.0, 0.5, 1.0, -1.0, 2.0):
            self.assertTrue(np.array_equal(cut(out, inc, p), inc))

    def test_crossfade_p0_is_pure_outgoing(self):
        out, inc = frame(10), frame(200)
        self.assertTrue(np.array_equal(crossfade(out, inc, 0.0), out))

    def test_crossfade_p1_is_pure_incoming(self):
        out, inc = frame(10), frame(200)
        self.assertTrue(np.array_equal(crossfade(out, inc, 1.0), inc))

    def test_crossfade_p05_is_equal_mix(self):
        out, inc = frame(100), frame(200)
        got = crossfade(out, inc, 0.5)
        self.assertTrue(np.array_equal(got, frame(150)))

    def test_crossfade_clamps_progress_out_of_range(self):
        out, inc = frame(100), frame(200)
        self.assertTrue(np.array_equal(crossfade(out, inc, -3.0), out))
        self.assertTrue(np.array_equal(crossfade(out, inc, 7.0), inc))

    def test_crossfade_returns_uint8(self):
        got = crossfade(frame(10), frame(200), 0.5)
        self.assertEqual(got.dtype, np.uint8)

    def test_crossfade_gradient(self):
        # A mid-shade must interpolate, not truncate to either side.
        got = crossfade(frame(0), frame(255), 0.25)
        self.assertEqual(int(got[0, 0, 0]), 63)


class TestBlendDispatch(unittest.TestCase):
    def test_dispatch_cut_and_crossfade(self):
        out, inc = frame(10), frame(200)
        self.assertTrue(np.array_equal(blend("cut", out, inc, 0.5), inc))
        self.assertTrue(np.array_equal(blend("crossfade", out, inc, 0.0), out))

    def test_invalid_kind_raises(self):
        with self.assertRaises(ValueError):
            blend("teleport", frame(0), frame(0), 0.5)

    def test_post_mvp_kinds_raise_not_implemented(self):
        # P002: registered for config compat but not implemented (ADR-0007).
        for kind in ("fade-to-black", "wipe", "slide"):
            with self.assertRaises(NotImplementedError):
                blend(kind, frame(0), frame(0), 0.5)


# --------------------------------------------------------------------------- #
# Segment resolution (T012, FR-E04)
# --------------------------------------------------------------------------- #
def make_project(*durations, kind="crossfade", td=0.5,
                 fade_in=0.0, fade_out=0.0):
    return Project(
        name="compose-test",
        sources=[
            ClipConfig(source_path=f"c{i}.mp4", duration_sec=d)
            for i, d in enumerate(durations)
        ],
        transition=TransitionConfig(kind=kind, duration_sec=td),
        overlays=OverlayConfig(),
        voice_over=VoiceOverConfig(),
        fade_in_sec=fade_in,
        fade_out_sec=fade_out,
    )


class TestResolveSegmentTimeline(unittest.TestCase):
    def test_cut_transition_flips_at_boundary(self):
        plan = Director(make_project(5.0, 3.0, kind="cut"), YOUTUBE).plan()
        d = Director(make_project(5.0, 3.0, kind="cut"), YOUTUBE)
        s = d.resolve_segment(2.0, plan)
        self.assertEqual(s.clip_index, 0)
        self.assertAlmostEqual(s.local_sec, 2.0)
        self.assertIsNone(s.blend_kind)
        self.assertIsNone(s.blend_progress)
        self.assertIsNone(s.outgoing_index)

        s = d.resolve_segment(5.0, plan)   # exactly at the cut → incoming only
        self.assertEqual(s.clip_index, 1)
        self.assertAlmostEqual(s.local_sec, 0.0)

        s = d.resolve_segment(6.5, plan)
        self.assertEqual(s.clip_index, 1)
        self.assertAlmostEqual(s.local_sec, 1.5)

    def test_sequential_total_equals_sum_of_durations(self):
        plan = Director(make_project(5.0, 3.0, 2.0), YOUTUBE).plan()
        self.assertAlmostEqual(plan.total_duration_sec, 10.0)

    def test_window_centered_on_cut_p0_p1(self):
        plan = Director(make_project(5.0, 3.0, td=0.5), YOUTUBE).plan()
        d = Director(make_project(5.0, 3.0, td=0.5), YOUTUBE)

        s = d.resolve_segment(5.0 - 0.25, plan)   # C − td/2 → p=0
        self.assertEqual(s.blend_kind, "crossfade")
        self.assertAlmostEqual(s.blend_progress, 0.0)
        self.assertEqual(s.outgoing_index, 0)
        self.assertEqual(s.clip_index, 1)        # incoming is active

        s = d.resolve_segment(5.0, plan)          # center → p=0.5
        self.assertAlmostEqual(s.blend_progress, 0.5)

        s = d.resolve_segment(5.0 + 0.25, plan)   # C + td/2 → p=1
        self.assertAlmostEqual(s.blend_progress, 1.0)

    def test_outside_window_no_blend(self):
        plan = Director(make_project(5.0, 3.0, td=0.5), YOUTUBE).plan()
        d = Director(make_project(5.0, 3.0, td=0.5), YOUTUBE)
        s = d.resolve_segment(4.0, plan)          # before window
        self.assertIsNone(s.blend_kind)
        self.assertEqual(s.clip_index, 0)
        s = d.resolve_segment(6.0, plan)          # after window
        self.assertIsNone(s.blend_kind)
        self.assertEqual(s.clip_index, 1)

    def test_local_time_clamps_hold_boundary_frames(self):
        plan = Director(make_project(5.0, 3.0, td=0.5), YOUTUBE).plan()
        d = Director(make_project(5.0, 3.0, td=0.5), YOUTUBE)
        # First half of the window: incoming hasn't started → hold its frame 0.
        s = d.resolve_segment(5.0 - 0.1, plan)
        self.assertAlmostEqual(s.local_sec, 0.0)
        self.assertAlmostEqual(s.outgoing_local_sec, 4.9)
        # Second half: outgoing is past its end → hold its last frame.
        s = d.resolve_segment(5.0 + 0.1, plan)
        self.assertAlmostEqual(s.local_sec, 0.1)
        self.assertAlmostEqual(s.outgoing_local_sec, 5.0)

    def test_bpm_snapped_plan_respected(self):
        # Simulate a snapped plan: second cut lands on 5.5 instead of 5.0.
        plan = Plan(
            project_name="snapped",
            cuts=(Cut(index=0, start_sec=0.0, duration_sec=5.0, snapped=False),
                  Cut(index=1, start_sec=5.5, duration_sec=3.0, snapped=True)),
            transition_kind="crossfade",
            transition_duration_sec=0.5,
            total_duration_sec=8.5,
        )
        d = Director(make_project(5.0, 3.0), YOUTUBE)
        s = d.resolve_segment(5.5, plan)         # snapped boundary
        self.assertAlmostEqual(s.blend_progress, 0.5)
        self.assertEqual(s.clip_index, 1)
        s = d.resolve_segment(5.1, plan)         # outside window → still clip 0
        self.assertEqual(s.clip_index, 0)

    def test_plan_from_director_matches_resolved(self):
        project = make_project(5.0, 3.0)
        director = Director(project, YOUTUBE)
        plan = director.plan()
        self.assertAlmostEqual(plan.fade_in_sec, 0.0)
        s = director.resolve_segment(5.1)        # uses the cached plan
        self.assertAlmostEqual(s.blend_progress, 0.7)

    def test_empty_plan_raises(self):
        d = Director(make_project(5.0, 3.0), YOUTUBE)
        empty = Plan(project_name="x", cuts=(), transition_kind="cut",
                     transition_duration_sec=0.0, total_duration_sec=0.0)
        with self.assertRaises(ValueError):
            d.resolve_segment(1.0, empty)


class TestResolveSegmentGlobalFades(unittest.TestCase):
    def test_fade_in(self):
        plan = Director(make_project(5.0, 3.0, fade_in=1.0), YOUTUBE).plan()
        d = Director(make_project(5.0, 3.0, fade_in=1.0), YOUTUBE)
        s = d.resolve_segment(0.0, plan)
        self.assertEqual(s.fade, "in")
        self.assertAlmostEqual(s.fade_progress, 0.0)   # black at t=0
        s = d.resolve_segment(0.5, plan)
        self.assertAlmostEqual(s.fade_progress, 0.5)
        s = d.resolve_segment(1.0, plan)
        self.assertAlmostEqual(s.fade_progress, 1.0)   # full at t=fade_in
        s = d.resolve_segment(2.0, plan)
        self.assertIsNone(s.fade)

    def test_fade_out(self):
        plan = Director(make_project(5.0, 3.0, fade_out=1.0), YOUTUBE).plan()
        d = Director(make_project(5.0, 3.0, fade_out=1.0), YOUTUBE)
        total = plan.total_duration_sec                 # 8.0
        s = d.resolve_segment(total - 1.0, plan)
        self.assertEqual(s.fade, "out")
        self.assertAlmostEqual(s.fade_progress, 1.0)
        s = d.resolve_segment(total - 0.5, plan)
        self.assertAlmostEqual(s.fade_progress, 0.5)
        s = d.resolve_segment(total, plan)
        self.assertAlmostEqual(s.fade_progress, 0.0)    # black at end
        s = d.resolve_segment(total - 2.0, plan)
        self.assertIsNone(s.fade)

    def test_no_fade_when_zero(self):
        plan = Director(make_project(5.0, 3.0), YOUTUBE).plan()
        d = Director(make_project(5.0, 3.0), YOUTUBE)
        for t in (0.0, plan.total_duration_sec):
            s = d.resolve_segment(t, plan)
            self.assertIsNone(s.fade)

    def test_overlapping_fades_rejected_by_validation(self):
        # fade_in + fade_out > total is a degenerate config → rejected.
        project = make_project(2.0, fade_in=2.0, fade_out=2.0)
        with self.assertRaises(Exception) as ctx:
            project.validate()
        self.assertIn("must not overlap", str(ctx.exception))

    def test_fades_combine_with_blend_state(self):
        # A fade covering the last transition window keeps both states live.
        project = make_project(5.0, 3.0, td=1.0, fade_out=4.0)
        plan = Director(project, YOUTUBE).plan()
        d = Director(project, YOUTUBE)
        total = plan.total_duration_sec                     # 8.0
        s = d.resolve_segment(5.0, plan)                    # center of last window
        self.assertEqual(s.fade, "out")
        self.assertEqual(s.clip_index, 1)
        self.assertAlmostEqual(s.blend_progress, 0.5)       # inside window too
        self.assertAlmostEqual(s.fade_progress, 0.75)


class TestResolveSegmentLimits(unittest.TestCase):
    def test_time_below_zero_clamps_to_start(self):
        plan = Director(make_project(5.0, 3.0), YOUTUBE).plan()
        d = Director(make_project(5.0, 3.0), YOUTUBE)
        s = d.resolve_segment(-3.0, plan)
        self.assertAlmostEqual(s.time_sec, 0.0)
        self.assertEqual(s.clip_index, 0)
        self.assertAlmostEqual(s.local_sec, 0.0)

    def test_time_above_total_clamps_to_end(self):
        plan = Director(make_project(5.0, 3.0), YOUTUBE).plan()
        d = Director(make_project(5.0, 3.0), YOUTUBE)
        s = d.resolve_segment(999.0, plan)
        self.assertAlmostEqual(s.time_sec, plan.total_duration_sec)
        self.assertEqual(s.clip_index, 1)

    def test_three_clip_middle_window(self):
        plan = Director(make_project(2.0, 2.0, 2.0, td=0.5), YOUTUBE).plan()
        d = Director(make_project(2.0, 2.0, 2.0, td=0.5), YOUTUBE)
        s = d.resolve_segment(4.0, plan)                # boundary 2→3 at C=4
        self.assertEqual(s.clip_index, 2)
        self.assertAlmostEqual(s.blend_progress, 0.5)
        self.assertEqual(s.outgoing_index, 1)


if __name__ == "__main__":
    unittest.main()
