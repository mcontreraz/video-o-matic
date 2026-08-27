"""Tests for videoomatic.composer (blends) and renderer.resolve_segment (T012).

Covers Phase C acceptance (SC-E02/E03/E04/E14, FR-E04/E05):
- cut / crossfade alpha math at p=0/0.5/1 and clamping
- blend dispatch incl. post-MVP NotImplementedError (P002)
- segment resolution: sequential timeline, window [C−td/2, C+td/2] centered on
  the cut, global fades, clamping and BPM-snapped plans.
"""

import unittest

import numpy as np

from videoomatic.composer import (
    apply_fade, blend, compose, crossfade, cut, fade_to_black, wipe,
)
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

    def test_slide_still_deferred(self):
        # P002 (FR-E05): slide stays registered for config compat but is not
        # implemented yet — fade-to-black and wipe ARE implemented.
        with self.assertRaises(NotImplementedError):
            blend("slide", frame(0), frame(0), 0.5)

    def test_blend_rejects_mismatched_shapes_with_context(self):
        # P2 (T066 review / FR-E29 / ADR-0009): the composition boundary must
        # guard against mismatched frames instead of surfacing a raw numpy
        # broadcast error. Both blend() and compose() must fail clearly.
        out, inc = frame(10, (4, 6, 3)), frame(200, (9, 16, 3))
        with self.assertRaises(ValueError) as ctx:
            blend("crossfade", out, inc, 0.5)
        self.assertIn("shape mismatch", str(ctx.exception))
        self.assertIn("crossfade", str(ctx.exception))

        class Seg:
            blend_kind = "crossfade"
            blend_progress = 0.5
            fade = None
            fade_progress = None

        with self.assertRaises(ValueError) as ctx:
            compose(Seg(), out, inc)
        self.assertIn("shape mismatch", str(ctx.exception))


