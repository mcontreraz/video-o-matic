"""Tests for videoomatic.renderer — Director.plan (cut timeline + BPM snapping)."""

import unittest

from videoomatic.models import (
    BeatInfo,
    ClipConfig,
    ExportProfile,
    OverlayConfig,
    Project,
    TransitionConfig,
    VoiceOverConfig,
)
from videoomatic.renderer import Director

YOUTUBE = ExportProfile(name="youtube", width=1920, height=1080)


def make_project(sync_to_bpm=False):
    return Project(
        name="plan-test",
        sources=[ClipConfig(source_path="a.mp4", duration_sec=5.0),
                 ClipConfig(source_path="b.mp4", duration_sec=3.0)],
        transition=TransitionConfig(kind="crossfade", duration_sec=0.5),
        overlays=OverlayConfig(),
        voice_over=VoiceOverConfig(),
        sync_to_bpm=sync_to_bpm,
    )


class TestPlan(unittest.TestCase):
    def test_basic_cuts(self):
        plan = Director(make_project(), YOUTUBE).plan()
        self.assertEqual(plan.project_name, "plan-test")
        self.assertEqual(len(plan.cuts), 2)
        self.assertEqual(plan.cuts[0].start_sec, 0.0)
        self.assertEqual(plan.cuts[1].start_sec, 5.0)
        self.assertAlmostEqual(plan.total_duration_sec, 8.0)
        self.assertEqual(plan.transition_kind, "crossfade")

    def test_no_bpm_no_snap_when_not_requested(self):
        beats = BeatInfo(bpm=120.0, beats_sec=(1.0, 1.5, 2.0), downbeats_sec=(1.0,))
        plan = Director(make_project(sync_to_bpm=False), YOUTUBE).plan(beats)
        self.assertEqual(plan.cuts[1].start_sec, 5.0)
        self.assertFalse(plan.cuts[1].snapped)

    def test_sync_to_bpm_snaps_and_notes(self):
        # beats every 0.5s covering the whole timeline (0..7s)
        beats = BeatInfo(bpm=120.0,
                         beats_sec=tuple(round(i * 0.5, 1) for i in range(15)),
                         downbeats_sec=(0.0,))
        plan = Director(make_project(sync_to_bpm=True), YOUTUBE).plan(beats)
        # second cut starts at 5.0 → nearest beat is 5.0 (already aligned)
        self.assertEqual(plan.cuts[1].start_sec, 5.0)
        self.assertFalse(plan.cuts[1].snapped)
        self.assertEqual(plan.bpm, 120.0)

    def test_snap_moves_cut(self):
        beats = BeatInfo(bpm=120.0,
                         beats_sec=tuple(round(i * 0.5, 1) for i in range(15)),
                         downbeats_sec=(0.0,))
        project = make_project(sync_to_bpm=True)
        # force a clip whose cut lands off-grid: 4.6s duration
        project = Project(
            name="plan-test",
            sources=[ClipConfig(source_path="a.mp4", duration_sec=4.6),
                     ClipConfig(source_path="b.mp4", duration_sec=3.0)],
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(),
            voice_over=VoiceOverConfig(),
            sync_to_bpm=True,
        )
        plan = Director(project, YOUTUBE).plan(beats)
        self.assertTrue(plan.cuts[1].snapped)
        self.assertEqual(plan.cuts[1].start_sec, 4.5)  # nearest beat to 4.6
        self.assertTrue(any("snapped" in n for n in plan.notes))
        # PR #11 P1: el snap NO puede cambiar el total — la política normativa
        # es total = Σ duraciones (FR-E04). 4.6+3.0 → 7.6, redistribuido:
        # cut0 trima 0.1 (4.5) y cut1 sostiene 0.1 (3.1).
        self.assertAlmostEqual(plan.total_duration_sec, 7.6)
        self.assertAlmostEqual(plan.cuts[0].duration_sec, 4.5)
        self.assertAlmostEqual(plan.cuts[1].duration_sec, 3.1)

    def test_first_cut_stays_at_zero_with_offset_beat_grid(self):
        beats = BeatInfo(
            bpm=120.0,
            beats_sec=(0.1, 5.1, 8.1),
            downbeats_sec=(),
        )
        plan = Director(make_project(sync_to_bpm=True), YOUTUBE).plan(beats)
        self.assertEqual(plan.cuts[0].start_sec, 0.0)
        self.assertFalse(plan.cuts[0].snapped)
        self.assertAlmostEqual(
            sum(cut.duration_sec for cut in plan.cuts),
            plan.total_duration_sec,
        )

    def test_plan_without_beats_when_sync_enabled(self):
        plan = Director(make_project(sync_to_bpm=True), YOUTUBE).plan(None)
        self.assertEqual(plan.cuts[1].start_sec, 5.0)
        self.assertIsNone(plan.bpm)

    def test_resolve_segment_consumes_linked_av_tempo_map(self):
        from videoomatic.mix_planner import plan_mix
        from videoomatic.models import AudioAnalysis
        from videoomatic.tempo import source_time_for_frame

        project = make_project(sync_to_bpm=True)

        def analysis(bpm):
            beats = tuple(i * 60.0 / bpm for i in range(20))
            return AudioAnalysis(duration_sec=8.0, sample_rate=22050,
                                 bpm=bpm, tempo_confidence=0.99,
                                 beats_sec=beats, backend="fixture")

        plan = plan_mix(project, [analysis(128.0), analysis(124.0)],
                        phase_lock_available=True, fps=YOUTUBE.fps)
        director = Director(project, YOUTUBE)
        state = director.resolve_segment(5.5, plan)
        tempo = plan.transitions[0].tempo_match
        self.assertAlmostEqual(state.local_sec,
                               source_time_for_frame(5.5, tempo), places=6)
        self.assertNotAlmostEqual(state.local_sec, 5.5 - plan.cuts[1].start_sec)


if __name__ == "__main__":
    unittest.main()
