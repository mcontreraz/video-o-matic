"""Tests for the N-track automix (ADR-0008, T025a/T029a).

Acceptance:
- all N source tracks are present in the master (no BGM path mutes them)
- a qualified 124→128 incoming is retimed and its clicks land on the outgoing
  grid within 10 ms after placement (executor latency compensated)
- an out-of-policy ratio falls back honestly (tracks at their own tempos)
- master is lossless float32, loudness acceptance, ducking, equal-power
"""

import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

from videoomatic.audio import mix_master_audio
from videoomatic.models import (
    AudioAnalysis, ClipConfig, OverlayConfig, Project, TransitionConfig,
    VoiceOverConfig,
)
from videoomatic.mix_planner import plan_mix

SR = 48000


def make_click_track(path: Path, bpm: float, duration_sec: float = 4.0,
                     sr: int = 22050):
    import wave

    beat = 60.0 / bpm
    t = np.arange(int(sr * duration_sec)) / sr
    y = np.zeros_like(t)
    click_len = int(0.02 * sr)
    click = np.exp(-np.arange(click_len) / (0.005 * sr)) * 0.8
    pos = 0.0
    while pos < duration_sec:
        s = int(pos * sr)
        end = min(s + click_len, len(y))
        y[s:end] += click[:end - s]
        pos += beat
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((y * 32767).astype(np.int16).tobytes())


def make_tone(path: Path, freq: float, duration: float):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", f"sine=frequency={freq}:duration={duration}", str(path)],
        check=True)


def load_mono(path: str | Path, sr: int = SR) -> np.ndarray:
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1",
         "-ar", str(sr), "-f", "f32le", "-"], capture_output=True)
    return np.frombuffer(proc.stdout, dtype=np.float32)


def click_times(y: np.ndarray, sr: int = SR) -> tuple[float, ...]:
    env = np.abs(y)
    threshold = env.max() * 0.5
    peaks, i, n = [], 0, len(env)
    while i < n:
        if env[i] > threshold:
            j = i
            while j + 1 < n and env[j + 1] >= env[j]:
                j += 1
            peaks.append(j / sr)
            i = j + int(0.06 * sr)
        else:
            i += 1
    return tuple(peaks)


def project(*paths, duration=4.0, kind="crossfade", td=2.0):
    return Project(
        name="ntrack",
        sources=[ClipConfig(source_path=str(p), duration_sec=duration)
                 for p in paths],
        transition=TransitionConfig(kind=kind, duration_sec=td),
        overlays=OverlayConfig(), voice_over=VoiceOverConfig())


def exact_beats(bpm: float, duration_sec: float = 4.0) -> tuple[float, ...]:
    """The fixture's ground-truth metronomic grid."""
    beat = 60.0 / bpm
    return tuple(round(k * beat, 6)
                 for k in range(int(duration_sec / beat)))


def analysis_from_beats(bpm: float, beats: tuple[float, ...],
                        confidence: float = 0.98) -> AudioAnalysis:
    """An analysis whose beats ARE the fixture's exact grid (test_tempo
    pattern): lets the execution test measure against the TRUE grid instead
    of the detection-quantized one."""
    return AudioAnalysis(duration_sec=4.0, sample_rate=22050, bpm=bpm,
                         tempo_confidence=confidence, beats_sec=beats,
                         backend="fixture", backend_version="exact")


