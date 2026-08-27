"""Tests for videoomatic.mix_planner (Phase E, T024; FR-E16, SC-E10).

Covers snap_timeline (single snapping implementation, shared with
Director.plan) and plan_mix: SelectedClipRange integration, BGM beat snapping
within one frame, low-confidence deterministic fallback, and plan
persistence.
"""

import unittest
from dataclasses import replace

from videoomatic.mix_planner import (
    BEAT_SNAP_CONFIDENCE,
    MixPlan,
    effective_durations,
    plan_mix,
    snap_timeline,
)
from videoomatic.models import (
    AudioAnalysis,
    ClipConfig,
    ExportProfile,
    OverlayConfig,
    Project,
    SelectedClipRange,
    TransitionConfig,
    VoiceOverConfig,
)
from videoomatic.persistence import (
    audio_analysis_from_dict,
    audio_analysis_to_dict,
    mix_plan_from_dict,
    mix_plan_to_dict,
    transition_plan_from_dict,
    transition_plan_to_dict,
)

YOUTUBE = ExportProfile(name="youtube", width=1920, height=1080)
FRAME_SEC = 1.0 / 30.0


def make_project(*durations, sync=True, kind="crossfade", td=0.5):
    return Project(
        name="planner-test",
        sources=[ClipConfig(source_path=f"c{i}.mp4", duration_sec=d)
                 for i, d in enumerate(durations)],
        transition=TransitionConfig(kind=kind, duration_sec=td),
        overlays=OverlayConfig(),
        voice_over=VoiceOverConfig(),
        sync_to_bpm=sync,
    )


def make_analysis(bpm=120.0, beats=None, confidence=0.95, duration=8.0):
    beats = beats if beats is not None else tuple(round(i * 0.5, 3)
                                                  for i in range(1, 17))
    return AudioAnalysis(duration_sec=duration, sample_rate=22050, bpm=bpm,
                         tempo_confidence=confidence, beats_sec=beats,
                         backend="librosa", backend_version="1.0.0")


class TestSnapTimeline(unittest.TestCase):
    def test_no_beats_is_sequential(self):
        starts, flags, effective, notes = snap_timeline([5.0, 3.0], ())
        self.assertEqual(starts, [0.0, 5.0])
        self.assertEqual(flags, [False, False])
        self.assertEqual(effective, [5.0, 3.0])
        self.assertEqual(notes, [])

    def test_first_cut_never_snaps(self):
        # The timeline origin is structural (Phase C): cut 0 stays at 0.
        starts, flags, _, _ = snap_timeline([5.0, 3.0], (4.5, 5.4, 6.3))
        self.assertEqual(starts[0], 0.0)
        self.assertFalse(flags[0])

    def test_snap_redistributes_total(self):
        starts, flags, effective, notes = snap_timeline([5.0, 3.0],
                                                        (0.0, 4.5, 5.4))
        self.assertEqual(starts, [0.0, 5.4])       # 5.0 → nearest beat 5.4
        self.assertTrue(flags[1])
        self.assertAlmostEqual(sum(effective), 8.0)   # FR-E04 invariant
        self.assertEqual(effective, [5.4, 2.6])
        self.assertTrue(any("snapped" in n for n in notes))

    def test_backward_snap_keeps_timeline_ordered(self):
        # Nearest beat lands BEFORE the content boundary (4.6 → 4.5): the cut
        # trims and the total stays Σ durations — never negative/overlapping.
        starts, flags, effective, notes = snap_timeline([4.6, 3.0],
                                                        (0.0, 4.5, 5.0))
        self.assertEqual(starts, [0.0, 4.5])
        self.assertTrue(flags[1])
        self.assertEqual(effective, [4.5, 3.1])
        self.assertAlmostEqual(sum(effective), 7.6)
        self.assertTrue(all(d > 0 for d in effective))
        self.assertTrue(any("snapped" in n for n in notes))

    def test_beats_exhausted_no_zero_duration_cuts(self):
        # PR #13 review: grid ends before the timeline → no zero-length cuts,
        # total stays Σ durations (FR-E04).
        starts, flags, effective, notes = snap_timeline(
            [5.0, 3.0, 3.0], tuple(round(i * 0.5, 1) for i in range(1, 11)))
        self.assertEqual(effective, [5.0, 3.0, 3.0])
        self.assertAlmostEqual(sum(effective), 11.0)
        self.assertTrue(all(d > 0 for d in effective))
        self.assertTrue(any("feasible window" in n for n in notes))

    def test_sparse_beat_after_total_uses_temporal_fallback(self):
        # PR #13 review: the only beat lies beyond the total → fallback keeps
        # [1, 1]; the old code returned [5, 0] (sum 5 ≠ 2, FR-E04 violation).
        starts, flags, effective, notes = snap_timeline([1.0, 1.0], (5.0,))
        self.assertEqual(effective, [1.0, 1.0])
        self.assertAlmostEqual(sum(effective), 2.0)
        self.assertFalse(any(flags))
        self.assertTrue(any("feasible window" in n for n in notes))

    def test_far_forward_beat_reserves_every_remaining_cut(self):
        # A feasible beat for the next boundary is not feasible for the whole
        # remaining timeline unless it leaves positive space for every cut.
        starts, _, effective, _ = snap_timeline(
            [5.0, 5.0, 5.0, 5.0], (19.0,))
        self.assertTrue(all(d > 0 for d in effective))
        self.assertEqual(len(set(starts)), len(starts))
        self.assertAlmostEqual(sum(effective), 20.0)

    def test_transition_duration_is_reserved(self):
        _, _, effective, _ = snap_timeline(
            [5.0, 5.0, 5.0, 5.0], (19.0,), min_duration_sec=0.5)
        self.assertTrue(all(d > 0.5 for d in effective))