# --------------------------------------------------------------------------- #
# P002 transitions (fade-to-black, directional wipe) — T011
# --------------------------------------------------------------------------- #
class TestP002Transitions(unittest.TestCase):
    def test_fade_to_black_midpoint_is_black(self):
        out, inc = frame(100), frame(200)
        mid = fade_to_black(out, inc, 0.5)
        self.assertTrue(np.array_equal(mid, np.zeros_like(mid)))

    def test_fade_to_black_endpoints(self):
        out, inc = frame(100), frame(200)
        self.assertTrue(np.array_equal(fade_to_black(out, inc, 0.0), out))
        self.assertTrue(np.array_equal(fade_to_black(out, inc, 1.0), inc))

    def test_fade_to_black_halfway_gains(self):
        # At p=0.25 the outgoing is at 50% (100 → 50).
        got = fade_to_black(frame(100), frame(200), 0.25)
        self.assertEqual(int(got[0, 0, 0]), 50)
        # At p=0.75 the incoming is at 50% (200 → 100).
        got = fade_to_black(frame(100), frame(200), 0.75)
        self.assertEqual(int(got[0, 0, 0]), 100)

    def test_wipe_left_right_front_advances(self):
        out, inc = frame(10), frame(200)
        w = 6
        # p=0 → all outgoing; p=1 → all incoming.
        self.assertTrue(np.array_equal(wipe(out, inc, 0.0), out))
        self.assertTrue(np.array_equal(wipe(out, inc, 1.0), inc))
        # p=0.5 → left half incoming, right half outgoing (6 cols → 3/3).
        got = wipe(out, inc, 0.5)
        self.assertTrue(np.array_equal(got[:, :3], inc[:, :3]))
        self.assertTrue(np.array_equal(got[:, 3:], out[:, 3:]))

    def test_wipe_right_left_reverses(self):
        out, inc = frame(10), frame(200)
        got = wipe(out, inc, 0.5, direction="right-left")
        self.assertTrue(np.array_equal(got[:, :3], out[:, :3]))
        self.assertTrue(np.array_equal(got[:, 3:], inc[:, 3:]))

    def test_wipe_vertical_directions(self):
        out, inc = frame(10), frame(200)
        h = 4
        top = wipe(out, inc, 0.5, direction="top-bottom")
        self.assertTrue(np.array_equal(top[:2], inc[:2]))
        self.assertTrue(np.array_equal(top[2:], out[2:]))
        bottom = wipe(out, inc, 0.5, direction="bottom-top")
        self.assertTrue(np.array_equal(bottom[:2], out[:2]))
        self.assertTrue(np.array_equal(bottom[2:], inc[2:]))

    def test_wipe_invalid_direction_raises(self):
        with self.assertRaises(ValueError):
            wipe(frame(0), frame(0), 0.5, direction="diagonal")

    def test_blend_dispatch_wipe_and_fade(self):
        out, inc = frame(10), frame(200)
        got = blend("wipe", out, inc, 0.5, direction="left-right")
        self.assertTrue(np.array_equal(got[:, :3], inc[:, :3]))
        self.assertTrue(np.array_equal(
            blend("fade-to-black", out, inc, 0.5), np.zeros_like(out)))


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
        # Second half: outgoing is past its end → hold its LAST DECODABLE frame
        # (5.0 itself would hit EOF at 30 fps — PR #11 P1).
        s = d.resolve_segment(5.0 + 0.1, plan)
        self.assertAlmostEqual(s.local_sec, 0.1)
        # SegmentState redondea a 6 decimales (ver resolve_segment).
        self.assertAlmostEqual(s.outgoing_local_sec, 5.0 - 1.0 / 30.0, places=6)
        # Resolved media times must always be decodable: < clip duration.
        for seg in (d.resolve_segment(5.0 - 0.1, plan),
                    d.resolve_segment(5.0 + 0.1, plan)):
            self.assertLess(seg.local_sec, 3.0)
            self.assertLess(seg.outgoing_local_sec, 5.0)

    def test_last_frame_clamped_to_decodable(self):
        # Scrub at the very end of the timeline: the last clip's local time
        # must be duration − 1/fps (last valid timestamp), never `duration`.
        plan = Director(make_project(5.0, 3.0), YOUTUBE).plan()
        d = Director(make_project(5.0, 3.0), YOUTUBE)
        s = d.resolve_segment(plan.total_duration_sec, plan)
        self.assertAlmostEqual(s.local_sec, 3.0 - 1.0 / 30.0, places=6)

    def test_snapped_hold_clamps_to_source_last_frame_and_profile_fps(self):
        project = make_project(5.0, 3.0)
        project = Project(
            name=project.name,
            sources=project.sources,
            transition=project.transition,
            overlays=project.overlays,
            voice_over=project.voice_over,
            sync_to_bpm=True,
        )
        beats = BeatInfo(
            bpm=120.0,
            beats_sec=(0.0, 4.5, 5.4, 6.3, 7.2, 8.1),
            downbeats_sec=(0.0,),
        )
        profile = ExportProfile(name="60fps", width=1920, height=1080, fps=60)
        director = Director(project, profile)
        plan = director.plan(beats)
        self.assertEqual(plan.fps, 60)
        self.assertEqual(plan.cuts[0].duration_sec, 5.4)  # timeline hold
        self.assertEqual(plan.cuts[0].media_duration_sec, 5.0)
        state = director.resolve_segment(5.2, plan)
        self.assertAlmostEqual(
            state.outgoing_local_sec,
            5.0 - 1.0 / 60.0,
            places=6,
        )

    def test_bpm_snapped_plan_respected_and_total_preserved(self):
        # PR #11 P1: real sync_to_bpm. Beats at 0.0/4.5/5.4 → cut 2 snaps from
        # 5.0 to 5.4; the total MUST stay Σ duraciones = 8.0 (FR-E04): cut 0
        # holds 0.4s (5.4) and cut 1 trims 0.4s (2.6). No 0.5s of added
        # timeline — the drift is redistributed, never invented.
        project = make_project(5.0, 3.0)
        project = Project(
            name=project.name,
            sources=project.sources,
            transition=project.transition,
            overlays=project.overlays,
            voice_over=project.voice_over,
            sync_to_bpm=True,
        )
        beats = BeatInfo(bpm=120.0,
                         beats_sec=(0.0, 4.5, 5.4, 6.3, 7.2, 8.1),
                         downbeats_sec=(0.0,))
        d = Director(project, YOUTUBE)
        plan = d.plan(beats)
        self.assertTrue(plan.cuts[1].snapped)
        self.assertAlmostEqual(plan.cuts[1].start_sec, 5.4)
        self.assertAlmostEqual(plan.total_duration_sec, 8.0)     # invariant
        self.assertAlmostEqual(plan.cuts[0].duration_sec, 5.4)   # hold 0.4s
        self.assertAlmostEqual(plan.cuts[1].duration_sec, 2.6)   # trim 0.4s
        self.assertTrue(any("snapped" in n for n in plan.notes))
        # resolve_segment respects the snapped boundary from the real plan.
        s = d.resolve_segment(5.4, plan)          # center of window [5.15, 5.65]
        self.assertAlmostEqual(s.blend_progress, 0.5)
        self.assertEqual(s.clip_index, 1)
        s = d.resolve_segment(5.0, plan)          # before the window → clip 0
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


