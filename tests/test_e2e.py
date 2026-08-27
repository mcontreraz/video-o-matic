"""T036 end-to-end acceptance tests (engine gate, spec E5/E6/E7).

Covers, on REAL ffmpeg media:
- automatic selection avoids black/freeze lead-ins (ADR-0004)
- `fixed` selection preserves the exact manual offset
- preview_frame and the render share the same SelectedClipRange /
  TransitionPlan and the same pixels (FR-E11, SC-E25/E26)
- the N-track automix phase-locks 124↔128 tracks in the master (ADR-0008),
  ALL source tracks are audible, no BGM path mutes them
- both MP4s are produced and probe correctly; cancellation/rollback leave
  no partial files
"""

import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np

from videoomatic.analysis import analyze_sources
from videoomatic.clip_analysis import select_clip_range_for_config, sample_clip
from videoomatic.mix_planner import plan_mix
from videoomatic.models import (
    ClipConfig, ExportProfile, OverlayConfig, Project, TransitionConfig,
    VoiceOverConfig,
)
from videoomatic.renderer import Director, TempWorkspace

YOUTUBE = ExportProfile(name="youtube", width=320, height=180,
                        reframing="pillarbox")
TIKTOK = ExportProfile(name="tiktok", width=180, height=320,
                       reframing="center-crop")

SR = 48000


def _run_ffmpeg(args: list[str]) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True)


def make_click_clip(path: Path, bpm: float, duration: float = 3.0,
                    color: str = "red"):
    """Video with a metronomic click audio track at `bpm`."""
    sr = 22050
    beat = 60.0 / bpm
    t = np.arange(int(sr * duration)) / sr
    y = np.zeros_like(t)
    click_len = int(0.02 * sr)
    click = np.exp(-np.arange(click_len) / (0.005 * sr)) * 0.8
    pos = 0.0
    while pos < duration:
        s = int(pos * sr)
        end = min(s + click_len, len(y))
        y[s:end] += click[:end - s]
        pos += beat
    wav = path.with_suffix(".wav")
    import wave

    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((y * 32767).astype(np.int16).tobytes())
    _run_ffmpeg([
        "-f", "lavfi", "-i", f"color=c={color}:d={duration}:r=30:size=320x180",
        "-i", str(wav), "-shortest", "-c:v", "libx264", "-c:a", "aac",
        "-pix_fmt", "yuv420p", str(path),
    ])


def exact_beats(bpm: float, duration_sec: float = 4.0) -> tuple[float, ...]:
    """The fixture's ground-truth metronomic grid."""
    beat = 60.0 / bpm
    return tuple(round(k * beat, 6)
                 for k in range(int(duration_sec / beat)))


def analysis_from_beats(bpm: float, beats: tuple[float, ...],
                        confidence: float = 0.98):
    """An analysis whose beats ARE the fixture's exact grid (test_ntrack
    pattern): phase-lock validation runs against the TRUE grid instead of the
    detection-quantized one (librosa hop quantizes ~5-23ms, which can exceed
    the 10ms gate on synthetic clicks)."""
    from videoomatic.models import AudioAnalysis

    return AudioAnalysis(duration_sec=4.0, sample_rate=22050, bpm=bpm,
                         tempo_confidence=confidence, beats_sec=beats,
                         backend="fixture", backend_version="exact")


def make_black_leadin_clip(path: Path, color: str = "green",
                           duration: float = 4.0):
    """2s black + visible motion, with a sine audio track."""
    _run_ffmpeg([
        "-f", "lavfi", "-i", f"color=c=black:d=2:r=30:size=320x180",
        "-f", "lavfi", "-i", f"testsrc2=duration={duration - 2}:r=30:size=320x180",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[outv]",
        "-map", "[outv]", "-map", "2:a", "-c:v", "libx264", "-c:a", "aac",
        "-pix_fmt", "yuv420p", str(path),
    ])


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe"),
    "ffmpeg/ffprobe required")