class TestPlanMix(unittest.TestCase):
    def test_auto_cue_removes_silent_edges_before_crossfade(self):
        project = make_project(10.0, 10.0, td=2.0)
        analyses = (
            replace(make_analysis(duration=10.0),
                    audible_start_sec=1.0, audible_end_sec=8.0),
            replace(make_analysis(duration=10.0),
                    audible_start_sec=2.0, audible_end_sec=9.0),
        )
        plan = plan_mix(project, analyses, phase_lock_available=False)
        self.assertEqual([c.media_start_sec for c in plan.cuts], [1.0, 3.0])
        self.assertEqual([c.media_duration_sec for c in plan.cuts], [6.0, 6.0])
        self.assertEqual([c.start_sec for c in plan.cuts], [0.0, 6.0])
        self.assertEqual(plan.total_duration_sec, 12.0)
        self.assertTrue(any("auto cue 1.00s → 7.00s" in n for n in plan.notes))

        from videoomatic.renderer import Director

        state = Director(project, YOUTUBE).resolve_segment(
            5.5, Director(project, YOUTUBE)._plan_from_mix(plan))
        self.assertEqual(state.blend_kind, "crossfade")
        self.assertEqual(state.outgoing_index, 0)
        self.assertEqual(state.clip_index, 1)

    def test_auto_cue_never_changes_fixed_ranges(self):
        project = make_project(10.0, 10.0, td=2.0)
        ranges = tuple(
            SelectedClipRange(clip_index=i, start_sec=0.0,
                              duration_sec=10.0, automatic=False)
            for i in range(2))
        analyses = tuple(
            replace(make_analysis(duration=10.0),
                    audible_start_sec=2.0, audible_end_sec=8.0)
            for _ in range(2))
        plan = plan_mix(project, analyses, ranges,
                        phase_lock_available=False)
        self.assertEqual([c.media_start_sec for c in plan.cuts], [0.0, 0.0])
        self.assertEqual([c.media_duration_sec for c in plan.cuts], [10.0, 10.0])
        self.assertFalse(any("auto cue" in n for n in plan.notes))

    def test_auto_cue_never_snaps_to_late_beat(self):
        # T074 / SC-E35 regression: the auto cue anchors to the FIRST audible
        # sample, never to the first detected beat. A clip whose audio begins at
        # t=0 but whose first beat is late (2.5 s) must keep cue_start == 0.0.
        project = make_project(4.0, 4.0, td=1.0)
        analyses = (
            replace(make_analysis(duration=4.0),
                    audible_start_sec=0.0, audible_end_sec=4.0,
                    bpm=120.0, tempo_confidence=0.9,
                    beats_sec=(2.5, 3.0, 3.5)),
            replace(make_analysis(duration=4.0),
                    audible_start_sec=0.0, audible_end_sec=4.0,
                    bpm=120.0, tempo_confidence=0.9,
                    beats_sec=(0.0, 0.5, 1.0)),
        )
        plan = plan_mix(project, analyses, sync_to_bpm=True)
        notes = [n for n in plan.notes if "auto cue" in n]
        self.assertTrue(notes, "expected an auto-cue note")
        # Clip 1 (index 0) cue starts at its audible start (0.0), not the beat.
        self.assertTrue(any("auto cue 0.00s" in n for n in notes), notes)
        # Assert on the actual cut, not just the note text (PR #40 review P2).
        self.assertAlmostEqual(plan.cuts[0].media_start_sec, 0.0, delta=FRAME_SEC)
        self.assertGreater(plan.cuts[0].media_duration_sec, 1.0)

    def test_auto_cue_trims_silence_within_selected_range(self):
        # PR #40 review P1: silence inside the SELECTED range is trimmed, not
        # only silence at the file edges. Clip 1's selected range begins at
        # t=1.0, inside a 1.0-1.5 s silent span -> cue starts at ~1.5 s.
        project = make_project(4.0, 4.0, td=1.0)
        project = replace(
            project,
            sources=[replace(s, start_offset_sec=1.0, selection_mode="auto")
                     if i == 0 else s
                     for i, s in enumerate(project.sources)])
        analyses = (
            replace(make_analysis(duration=4.0),
                    audible_start_sec=0.0, audible_end_sec=4.0,
                    silence_intervals=((1.0, 1.5),)),
            replace(make_analysis(duration=4.0),
                    audible_start_sec=0.0, audible_end_sec=4.0),
        )
        plan = plan_mix(project, analyses, sync_to_bpm=True)
        cut0 = plan.cuts[0]
        # The cut begins after the silent span within its selected range.
        self.assertAlmostEqual(cut0.media_start_sec, 1.5, delta=FRAME_SEC)
        notes = [n for n in plan.notes if "auto cue" in n]
        self.assertTrue(notes, "expected an auto-cue note trimming silence")

    def test_no_bgm_time_based_fallback(self):
        plan = plan_mix(make_project(5.0, 3.0), None)
        self.assertEqual(plan.sync_source, "time-based")
        self.assertEqual(plan.confidence, 0.0)
        self.assertEqual(plan.total_duration_sec, 8.0)
        self.assertEqual([c.start_sec for c in plan.cuts], [0.0, 5.0])
        self.assertFalse(any(c.snapped for c in plan.cuts))

    def test_low_confidence_never_fakes_sync(self):
        low = make_analysis(confidence=0.4)   # below MIN_TEMPO_CONFIDENCE
        plan = plan_mix(make_project(5.0, 3.0), [low, low])
        self.assertEqual(plan.sync_source, "time-based")
        self.assertFalse(any(c.snapped for c in plan.cuts))
        self.assertTrue(any("confidence" in n for n in plan.notes))

    def test_bgm_beats_snap_within_frame(self):
        analysis = make_analysis(bpm=120.0)
        plan = plan_mix(make_project(5.0, 3.0), [analysis])
        self.assertEqual(plan.sync_source, "track-beats")
        self.assertEqual(plan.bpm, 120.0)
        self.assertAlmostEqual(plan.confidence, analysis.tempo_confidence)
        # Every non-first cut lands on a beat within one frame (SC-E10).
        for cut in plan.cuts[1:]:
            nearest = min(analysis.beats_sec, key=lambda b: abs(b - cut.start_sec))
            self.assertLess(abs(cut.start_sec - nearest), FRAME_SEC)
        self.assertAlmostEqual(plan.total_duration_sec, 8.0)  # invariant

    def test_sync_to_bpm_false_ignores_analysis(self):
        analysis = make_analysis()
        plan = plan_mix(make_project(5.0, 3.0, sync=False), [analysis])
        self.assertEqual(plan.sync_source, "time-based")
        self.assertFalse(any(c.snapped for c in plan.cuts))

    def test_selected_clip_ranges_drive_durations(self):
        ranges = (SelectedClipRange(clip_index=0, start_sec=1.0, duration_sec=3.0,
                                    automatic=True),
                  SelectedClipRange(clip_index=1, start_sec=0.5, duration_sec=2.0,
                                    automatic=True))
        plan = plan_mix(make_project(5.0, 3.0), None, ranges)
        self.assertEqual(plan.total_duration_sec, 5.0)
        self.assertEqual([c.duration_sec for c in plan.cuts], [3.0, 2.0])
        self.assertEqual([c.start_sec for c in plan.cuts], [0.0, 3.0])

    def test_ranges_persisted_in_full(self):
        # PR #13 review: the FULL SelectedClipRange rides on the plan (start,
        # candidate, score, reasons) so preview/render know which fragment to
        # trim (FR-E26/SC-E24) — not just the effective duration.
        ranges = (SelectedClipRange(clip_index=0, start_sec=30.0, duration_sec=3.0,
                                    automatic=True, candidate_index=4, score=0.87,
                                    reasons=("best-motion", "no-leadin")),)
        plan = plan_mix(make_project(5.0, 3.0), None, ranges)
        self.assertEqual(plan.ranges, tuple(ranges))
        persisted = mix_plan_from_dict(mix_plan_to_dict(plan))
        self.assertEqual(persisted.ranges, tuple(ranges))   # full object equality
        r = persisted.ranges[0]
        self.assertEqual(r.start_sec, 30.0)
        self.assertEqual(r.candidate_index, 4)
        self.assertAlmostEqual(r.score, 0.87)
        self.assertEqual(r.reasons, ("best-motion", "no-leadin"))

    def test_media_duration_carries_decodable_fragment(self):
        # PR #13 review: a snap that EXTENDS the effective duration past the
        # selected fragment (3.0 → 3.5) must not make the decoder ask for
        # beyond-EOF frames — media_duration_sec stays the decodable 3.0 s.
        analysis = make_analysis(beats=(0.0, 4.5, 6.0))   # cut 2 snaps 5.0 → 4.5
        rng = SelectedClipRange(clip_index=1, start_sec=12.0, duration_sec=3.0,
                                automatic=True)
        plan = plan_mix(make_project(5.0, 3.0), [analysis], [rng])
        self.assertEqual(plan.cuts[0].media_duration_sec, 5.0)   # clip content
        self.assertEqual(plan.cuts[1].media_duration_sec, 3.0)   # fragment
        self.assertAlmostEqual(plan.cuts[1].duration_sec, 3.5)   # effective > media
        self.assertAlmostEqual(plan.cuts[1].start_sec, 4.5)

    def test_effective_durations_default_to_clip(self):
        project = make_project(5.0, 3.0)
        self.assertEqual(effective_durations(project), [5.0, 3.0])
        rng = SelectedClipRange(clip_index=1, start_sec=0.0, duration_sec=1.5,
                                automatic=True)
        self.assertEqual(effective_durations(project, [rng]), [5.0, 1.5])

    def test_deterministic(self):
        a = plan_mix(make_project(5.0, 3.0), [make_analysis()])
        b = plan_mix(make_project(5.0, 3.0), [make_analysis()])
        self.assertEqual(a, b)

    def test_snap_timeline_matches_director(self):
        # The shared helper must reproduce Director.plan exactly (Phase C).
        from videoomatic.models import BeatInfo
        from videoomatic.renderer import Director

        project = make_project(4.6, 3.0)
        beats = BeatInfo(bpm=120.0, beats_sec=(0.0, 0.5, 4.5, 5.0),
                         downbeats_sec=(0.0,))
        director = Director(project, YOUTUBE).plan(beats)
        planner = plan_mix(project, [make_analysis(beats=beats.beats_sec,
                                                          confidence=0.95)])
        self.assertEqual(
            [(c.start_sec, c.duration_sec, c.snapped) for c in director.cuts],
            [(c.start_sec, c.duration_sec, c.snapped) for c in planner.cuts],
        )