# --------------------------------------------------------------------------- #
# Fade gain + composition path (T010, SC-E14; PR #11 P1)
# --------------------------------------------------------------------------- #
class TestApplyFadeAndCompose(unittest.TestCase):
    """Píxeles reales pasan por apply_fade / composer.compose — no solo metadatos."""

    def test_apply_fade_p1_unchanged(self):
        self.assertTrue(np.array_equal(apply_fade(frame(100), 1.0), frame(100)))

    def test_apply_fade_p0_is_black(self):
        # SC-E14: t=0 (fade-in completo) → negro real, no metadatos.
        got = apply_fade(frame(200), 0.0)
        self.assertTrue(np.array_equal(got, np.zeros_like(frame(200))))

    def test_apply_fade_p05_halves_brightness(self):
        got = apply_fade(frame(200), 0.5)
        self.assertTrue(np.array_equal(got, frame(100)))

    def test_apply_fade_clamps_out_of_range(self):
        self.assertTrue(np.array_equal(apply_fade(frame(100), -1.0), frame(0)))
        self.assertTrue(np.array_equal(apply_fade(frame(100), 3.0), frame(100)))

    def test_compose_no_blend_returns_incoming(self):
        class Seg:
            blend_kind = None
            blend_progress = None
            fade = None
            fade_progress = None

        out, inc = frame(10), frame(200)
        self.assertTrue(np.array_equal(compose(Seg(), out, inc), inc))

    def test_compose_crossfade_pixels(self):
        # SC-E03: dentro de la ventana el frame es la mezcla alfa.
        class Seg:
            blend_kind = "crossfade"
            blend_progress = 0.5
            fade = None
            fade_progress = None

        out, inc = frame(100), frame(200)
        got = compose(Seg(), out, inc)
        self.assertTrue(np.array_equal(got, frame(150)))

    def test_compose_crossfade_edges(self):
        for p, expect in ((0.0, 10), (1.0, 200)):
            class Seg:
                blend_kind = "crossfade"
                blend_progress = p
                fade = None
                fade_progress = None

            got = compose(Seg(), frame(10), frame(200))
            self.assertTrue(np.array_equal(got, frame(expect)))

    def test_compose_fade_then_blend_order(self):
        # SC-E14 aplicado DESPUÉS del blend: p_blend=0.5 + gain=0.5 → 75.
        class Seg:
            blend_kind = "crossfade"
            blend_progress = 0.5
            fade = "in"
            fade_progress = 0.5

        got = compose(Seg(), frame(100), frame(200))
        self.assertTrue(np.array_equal(got, frame(75)))

    def test_compose_fade_only_is_shared_preview_render_path(self):
        # El mismo compose() que usará preview/render (ADR-0001 Pattern A):
        # t=0 con fade-in → negro en píxeles.
        class Seg:
            blend_kind = None
            blend_progress = None
            fade = "in"
            fade_progress = 0.0

        got = compose(Seg(), frame(0), frame(120))
        self.assertTrue(np.array_equal(got, np.zeros_like(frame(120))))