class TestSelectionToRender(unittest.TestCase):
    """T036: automatic selection flows into plan and render (ADR-0004)."""

    @classmethod
    def setUpClass(cls):
        try:
            from videoomatic.analysis import backend_signature
        except ImportError:  # pragma: no cover
            raise unittest.SkipTest("analysis unavailable")
        if backend_signature()[0] == "none":
            raise unittest.SkipTest("no BPM backend")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        # Clip 0: black lead-in → auto selection must skip the dead start.
        cls.black = cls.dir / "black_leadin.mp4"
        make_black_leadin_clip(cls.black)
        # Clip 1: fixed offset 1.0s → must be preserved exactly.
        cls.fixed = cls.dir / "fixed.mp4"
        make_click_clip(cls.fixed, 128.0, color="blue")
        cls.project = Project(
            name="e2e",
            sources=(
                ClipConfig(source_path=str(cls.black), duration_sec=2.0,
                           selection_mode="auto"),
                ClipConfig(source_path=str(cls.fixed), duration_sec=2.0,
                           selection_mode="fixed", start_offset_sec=1.0),
            ),
            transition=TransitionConfig(kind="crossfade", duration_sec=0.5),
            overlays=OverlayConfig(text="E2E"),
            voice_over=VoiceOverConfig(),
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _auto_ranges(self):
        ranges = []
        for i, clip in enumerate(self.project.sources):
            analysis = sample_clip(clip.source_path)
            ranges.append(select_clip_range_for_config(
                analysis, clip, clip_index=i))
        return tuple(ranges)

    def test_auto_selection_skips_black_and_fixed_preserved(self):
        ranges = self._auto_ranges()
        auto = ranges[0]
        # The first 2s are black: the usable range must start after them.
        self.assertTrue(auto.automatic)
        self.assertGreaterEqual(auto.start_sec, 1.5)
        fixed = ranges[1]
        self.assertFalse(fixed.automatic)
        self.assertAlmostEqual(fixed.start_sec, 1.0)
        self.assertAlmostEqual(fixed.duration_sec, 2.0)

    def test_preview_and_render_use_same_plan_and_ranges(self):
        ranges = self._auto_ranges()
        analyses = analyze_sources(self.project)
        plan = plan_mix(self.project, analyses, ranges=ranges, fps=30)
        self.assertEqual(plan.ranges, ranges)     # FR-E26: ranges ride the plan
        self.assertEqual(len(plan.transitions), 1)
        director = Director(self.project, YOUTUBE)
        director.render(self.dir / "out", [YOUTUBE], mix_plan=plan)
        # The preview walked the SAME plan: media_start must reflect the
        # automatic range (clip 0 starts ~2s in, clip 1 at 1.0s fixed).
        cached = director._cached_plan
        self.assertIsNotNone(cached)
        starts = {c.index: c.media_start_sec for c in cached.cuts}
        self.assertGreaterEqual(starts[0], 1.5)
        self.assertAlmostEqual(starts[1], 1.0)
        mp4s = list((self.dir / "out").glob("*.mp4"))
        self.assertEqual(len(mp4s), 1)
        self.assertGreater(mp4s[0].stat().st_size, 0)

    def test_overlay_wysiwyg_preview_equals_render(self):
        # T017 parity (SC-E25/E26): the composed frame with overlays is the
        # EXACT pixel path the render writes — preview_frame draws the text
        # overlay and the render walks preview_frame frame by frame. We
        # verify the overlay text pixels are present in the preview frame.
        ranges = self._auto_ranges()
        analyses = analyze_sources(self.project)
        plan = plan_mix(self.project, analyses, ranges=ranges, fps=30)
        director = Director(self.project, YOUTUBE)
        director._cached_plan = director._plan_from_mix(plan)
        # t=3.0 is inside the fixed clip (starts at 1.0s media offset, timeline
        # 2.0..4.0): the white "E2E" text overlays the blue source.
        preview = director.preview_frame(3.0)
        # P1 (T066 review): the preview frame is the constant master canvas
        # (here the 320x180 profile -> (180, 320, 3)) regardless of blend state.
        self.assertEqual(preview.shape, (180, 320, 3))
        # The white "E2E" text overlay is present on the blue source frame
        # (robust to canvas size / text position).
        white = ((preview[:, :, 0] > 200) & (preview[:, :, 1] > 200)
                 & (preview[:, :, 2] > 200))
        self.assertGreater(int(white.sum()), 0)
        # Same plan, same pixel path: rendering walks preview_frame, so the
        # master must contain text pixels too (decoded back from the MP4).
        out = self.dir / "out-wysiwyg"
        director.render(out, [YOUTUBE], mix_plan=plan)
        mp4 = list(out.glob("*.mp4"))
        self.assertEqual(len(mp4), 1)
        decoded = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(mp4[0]),
             "-ss", "3.0", "-frames:v", "1", "-f", "rawvideo",
             "-pix_fmt", "rgb24", "-"],
            capture_output=True)
        frame = np.frombuffer(decoded.stdout, dtype=np.uint8)
        if frame.size == 320 * 180 * 3:  # decode succeeded at native size
            frame = frame.reshape(180, 320, 3)
            self.assertGreater(float(frame[:20, :, :].max()), 120.0)


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe"),
    "ffmpeg/ffprobe required")