class TestPhaseEContractPersistence(unittest.TestCase):
    def test_audio_analysis_roundtrip(self):
        analysis = make_analysis()
        loaded = audio_analysis_from_dict(audio_analysis_to_dict(analysis))
        self.assertEqual(loaded, analysis)
        loaded.validate()

    def test_audio_analysis_silence_intervals_roundtrip(self):
        analysis = replace(make_analysis(),
                           audible_start_sec=0.0, audible_end_sec=8.0,
                           silence_intervals=((1.0, 1.5), (2.2, 2.4)))
        loaded = audio_analysis_from_dict(audio_analysis_to_dict(analysis))
        self.assertEqual(loaded.silence_intervals, ((1.0, 1.5), (2.2, 2.4)))
        self.assertEqual(loaded, analysis)
        loaded.validate()

    def test_audio_analysis_tolerant_load(self):
        # Missing optional fields fall back to defaults; required ones stay
        # (semantic validation happens at validate(), like the project fades).
        loaded = audio_analysis_from_dict(
            {"duration_sec": 5.0, "sample_rate": 22050})
        self.assertEqual(loaded.sample_rate, 22050)
        self.assertEqual(loaded.beats_sec, ())
        self.assertEqual(loaded.tempo_confidence, 0.0)
        self.assertIsNone(loaded.bpm)
        loaded.validate()

    def test_transition_plan_roundtrip(self):
        from videoomatic.models import TransitionPlan

        plan = TransitionPlan(outgoing_index=0, incoming_index=1,
                              outgoing_start_sec=4.75, incoming_start_sec=5.0,
                              duration_sec=0.5, confidence=0.8,
                              notes=("snapped to beat",))
        loaded = transition_plan_from_dict(transition_plan_to_dict(plan))
        self.assertEqual(loaded, plan)
        loaded.validate()

    def test_mix_plan_roundtrip(self):
        plan = plan_mix(make_project(5.0, 3.0), [make_analysis()])
        loaded = mix_plan_from_dict(mix_plan_to_dict(plan))
        self.assertEqual(loaded, plan)
        self.assertEqual(loaded.sync_source, "track-beats")
        self.assertEqual(len(loaded.cuts), 2)

    def test_mix_plan_roundtrip_keeps_director_clock_fields(self):
        from dataclasses import replace
        from videoomatic.persistence import mix_plan_from_dict, mix_plan_to_dict

        plan = replace(plan_mix(make_project(5.0, 3.0), [make_analysis()]),
                       fade_in_sec=0.2, fade_out_sec=0.3, fps=60)
        self.assertEqual(mix_plan_from_dict(mix_plan_to_dict(plan)), plan)