# --------------------------------------------------------------------------- #
# NaN / ±inf (PR #11 P1)
# --------------------------------------------------------------------------- #
class TestResolveSegmentRejectsNonFinite(unittest.TestCase):
    def test_nan_time_raises(self):
        d = Director(make_project(5.0, 3.0), YOUTUBE)
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                d.resolve_segment(bad)

    def test_non_numeric_time_raises(self):
        d = Director(make_project(5.0, 3.0), YOUTUBE)
        with self.assertRaises(ValueError):
            d.resolve_segment("abc")

    def test_non_finite_plan_fields_raise(self):
        d = Director(make_project(5.0, 3.0), YOUTUBE)
        base = dict(project_name="x",
                    cuts=(Cut(0, 0.0, 5.0), Cut(1, 5.0, 3.0)),
                    transition_kind="crossfade", transition_duration_sec=0.5,
                    total_duration_sec=8.0)
        for field_name, value in (("total_duration_sec", float("nan")),
                                  ("transition_duration_sec", float("inf")),
                                  ("fade_in_sec", float("nan")),
                                  ("fade_out_sec", float("-inf"))):
            bad = Plan(**{**base, field_name: value})
            with self.assertRaises(ValueError):
                d.resolve_segment(1.0, bad)

    def test_non_finite_cut_fields_raise(self):
        d = Director(make_project(5.0, 3.0), YOUTUBE)
        for bad_cuts in (
            (Cut(0, float("nan"), 5.0), Cut(1, 5.0, 3.0)),
            (Cut(0, 0.0, float("inf")), Cut(1, 5.0, 3.0)),
            (Cut(0, 0.0, 5.0, media_duration_sec=float("-inf")),
             Cut(1, 5.0, 3.0)),
        ):
            plan = Plan(
                project_name="x",
                cuts=bad_cuts,
                transition_kind="crossfade",
                transition_duration_sec=0.5,
                total_duration_sec=8.0,
            )
            with self.assertRaises(ValueError):
                d.resolve_segment(1.0, plan)

    def test_invalid_plan_fps_and_non_contiguous_cuts_raise(self):
        d = Director(make_project(5.0, 3.0), YOUTUBE)
        base = dict(
            project_name="x",
            cuts=(Cut(0, 0.0, 5.0), Cut(1, 5.0, 3.0)),
            transition_kind="crossfade",
            transition_duration_sec=0.5,
            total_duration_sec=8.0,
        )
        for bad_fps in (0, -1, 30.0, float("nan")):
            with self.assertRaises(ValueError):
                d.resolve_segment(1.0, Plan(**base, fps=bad_fps))
        non_contiguous = Plan(
            **{**base, "cuts": (Cut(0, 0.0, 5.0), Cut(1, 5.1, 2.9))}
        )
        with self.assertRaises(ValueError):
            d.resolve_segment(1.0, non_contiguous)

    def test_project_validate_rejects_non_finite_fades(self):
        # NaN/±inf en fades pasan las comparaciones de rango → rechazo explícito.
        for bad in (float("nan"), float("inf"), float("-inf")):
            for kw in ({"fade_in": bad}, {"fade_out": bad}):
                project = make_project(5.0, 3.0, **kw)
                with self.assertRaises(Exception) as ctx:
                    project.validate()
                self.assertIn("finite", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