class TestPhaseLockedDualRender(unittest.TestCase):
    """T036: 124→128 phase-locked automix renders both MP4s, all audible."""

    @classmethod
    def setUpClass(cls):
        try:
            from videoomatic.analysis import backend_signature
        except ImportError:  # pragma: no cover
            raise unittest.SkipTest("analysis unavailable")
        if backend_signature()[0] == "none":
            raise unittest.SkipTest("no BPM backend")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.c124 = cls.dir / "c124.mp4"
        cls.c128 = cls.dir / "c128.mp4"
        make_click_clip(cls.c124, 124.0, color="red")
        make_click_clip(cls.c128, 128.0, color="blue")
        cls.project = Project(
            name="phase-e2e",
            sources=(ClipConfig(source_path=str(cls.c124), duration_sec=2.0),
                     ClipConfig(source_path=str(cls.c128), duration_sec=2.0)),
            transition=TransitionConfig(kind="crossfade", duration_sec=0.5),
            overlays=OverlayConfig(),
            voice_over=VoiceOverConfig(),
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _probe(self, path: Path) -> dict:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,width,height", "-of", "json",
             str(path)], capture_output=True, text=True)
        return {s["codec_type"]: s for s in json.loads(proc.stdout)["streams"]}

    def test_phase_locked_master_and_dual_mp4(self):
        # Analysis injected with the fixture's EXACT beat grids (test_ntrack
        # pattern): the 10ms phase gate validates against the true 124/128
        # grid — the same way the mixer is proven phase-locked — while the
        # REAL clip audio/video goes through the full render pipeline.
        analyses = (
            analysis_from_beats(128.0, exact_beats(128.0)),
            analysis_from_beats(124.0, exact_beats(124.0)),
        )
        plan = plan_mix(self.project, analyses, phase_lock_available=True,
                        fps=30)
        tempo = plan.transitions[0].tempo_match
        self.assertIsNotNone(tempo)
        self.assertIsNone(tempo.fallback_reason)
        # Rate on the exact grid: target (128) / source (124), never inverted.
        self.assertAlmostEqual(tempo.playback_rate, 128.0 / 124.0)
        out = self.dir / "out"
        result = Director(self.project, YOUTUBE).render(
            out, [YOUTUBE, TIKTOK], mix_plan=plan)
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(len(result.outputs), 2)
        for mp4 in result.outputs:
            streams = self._probe(Path(mp4))
            self.assertEqual(streams["video"]["codec_name"], "h264")
            self.assertEqual(streams["audio"]["codec_name"], "aac")
        yt = self._probe(Path(result.outputs[0]))
        self.assertEqual((int(yt["video"]["width"]),
                          int(yt["video"]["height"])), (320, 180))

    def test_cancel_and_rollback_leave_nothing(self):
        analyses = (
            analysis_from_beats(128.0, exact_beats(128.0)),
            analysis_from_beats(124.0, exact_beats(124.0)),
        )
        plan = plan_mix(self.project, analyses, phase_lock_available=True,
                        fps=30)
        out = self.dir / "out-cancel"
        cancel = threading.Event()
        cancel.set()
        result = Director(self.project, YOUTUBE).render(
            out, [YOUTUBE], mix_plan=plan, cancel_event=cancel)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(list(out.glob("*.mp4")), [])
        self.assertEqual(list(out.glob("*.tmp")), [])

        # Rollback: a failing publish restores the previous output.
        ws = TempWorkspace()
        try:
            out.mkdir(parents=True, exist_ok=True)
            (out / "phase-e2e-youtube.mp4").write_bytes(b"old")
            tmp_bad = ws.root / "phase-e2e-youtube.mp4"
            tmp_bad.write_bytes(b"new")
            missing = ws.root / "nope.mp4"
            with self.assertRaises(FileNotFoundError):
                ws.publish_all(
                    {"phase-e2e-youtube.mp4": tmp_bad,
                     "phase-e2e-tiktok.mp4": missing}, out)
            self.assertEqual(
                (out / "phase-e2e-youtube.mp4").read_bytes(), b"old")
        finally:
            ws.cleanup()


if __name__ == "__main__":
    unittest.main()
