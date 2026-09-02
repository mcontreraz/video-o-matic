"""Phase J tests (T071, ADR-0009 §3, FR-E33/E34, SC-E31/E32).

Per-boundary transitions/solapamientos: the Timeline resolves one (kind,
overlap) per junction; the plan total discounts each real window exactly
once; the window is the single authoritative span shared by visual
composition and the audio crossfade; manual cues survive AutoMix
recalculation byte-for-byte; legacy projects (no timeline) keep the
historical sequential plan untouched.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

from videoomatic.audio import mix_master_audio
from videoomatic.formats import profile_by_name
from videoomatic.models import (
    ClipConfig,
    OverlayConfig,
    Project,
    TransitionConfig,
    ValidationError,
    VoiceOverConfig,
)
from videoomatic.mix_planner import plan_mix
from videoomatic.persistence import mix_plan_from_dict, mix_plan_to_dict
from videoomatic.renderer import Director, preview_audio_state
from videoomatic.timeline import (
    Timeline,
    TimelineSpan,
    TransitionCue,
    resolve_boundary_overlaps,
    transition_cue_for,
    upsert_transition_cue,
    validate_boundary_overlap,
)

SR = 48000


def _project(sources=3, duration=5.0, td=2.0, timeline=None):
    clips = tuple(ClipConfig(source_path=f"s{i}.mp4", duration_sec=duration)
                  for i in range(sources))
    return Project(
        name="phase-j", sources=clips,
        transition=TransitionConfig(kind="crossfade", duration_sec=td),
        overlays=OverlayConfig(), voice_over=VoiceOverConfig(),
        timeline=timeline)


def _tl(overlaps=(), kinds=()):
    cues = []
    for i, (kind, overlap) in enumerate(zip(kinds, overlaps)):
        cues.append(TransitionCue(id=f"transition-{i}", boundary_index=i,
                                  kind=kind, overlap_sec=overlap,
                                  source="manual"))
    return Timeline(transitions=tuple(cues))


class TestPhaseJPlan(unittest.TestCase):
    def test_overlap_starts_and_single_deduction(self):
        tl = _tl(overlaps=(1.0,), kinds=("crossfade",))
        plan = Director(_project(timeline=tl),
                        profile_by_name("youtube")).plan()
        # starts: [0, 5−1, 4+5−2]; total 15 − 3 = 12 (each window discounted
        # exactly once, FR-E34).
        self.assertEqual([c.start_sec for c in plan.cuts], [0.0, 4.0, 7.0])
        self.assertEqual(plan.total_duration_sec, 12.0)
        self.assertEqual(plan.overlaps, (1.0, 2.0))
        self.assertEqual(plan.transition_kinds, ("crossfade", "crossfade"))

    def test_two_boundaries_can_differ(self):  # SC-E31
        tl = _tl(overlaps=(0.5, 2.0), kinds=("crossfade", "crossfade"))
        plan = Director(_project(timeline=tl),
                        profile_by_name("youtube")).plan()
        self.assertEqual([c.start_sec for c in plan.cuts], [0.0, 4.5, 7.5])
        self.assertEqual(plan.overlaps, (0.5, 2.0))
        self.assertEqual(plan.total_duration_sec, 12.5)

    def test_cut_boundary_never_overlaps(self):
        tl = _tl(overlaps=(0.0,), kinds=("cut",))
        plan = Director(_project(timeline=tl),
                        profile_by_name("youtube")).plan()
        self.assertEqual([c.start_sec for c in plan.cuts], [0.0, 5.0, 8.0])
        self.assertEqual(plan.overlaps, (0.0, 2.0))

    def test_overlap_that_does_not_fit_is_rejected(self):
        with self.assertRaises(ValidationError):
            validate_boundary_overlap("crossfade", 5.0, 5.0, 5.0)
        tl = _tl(overlaps=(5.0,), kinds=("crossfade",))
        with self.assertRaises(ValidationError):
            Director(_project(timeline=tl), profile_by_name("youtube")).plan()

    def test_legacy_project_keeps_sequential_plan(self):
        plan = Director(_project(timeline=None),
                        profile_by_name("youtube")).plan()
        self.assertEqual(plan.overlaps, ())
        self.assertEqual([c.start_sec for c in plan.cuts], [0.0, 5.0, 10.0])
        self.assertEqual(plan.total_duration_sec, 15.0)

    def test_resolve_segment_windows_are_inside_content(self):
        tl = _tl(overlaps=(1.0, 2.0), kinds=("crossfade", "crossfade"))
        director = Director(_project(timeline=tl),
                            profile_by_name("youtube"))
        plan = director.plan()
        # before any window: pure outgoing
        state = director.resolve_segment(3.5, plan)
        self.assertIsNone(state.blend_kind)
        self.assertEqual(state.clip_index, 0)
        self.assertEqual(state.local_sec, 3.5)
        # inside boundary 0 ([4, 5]): both sides play REAL content
        state = director.resolve_segment(4.5, plan)
        self.assertEqual(state.blend_kind, "crossfade")
        self.assertAlmostEqual(state.blend_progress, 0.5)
        self.assertEqual(state.outgoing_index, 0)
        self.assertEqual(state.outgoing_local_sec, 4.5)
        self.assertEqual(state.clip_index, 1)
        self.assertEqual(state.local_sec, 0.5)
        # between the windows: pure incoming
        state = director.resolve_segment(6.0, plan)
        self.assertIsNone(state.blend_kind)
        self.assertEqual(state.clip_index, 1)
        self.assertEqual(state.local_sec, 2.0)
        # inside boundary 1 ([7, 9])
        state = director.resolve_segment(7.5, plan)
        self.assertEqual(state.blend_kind, "crossfade")
        self.assertAlmostEqual(state.blend_progress, 0.25)
        self.assertEqual(state.outgoing_index, 1)
        self.assertEqual(state.outgoing_local_sec, 3.5)
        self.assertEqual(state.clip_index, 2)
        self.assertEqual(state.local_sec, 0.5)
        # past the last window
        state = director.resolve_segment(11.0, plan)
        self.assertIsNone(state.blend_kind)
        self.assertEqual(state.clip_index, 2)
        self.assertEqual(state.local_sec, 4.0)


class TestManualCueSurvivesAutoMix(unittest.TestCase):
    def _project_media(self, dir_: Path, timeline=None, td=1.0):
        paths = []
        for i in range(3):
            path = dir_ / f"c{i}.wav"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                 "-i", f"sine=frequency={220 + 110 * i}:duration=4", str(path)],
                check=True)
            paths.append(path)
        clips = tuple(ClipConfig(source_path=str(p), duration_sec=4.0)
                      for p in paths)
        return Project(
            name="survive", sources=clips,
            transition=TransitionConfig(kind="crossfade", duration_sec=td),
            overlays=OverlayConfig(), voice_over=VoiceOverConfig(),
            timeline=timeline)

    def test_manual_cue_byte_equivalent_after_recalc(self):  # SC-E32
        with tempfile.TemporaryDirectory() as tmp:
            dir_ = Path(tmp)
            tl = _tl(overlaps=(2.5, 1.0), kinds=("crossfade", "crossfade"))
            project = self._project_media(dir_, timeline=tl)
            before = project.timeline.to_dict()
            plan = plan_mix(project)
            self.assertEqual(plan.overlaps, (2.5, 1.0))
            self.assertEqual(plan.transition_kinds,
                             ("crossfade", "crossfade"))
            self.assertEqual(plan.total_duration_sec, 12.0 - 3.5)
            # recalculation never mutates the persisted intent (byte-equal)
            self.assertEqual(project.timeline.to_dict(), before)

    def test_auto_cue_inherits_effective_default(self):
        tl = Timeline()   # no cues: inherit the global TransitionConfig
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project_media(Path(tmp), timeline=tl, td=1.0)
            plan = plan_mix(project)
            self.assertEqual(plan.overlaps, (1.0, 1.0))

    def test_plan_persistence_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project_media(
                Path(tmp), timeline=_tl(overlaps=(1.5, 0.5),
                                        kinds=("crossfade", "wipe")))
            plan = plan_mix(project)
            revived = mix_plan_from_dict(mix_plan_to_dict(plan))
            self.assertEqual(revived.overlaps, (1.5, 0.5))
            self.assertEqual(revived.transition_kinds,
                             ("crossfade", "wipe"))
            self.assertEqual(revived.total_duration_sec,
                             plan.total_duration_sec)

    def test_upsert_keeps_one_cue_per_boundary(self):
        tl = _tl(overlaps=(1.0,), kinds=("crossfade",))
        tl = upsert_transition_cue(tl, TransitionCue(
            id="transition-0", boundary_index=0, kind="crossfade",
            overlap_sec=2.0, source="manual"))
        self.assertEqual(len(tl.transitions), 1)
        self.assertEqual(transition_cue_for(tl, 0).overlap_sec, 2.0)


class TestPhaseJAudioWindows(unittest.TestCase):
    """The audio crossfade uses the SAME window as the visual composition.

    Two tones (440 Hz outgoing, 880 Hz incoming), 4 s each, overlap 1 s:
    the window [3, 4] carries both with equal power; outside it each clip
    plays alone; the master lasts 4 + 4 − 1 = 7 s.
    """

    @classmethod
    def setUpClass(cls):
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            raise unittest.SkipTest("ffmpeg/ffprobe required")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        for freq, name in ((440.0, "a.wav"), (880.0, "b.wav")):
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                 "-i", f"sine=frequency={freq}:duration=4",
                 str(cls.dir / name)], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _mix(self, out: Path, timeline=None, td=1.0, total=7.0):
        clips = tuple(ClipConfig(source_path=str(self.dir / n),
                                 duration_sec=4.0)
                      for n in ("a.wav", "b.wav"))
        project = Project(
            name="audio-phase-j", sources=clips,
            transition=TransitionConfig(kind="crossfade", duration_sec=td),
            overlays=OverlayConfig(), voice_over=VoiceOverConfig(),
            timeline=timeline)
        mix_master_audio(project, str(out), total_sec=total)
        return out

    @staticmethod
    def _band(y: np.ndarray, freq: float, sr: int = SR) -> float:
        win = np.hanning(len(y))
        spec = np.abs(np.fft.rfft(y * win))
        freqs = np.fft.rfftfreq(len(y), 1.0 / sr)
        lo, hi = freq - 8, freq + 8
        return float(np.sum(spec[(freqs >= lo) & (freqs <= hi)] ** 2))

    def _segment(self, path: Path, start: float, dur: float) -> np.ndarray:
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path), "-ss", str(start),
             "-t", str(dur), "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
            capture_output=True)
        return np.frombuffer(proc.stdout, dtype=np.float32)

    def test_equal_power_in_shared_window(self):
        out = self.dir / "master.wav"
        tl = Timeline(transitions=(
            TransitionCue(id="transition-0", boundary_index=0,
                          kind="crossfade", overlap_sec=1.0,
                          source="manual"),))
        self._mix(out, timeline=tl)
        # duration: 4 + 4 − 1 = 7 (single deduction)
        duration = float(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(out)], capture_output=True,
            text=True).stdout.strip())
        self.assertAlmostEqual(duration, 7.0, delta=0.1)

        a440_full = self._band(self._segment(out, 2.0, 0.4), 440.0)
        b880_full = self._band(self._segment(out, 5.5, 0.4), 880.0)
        a440_mid = self._band(self._segment(out, 3.4, 0.4), 440.0)
        b880_mid = self._band(self._segment(out, 3.4, 0.4), 880.0)
        a440_after = self._band(self._segment(out, 5.5, 0.4), 440.0)
        b880_before = self._band(self._segment(out, 2.0, 0.4), 880.0)

        # outside the window each tone plays alone
        self.assertGreater(a440_full, 100 * b880_before)
        self.assertGreater(b880_full, 100 * a440_after)
        # mid-window (p≈0.5): both audible at ~half power (equal power)
        self.assertGreater(a440_mid, 0.2 * a440_full)
        self.assertGreater(b880_mid, 0.2 * b880_full)
        self.assertLess(a440_mid, a440_full)
        self.assertLess(b880_mid, b880_full)

    def test_cut_boundary_has_no_shared_audio_window(self):
        out = self.dir / "master-cut.wav"
        tl = Timeline(transitions=(
            TransitionCue(id="transition-0", boundary_index=0,
                          kind="cut", overlap_sec=0.0, source="manual"),))
        self._mix(out, timeline=tl, total=8.0)
        # with a cut there is no deduction: total stays 8 s
        duration = float(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(out)], capture_output=True,
            text=True).stdout.strip())
        self.assertAlmostEqual(duration, 8.0, delta=0.1)


class TestResolveBoundaryOverlaps(unittest.TestCase):
    def test_default_and_manual_mix(self):
        tl = Timeline(transitions=(
            TransitionCue(id="c1", boundary_index=1, kind="crossfade",
                          overlap_sec=3.0, source="manual"),))
        resolved = resolve_boundary_overlaps(
            tl, 3, TransitionConfig(kind="crossfade", duration_sec=1.0))
        self.assertEqual(resolved,
                         (("crossfade", 1.0), ("crossfade", 3.0)))


if __name__ == "__main__":
    unittest.main()


class TestPreviewAudioState(unittest.TestCase):
    """T072 (E12.6/SC-E34): the transport auditions the overlap with two
    sources at equal-power gains coherent with the cue."""

    def _director(self):
        tl = _tl(overlaps=(1.0,), kinds=("crossfade",))
        return Director(_project(timeline=tl), profile_by_name("youtube"))

    def test_single_source_outside_window(self):
        plan = self._director().plan()
        states, approx = preview_audio_state(plan, 2.0)
        self.assertFalse(approx)
        self.assertEqual(states, ((0, 2.0, 1.0),))

    def test_two_sources_inside_window_equal_power(self):
        plan = self._director().plan()
        states, _ = preview_audio_state(plan, 4.0)   # window start
        self.assertEqual(len(states), 2)
        self.assertEqual(states[0][0], 0)            # outgoing
        self.assertAlmostEqual(states[0][2], 1.0)    # cos(0)
        self.assertEqual(states[1][0], 1)            # incoming
        self.assertAlmostEqual(states[1][2], 0.0)    # sin(0)
        states, _ = preview_audio_state(plan, 4.5)   # window center
        self.assertAlmostEqual(states[0][2], 2 ** -0.5)
        self.assertAlmostEqual(states[1][2], 2 ** -0.5)
        states, _ = preview_audio_state(plan, 5.0)   # window end
        self.assertAlmostEqual(states[0][2], 0.0, places=6)
        self.assertAlmostEqual(states[1][2], 1.0, places=6)

    def test_media_offset_included(self):
        # a clip selected from t=2 inside the source auditions that moment
        project = _project(timeline=_tl(overlaps=(1.0,),
                                        kinds=("crossfade",)))
        from dataclasses import replace
        project = replace(project, sources=tuple(
            replace(c, start_offset_sec=2.0) for c in project.sources))
        plan = Director(project, profile_by_name("youtube")).plan()
        states, _ = preview_audio_state(plan, 0.5)
        self.assertEqual(states[0][1], 2.5)   # offset + local

    def test_qualified_tempo_marks_approximate(self):
        # a plan with a qualified TempoMatchPlan on the active boundary is
        # labeled approximate — never claimed as exact parity (T072).
        from types import SimpleNamespace

        plan = self._director().plan()
        tempo = SimpleNamespace(fallback_reason=None, anchors=(1,))
        transition = SimpleNamespace(outgoing_index=0, tempo_match=tempo)
        plan = SimpleNamespace(**{**plan.__dict__,
                                  "transitions": (transition,)})
        states, approx = preview_audio_state(plan, 4.5)
        self.assertTrue(approx)
        self.assertEqual(len(states), 2)

    def test_legacy_centered_window_still_auditions(self):
        plan = Director(_project(timeline=None),
                        profile_by_name("youtube")).plan()
        states, _ = preview_audio_state(plan, 5.0)   # cut at 5, td=2
        self.assertEqual(len(states), 2)
        self.assertAlmostEqual(states[0][2], 2 ** -0.5)
        self.assertAlmostEqual(states[1][2], 2 ** -0.5)
        states, _ = preview_audio_state(plan, 3.0)
        self.assertEqual(states, ((0, 3.0, 1.0),))