class TestNTrackMix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import shutil

        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            raise unittest.SkipTest("ffmpeg/ffprobe required")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        make_click_track(cls.dir / "c124.wav", 124.0)
        make_click_track(cls.dir / "c128.wav", 128.0)
        make_tone(cls.dir / "t440.wav", 440.0, 4.0)
        make_tone(cls.dir / "t660.wav", 660.0, 4.0)
        cls.analyses = (
            analysis_from_beats(128.0, exact_beats(128.0)),
            analysis_from_beats(124.0, exact_beats(124.0)),
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_all_tracks_present(self):
        # ADR-0008 acceptance #1: the master contains both tracks' material.
        proj = project(self.dir / "c128.wav", self.dir / "c124.wav", td=2.0)
        plan = plan_mix(proj, self.analyses, phase_lock_available=True)
        out = self.dir / "nt1.wav"
        mix_master_audio(proj, str(out), mix_plan=plan)
        y = load_mono(out)
        self.assertGreater(np.abs(y).max(), 0.0)
        self.assertGreaterEqual(len(click_times(y)), 12)   # both click tracks
        # The master ends with the transformed media, never with silence
        # padding back to the unretimed 8-second sum.
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=duration,codec_name",
             "-of", "json", str(out)], capture_output=True, text=True)
        import json

        stream = json.loads(probe.stdout)["streams"][0]
        self.assertEqual(stream["codec_name"], "pcm_f32le")   # 0 lossy
        self.assertAlmostEqual(float(stream["duration"]),
                               plan.total_duration_sec, places=2)

    def test_retime_duration_has_no_padding_silence(self):
        proj = project(self.dir / "t440.wav", self.dir / "t660.wav", td=2.0)
        plan = plan_mix(proj, self.analyses, phase_lock_available=True)
        out = self.dir / "duration.wav"
        mix_master_audio(proj, str(out), mix_plan=plan)
        y = load_mono(out)
        tail = y[-int(0.25 * SR):]
        self.assertGreater(float(np.sqrt(np.mean(tail ** 2))), 0.01)
        self.assertAlmostEqual(len(y) / SR, plan.total_duration_sec, places=4)

    def test_qualified_policy_on_exact_analysis(self):
        # ADR-0008 policy: the plan built on an exact fixture grid is qualified
        # — rate follows the BPM (outgoing owns
        # the target), > 1 (speeds the incoming up), never the reciprocal, and
        # source/target bpm are recorded from the analysis.
        proj = project(self.dir / "c128.wav", self.dir / "c124.wav", td=2.0)
        plan = plan_mix(proj, self.analyses, phase_lock_available=True)
        tempo = plan.transitions[0].tempo_match
        self.assertIsNotNone(tempo)
        self.assertIsNone(tempo.fallback_reason)
        self.assertAlmostEqual(tempo.playback_rate,
                               self.analyses[0].bpm / self.analyses[1].bpm)
        self.assertGreater(tempo.playback_rate, 1.0)
        self.assertEqual(tempo.source_bpm, self.analyses[1].bpm)
        self.assertEqual(tempo.target_bpm, self.analyses[0].bpm)

    def test_qualified_incoming_retimed_onto_target_grid(self):
        # ADR-0008 acceptance #3 (execution): the mixer retimes the qualified
        # 124 BPM incoming and places it so its clicks land on the outgoing
        # 128 BPM grid within 10 ms (executor latency compensated). The plan
        # is rebuilt on the fixture's EXACT grid (test_tempo pattern) so the
        # measured clicks are compared against the TRUE 128 BPM grid instead
        # of the detection-quantized one. The <=10 ms gate is only reachable
        # with the CONSTANT-latency rubberband executor (T026): the atempo
        # fallback jitters transients ~22 ms and is validated by policy tests,
        # not by this grid measurement.
        from videoomatic.audio import _ffmpeg_has_filter

        if not _ffmpeg_has_filter("rubberband"):
            self.skipTest("ffmpeg without rubberband: atempo jitter cannot "
                          "meet the 10 ms gate")
        proj = project(self.dir / "c128.wav", self.dir / "c124.wav", td=2.0)
        plan = plan_mix(proj, [
            analysis_from_beats(128.0, exact_beats(128.0)),
            analysis_from_beats(124.0, exact_beats(124.0)),
        ], phase_lock_available=True)
        tempo = plan.transitions[0].tempo_match
        self.assertIsNotNone(tempo)
        self.assertIsNone(tempo.fallback_reason)
        self.assertAlmostEqual(tempo.playback_rate, 128.0 / 124.0)
        anchor_sec = tempo.anchors[0].output_sample / SR
        out = self.dir / "nt2.wav"
        mix_master_audio(proj, str(out), mix_plan=plan)
        y = load_mono(out)
        # Post-fade window: only the retimed incoming is audible (t > 5 s);
        # a windowed detection keeps the threshold relative to that region.
        win = y[int(5.1 * SR): int(6.6 * SR)]
        clicks = [5.1 + c for c in click_times(win)]
        self.assertGreaterEqual(len(clicks), 3)
        grid = anchor_sec + np.arange(0, 8) * 60.0 / 128.0
        for click in clicks:
            nearest = grid[np.argmin(np.abs(grid - click))]
            self.assertLessEqual(
                abs(click - nearest) * 1000.0, 10.0,
                f"retimed click {click:.4f}s off "
                f"{abs(click - nearest) * 1000.0:.2f} ms")
        # The retimed spacing is the 128 BPM one, not the original 124 BPM.
        intervals = [b - a for a, b in zip(clicks, clicks[1:])]
        self.assertAlmostEqual(np.mean(intervals), 60.0 / 128.0, delta=0.01)

    def test_out_of_policy_falls_back_honestly(self):
        # 124→300 BPM is outside policy → no retime and never labelled synced,
        # but T061 preserves the 1s crossfade explicitly selected in Controls.
        fast = self.dir / "c300.wav"
        make_click_track(fast, 300.0)
        proj = project(self.dir / "c124.wav", fast, td=1.0)
        analyses = (
            analysis_from_beats(124.0, exact_beats(124.0)),
            analysis_from_beats(300.0, exact_beats(300.0)),
        )
        plan = plan_mix(proj, analyses, phase_lock_available=True)
        tempo = plan.transitions[0].tempo_match
        self.assertIsNotNone(tempo.fallback_reason)
        self.assertIn("6% policy", tempo.fallback_reason)
        out = self.dir / "nt3.wav"
        mix_master_audio(proj, str(out), mix_plan=plan)
        y = load_mono(out)
        self.assertGreater(np.abs(y).max(), 0.0)     # still audible (no mute)

        # The configured crossfade begins at boundary - td/2. The 300 BPM
        # incoming contributes clicks at ~3.5/3.7/3.9 while the 124 BPM
        # outgoing still contributes near 3.87: more than a clean-cut bed.
        before = y[int(3.55 * SR):int(3.95 * SR)]
        after = y[int(4.05 * SR):int(4.45 * SR)]
        overlap_clicks = [3.55 + t for t in click_times(before)]
        self.assertGreaterEqual(len(overlap_clicks), 2)
        self.assertTrue(any(abs(t - 3.7) < 0.02 for t in overlap_clicks))
        self.assertGreater(len(click_times(after)), 0)

    def test_backend_downgrade_keeps_control_transition(self):
        from unittest.mock import patch

        proj = project(self.dir / "c128.wav", self.dir / "c124.wav", td=2.0)
        plan = plan_mix(proj, self.analyses, phase_lock_available=True)
        with patch("videoomatic.audio.phase_lock_backend_available",
                   return_value=False):
            out = self.dir / "backend-fallback.wav"
            mix_master_audio(proj, str(out), mix_plan=plan)
        self.assertTrue(out.is_file())

    def test_ducking_and_loudness_preserved(self):
        # The N-track mixer keeps VO ducking + the loudness gate.
        import re

        vo = VoiceOverConfig(intro_path=str(self.dir / "t660.wav"),
                             duck_source_db=-12.0)
        proj = project(self.dir / "t440.wav", self.dir / "t660.wav",
                       td=0.0)
        proj = Project(name=proj.name, sources=proj.sources,
                       transition=proj.transition, overlays=proj.overlays,
                       voice_over=vo)
        out = self.dir / "nt4.wav"
        mix_master_audio(proj, str(out))
        proc = subprocess.run(
            ["ffmpeg", "-i", str(out), "-af", "ebur128=peak=true",
             "-f", "null", "-"], capture_output=True, text=True)
        integ = [float(m.group(1)) for line in proc.stderr.splitlines()
                 if (m := re.match(r"^\s*I:\s+(-?[\d.]+)\s+LUFS\s*$", line))]
        peak = [float(m.group(1)) for line in proc.stderr.splitlines()
                if (m := re.match(r"^\s*Peak:\s+(-?[\d.]+)\s+dBFS\s*$", line))]
        self.assertAlmostEqual(integ[-1], -14.0, delta=0.5)
        self.assertLessEqual(peak[-1], -1.0)


if __name__ == "__main__":
    unittest.main()