if __name__ == "__main__":
    unittest.main()


class TestTempoMatchPlan(unittest.TestCase):
    """ADR-0008/T024b: constant-tempo plan per transition, ratio policy."""

    def _beats(self, bpm, duration=8.0):
        return tuple(round(i * 60.0 / bpm, 4) for i in range(int(duration * bpm / 60)))

    def _analysis(self, bpm, confidence=0.95):
        return AudioAnalysis(duration_sec=8.0, sample_rate=22050, bpm=bpm,
                             tempo_confidence=confidence,
                             beats_sec=self._beats(bpm), backend="librosa",
                             backend_version="1.0.0")

    def test_ratio_124_to_128_never_reciprocal(self):
        from videoomatic.tempo import build_tempo_match, playback_rate

        self.assertAlmostEqual(playback_rate(128.0, 124.0), 128.0 / 124.0)
        self.assertGreater(playback_rate(128.0, 124.0), 1.0)   # speeds up
        source = self._analysis(124.0)
        target = self._analysis(128.0)
        plan = build_tempo_match(source, target, in_start=0.0,
                                 boundary_sec=5.0, td_sec=2.0)
        self.assertIsNone(plan.fallback_reason)
        self.assertAlmostEqual(plan.playback_rate, 128.0 / 124.0)
        self.assertEqual(plan.source_bpm, 124.0)
        self.assertEqual(plan.target_bpm, 128.0)
        self.assertTrue(all(abs(e) <= 10.0 for e in plan.phase_error_ms))
        self.assertEqual(plan.anchors[0].output_sample,
                         int(round(plan.anchors[0].output_sample)))

    def test_ratio_outside_policy_falls_back(self):
        from videoomatic.tempo import build_tempo_match

        source = self._analysis(100.0)      # 128/100 = 1.28 > 1.06
        target = self._analysis(128.0)
        plan = build_tempo_match(source, target, 0.0, 5.0, 2.0)
        self.assertIsNotNone(plan.fallback_reason)
        self.assertIn("6% policy", plan.fallback_reason)
        self.assertEqual(plan.playback_rate, 1.0)      # honest no-retime
        self.assertEqual(plan.anchors, ())

    def test_selected_media_offset_never_creates_negative_anchor(self):
        from videoomatic.tempo import build_tempo_match

        plan = build_tempo_match(
            self._analysis(124.0), self._analysis(128.0),
            in_start=1.0, boundary_sec=5.0, td_sec=2.0,
            source_duration_sec=3.0,
        )
        self.assertIsNone(plan.fallback_reason)
        self.assertGreaterEqual(plan.anchors[0].source_sample, 0)

    def test_low_confidence_falls_back(self):
        from videoomatic.tempo import build_tempo_match

        plan = build_tempo_match(self._analysis(124.0, confidence=0.2),
                                 self._analysis(128.0, confidence=0.95),
                                 0.0, 5.0, 2.0)
        self.assertIsNotNone(plan.fallback_reason)
        self.assertIn("confidence", plan.fallback_reason)

    def test_variable_tempo_falls_back(self):
        from videoomatic.tempo import build_tempo_match

        jittered = AudioAnalysis(
            duration_sec=8.0, sample_rate=22050, bpm=124.0,
            tempo_confidence=0.9,
            beats_sec=(0.0, 0.5, 1.05, 1.5, 2.05, 2.5, 3.05),   # irregular
            backend="librosa", backend_version="1.0.0")
        plan = build_tempo_match(jittered, self._analysis(128.0), 0.0, 5.0, 2.0)
        self.assertIsNotNone(plan.fallback_reason)
        self.assertIn("not constant", plan.fallback_reason)

    def test_plan_mix_embeds_tempo_plans(self):
        # outgoing (clip 0) owns the target tempo: incoming 124 → target 128.
        plan = plan_mix(make_project(5.0, 3.0),
                        [self._analysis(128.0), self._analysis(124.0)],
                        phase_lock_available=True)
        self.assertEqual(len(plan.transitions), 1)
        t = plan.transitions[0]
        self.assertIsNotNone(t.tempo_match)
        self.assertAlmostEqual(t.tempo_match.playback_rate, 128.0 / 124.0)
        self.assertEqual(t.tempo_match.source_bpm, 124.0)
        self.assertEqual(t.tempo_match.target_bpm, 128.0)

    def test_tempo_match_roundtrip(self):
        from videoomatic.persistence import (
            tempo_match_from_dict, tempo_match_to_dict,
        )

        plan = plan_mix(make_project(5.0, 3.0),
                        [self._analysis(128.0), self._analysis(124.0)],
                        phase_lock_available=True)
        tm = plan.transitions[0].tempo_match
        loaded = tempo_match_from_dict(tempo_match_to_dict(tm))
        self.assertEqual(loaded, tm)
        self.assertEqual(loaded.anchors[0].output_sample,
                         tm.anchors[0].output_sample)

    def test_three_tracks_keep_master_coordinates(self):
        plan = plan_mix(
            make_project(4.0, 4.0, 4.0),
            [self._analysis(128.0), self._analysis(124.0),
             self._analysis(126.0)],
            phase_lock_available=True,
        )
        self.assertEqual(len(plan.transitions), 2)
        self.assertTrue(all(
            transition.tempo_match.fallback_reason is None
            for transition in plan.transitions
        ))
        self.assertAlmostEqual(
            plan.transitions[1].tempo_match.playback_rate, 128.0 / 126.0)
        self.assertGreater(plan.transitions[1].tempo_match.anchors[0].output_sample,
                           4 * 48000)

    def test_missing_phase_lock_backend_is_honest_fallback(self):
        plan = plan_mix(
            make_project(5.0, 3.0),
            [self._analysis(128.0), self._analysis(124.0)],
            phase_lock_available=False,
        )
        tempo = plan.transitions[0].tempo_match
        self.assertIn("Rubber Band required", tempo.fallback_reason)
        self.assertEqual(tempo.playback_rate, 1.0)
        self.assertEqual(tempo.anchors, ())
