"""Tests for Phase H (T033/T034/T035) — Director.preview_frame / render.

- preview_frame: the EXACT composition path (resolve → decode → compose →
  overlays) that render walks frame by frame (FR-E11)
- render: one MP4 per format (FR-E09), 9:16 = center-crop of the 16:9 master
  (FR-E10), streaming + progress + cancellation (FR-E12)
- TempWorkspace.publish_all: transactional commit with backup/rollback
- CLI wiring: `render` command replaces the pending exit code
"""

import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np

from videoomatic.models import (
    AudioAnalysis, ClipConfig, ExportProfile, OverlayConfig, Project, TransitionConfig,
    VoiceOverConfig,
)
from videoomatic.renderer import Director, RenderResult, TempWorkspace

YOUTUBE = ExportProfile(name="youtube", width=1920, height=1080,
                        reframing="pillarbox")
TIKTOK = ExportProfile(name="tiktok", width=1080, height=1920,
                       reframing="center-crop")
# Small profiles keep the E2E render tests fast in CI: each frame decodes
# with its own ffmpeg, so a full 1080p pass is ~seconds/frame.
YOUTUBE_SMALL = ExportProfile(name="youtube", width=320, height=180,
                              reframing="pillarbox")
TIKTOK_SMALL = ExportProfile(name="tiktok", width=180, height=320,
                             reframing="center-crop")


def make_source(path: Path, seconds: float = 4.0, color: str = "red"):
    """A tiny decodable lavfi source (color, 30fps, yuv420p)."""
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", f"color=c={color}:s=640x360:r=30:d={seconds}",
         "-pix_fmt", "yuv420p", str(path)], check=True)


def make_project(*sources, td=0.5, duration=4.0):
    return Project(
        name="render-test",
        sources=[ClipConfig(source_path=str(p), duration_sec=duration)
                 for p in sources],
        transition=TransitionConfig(kind="crossfade", duration_sec=td),
        overlays=OverlayConfig(),
        voice_over=VoiceOverConfig())


class TestPreviewFrame(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("ffmpeg"):
            raise unittest.SkipTest("ffmpeg required")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        make_source(cls.dir / "a.mp4", color="red")
        make_source(cls.dir / "b.mp4", color="blue")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_preview_frame_returns_source_frame(self):
        director = Director(make_project(self.dir / "a.mp4"), YOUTUBE)
        frame = director.preview_frame(0.5)
        # P1 (T066 review): every preview_frame returns the constant master
        # canvas (here the YOUTUBE 1920x1080), not the source resolution.
        self.assertEqual(frame.shape, (1080, 1920, 3))
        self.assertEqual(frame.dtype, np.uint8)
        # red source: R (index 2 in BGR) is dominant
        self.assertGreater(float(frame[100, 100, 2]), 150.0)

    def test_preview_frame_preview_scale_halves_resolution(self):
        # T050: the preview composes at a reduced resolution (0.5 → 960x540)
        # for fluid playback; without the scale it stays full resolution.
        # The canvas stays constant across scales (P1) — only its size halves.
        director = Director(make_project(self.dir / "a.mp4"), YOUTUBE)
        small = director.preview_frame(0.5, preview_scale=0.5)
        self.assertEqual(small.shape, (540, 960, 3))
        # the red hue survives the scale (WYSIWYG content preserved)
        self.assertGreater(float(small[50, 50, 2]), 150.0)
        full = director.preview_frame(0.5)
        self.assertEqual(full.shape, (1080, 1920, 3))

    def test_preview_frame_during_blend_uses_both_sources(self):
        director = Director(make_project(self.dir / "a.mp4",
                                         self.dir / "b.mp4"), YOUTUBE)
        # t=4.0 is the CENTER of the crossfade window [3.75, 4.25] -> p=0.5,
        # a true 50/50 mix of the outgoing (red) and incoming (blue) frames.
        frame = director.preview_frame(4.0)
        # T066: a blend normalizes both sources onto the master canvas before
        # compose, so the output is the profile canvas (1920x1080), not the
        # source resolution.
        self.assertEqual(frame.shape, (1080, 1920, 3))
        b, g, r = (float(frame[100, 100, c]) for c in range(3))
        self.assertGreater(r, 80.0)
        self.assertGreater(b, 80.0)

    def test_auto_cue_boundary_visually_blends_both_videos(self):
        from videoomatic.mix_planner import plan_mix

        project = make_project(self.dir / "a.mp4", self.dir / "b.mp4", td=1.0)
        analyses = (
            AudioAnalysis(duration_sec=4.0, sample_rate=48000,
                          audible_start_sec=0.5, audible_end_sec=3.5),
            AudioAnalysis(duration_sec=4.0, sample_rate=48000,
                          audible_start_sec=0.5, audible_end_sec=3.5),
        )
        mix = plan_mix(project, analyses, phase_lock_available=False)
        director = Director(project, YOUTUBE)
        director._cached_plan = director._plan_from_mix(mix)
        boundary = mix.cuts[1].start_sec
        frame = director.preview_frame(boundary)
        b, _, r = (float(frame[100, 100, c]) for c in range(3))
        self.assertGreater(r, 80.0)
        self.assertGreater(b, 80.0)

    def test_preview_frame_arbitrary_playhead_times(self):
        # Arbitrary scrub times (not frame-aligned) must decode: the seek
        # edge case (output-seek + short -t) used to return zero frames. P1
        # (T066 review): the canvas must be constant before (0.1333), during
        # (3.75, 4.25) and after (7.25) a transition — no source-resolution
        # frames that would make overlays jump.
        director = Director(make_project(self.dir / "a.mp4",
                                         self.dir / "b.mp4"), YOUTUBE)
        for t in (0.1333, 3.75, 4.25, 7.25):
            frame = director.preview_frame(t)
            self.assertEqual(frame.shape, (1080, 1920, 3))
            self.assertEqual(frame.dtype, np.uint8)


class TestMixedShapeCanvas(unittest.TestCase):
    """T066 (FR-E29 / SC-E28): mixed-resolution/orientation sources must blend
    onto a single master canvas instead of tripping a numpy broadcast error.

    A horizontal (16:9) and a vertical (9:16) source are crossed with a
    crossfade; `preview_frame` must normalize both onto the profile canvas
    before `composer.blend`, through the persistent-decoder (GUI), exact-scrub
    and render paths alike.
    """

    @classmethod
    def setUpClass(cls):
        if not shutil.which("ffmpeg"):
            raise unittest.SkipTest("ffmpeg required")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "testsrc=size=320x180:r=30:d=2",
             "-pix_fmt", "yuv420p", str(cls.dir / "h.mp4")], check=True)
        # Vertical (9:16) solid-red source for an obvious contained region.
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "color=c=red:size=180x320:r=30:d=2",
             "-pix_fmt", "yuv420p", str(cls.dir / "v.mp4")], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _project(self):
        return Project(
            name="mixed",
            sources=[ClipConfig(source_path=str(self.dir / "h.mp4"),
                                 duration_sec=2.0),
                     ClipConfig(source_path=str(self.dir / "v.mp4"),
                                 duration_sec=2.0)],
            transition=TransitionConfig(kind="crossfade", duration_sec=0.5),
            overlays=OverlayConfig(), voice_over=VoiceOverConfig())

    def _canvas(self, scale=1.0):
        w = max(1, int(round(YOUTUBE_SMALL.width * scale)))
        h = max(1, int(round(YOUTUBE_SMALL.height * scale)))
        return (h, w, 3)

    def test_blend_mixed_orientation_no_broadcast_error(self):
        # Exact scrub (decoder=None) through a 16:9↔9:16 crossfade.
        director = Director(self._project(), YOUTUBE_SMALL)
        frame = director.preview_frame(2.0)   # boundary center, inside window
        self.assertEqual(frame.shape, self._canvas())
        self.assertEqual(frame.dtype, np.uint8)

    def test_blend_mixed_orientation_gui_decoder_path(self):
        # The original GUI path: persistent decoder with scale only (no canvas)
        # — this used to feed mismatched shapes to composer.blend.
        from videoomatic.preview import PreviewDecoderCache

        director = Director(self._project(), YOUTUBE_SMALL)
        decoder = PreviewDecoderCache(scale=0.5)
        try:
            frame = director.preview_frame(2.0, decoder=decoder,
                                           preview_scale=0.5)
        finally:
            decoder.close()
        self.assertEqual(frame.shape, self._canvas(0.5))

    def test_blend_contains_vertical_source_with_pillarbox(self):
        # At p=1 the vertical red source is fully shown and contained into the
        # 16:9 canvas: its left/right edges are black pillarbox bars.
        director = Director(self._project(), YOUTUBE_SMALL)
        frame = director.preview_frame(2.25)   # p=1.0 → incoming only
        self.assertEqual(int(frame[:, :5, :].sum()), 0)
        cy, cx = frame.shape[0] // 2, frame.shape[1] // 2
        self.assertGreater(float(frame[cy, cx, 2]), 120.0)

    def test_persistent_and_scrub_share_canvas(self):
        # SC-E28: persistent preview and exact scrub yield the same canvas.
        from videoomatic.preview import PreviewDecoderCache

        director = Director(self._project(), YOUTUBE_SMALL)
        scrub = director.preview_frame(2.0)
        decoder = PreviewDecoderCache(scale=None)
        try:
            persistent = director.preview_frame(2.0, decoder=decoder)
        finally:
            decoder.close()
        self.assertEqual(scrub.shape, persistent.shape)





class TestRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise unittest.SkipTest("ffmpeg/ffprobe required")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        # Short clips keep the E2E render fast in CI (each frame decodes with
        # its own ffmpeg): 0.5s x2 = 30 master frames.
        make_source(cls.dir / "a.mp4", seconds=0.5, color="red")
        make_source(cls.dir / "b.mp4", seconds=0.5, color="blue")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _probe(self, path: Path) -> dict:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_name,width,height", "-of", "json", str(path)],
            capture_output=True, text=True)
        stream = json.loads(proc.stdout)["streams"][0]
        return stream

    def test_render_24fps_source_produces_smooth_30fps(self):
        # T055: a 24fps source renders a 30fps output with the FULL frame
        # count (no slow-motion cadence, no EOF tail) via pipe fps
        # normalization.
        source = self.dir / "c24.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "testsrc=duration=1:r=24:size=640x360",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source)],
            check=True)
        proj = make_project(source, duration=1.0)
        out = self.dir / "out24"
        result = Director(proj, YOUTUBE_SMALL).render(out, [YOUTUBE_SMALL])
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(result.frames, 30)      # 1s @ 30fps, full count
        stream = self._probe(Path(result.outputs[0]))
        self.assertEqual((int(stream["width"]), int(stream["height"])),
                         (320, 180))

    def test_render_publishes_one_mp4_per_format(self):
        proj = make_project(self.dir / "a.mp4", self.dir / "b.mp4", td=0.2, duration=0.5)
        out = self.dir / "out"
        result = Director(proj, YOUTUBE_SMALL).render(out, [YOUTUBE_SMALL,
                                                            TIKTOK_SMALL])
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(result.outputs), 2)
        self.assertEqual(result.frames, 30)       # 1s @ 30fps
        self.assertAlmostEqual(result.duration_sec, 1.0, places=1)
        files = {Path(p).name for p in result.outputs}
        self.assertEqual(files, {"render-test-youtube.mp4",
                                 "render-test-tiktok.mp4"})
        yt = self._probe(Path(result.outputs[0]))
        self.assertEqual(yt["codec_name"], "h264")
        self.assertEqual((int(yt["width"]), int(yt["height"])), (320, 180))
        tk = self._probe(Path(result.outputs[1]))
        self.assertEqual((int(tk["width"]), int(tk["height"])), (180, 320))

    def test_auto_cue_render_has_real_visual_overlap(self):
        from videoomatic.mix_planner import plan_mix

        proj = make_project(self.dir / "a.mp4", self.dir / "b.mp4",
                            td=0.1, duration=0.5)
        analyses = (
            AudioAnalysis(duration_sec=0.5, sample_rate=48000,
                          audible_start_sec=0.0, audible_end_sec=0.4),
            AudioAnalysis(duration_sec=0.5, sample_rate=48000,
                          audible_start_sec=0.1, audible_end_sec=0.5),
        )
        mix = plan_mix(proj, analyses, phase_lock_available=False)
        result = Director(proj, YOUTUBE_SMALL).render(
            self.dir / "out-autocue", [YOUTUBE_SMALL], mix_plan=mix)
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(result.frames, 21)       # 0.7 s @ 30 fps
        stream = self._probe(Path(result.outputs[0]))
        self.assertEqual(stream["codec_name"], "h264")
        self.assertEqual((int(stream["width"]), int(stream["height"])),
                         (320, 180))

        boundary = mix.cuts[1].start_sec
        decoded = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", str(boundary),
             "-i", result.outputs[0], "-frames:v", "1", "-f", "rawvideo",
             "-pix_fmt", "bgr24", "-"], capture_output=True, check=True)
        frame = np.frombuffer(decoded.stdout, dtype=np.uint8).reshape(180, 320, 3)
        b, _, r = (float(frame[90, 160, c]) for c in range(3))
        self.assertGreater(r, 80.0)
        self.assertGreater(b, 80.0)

    def test_render_reports_progress(self):
        proj = make_project(self.dir / "a.mp4", self.dir / "b.mp4", td=0.2, duration=0.5)
        out = self.dir / "out2"
        seen: list[float] = []
        Director(proj, YOUTUBE_SMALL).render(
            out, [YOUTUBE_SMALL], on_progress=lambda e: seen.append(e.progress))
        self.assertTrue(seen)
        self.assertAlmostEqual(seen[-1], 100.0)
        self.assertLessEqual(max(seen), 100.0)

    def test_render_falls_back_to_software_encoder(self):
        # T031 regression: a hardware codec that is announced but cannot
        # initialize (e.g. h264_vaapi on a GPU-less CI runner) kills the
        # ffmpeg pipe mid-write; render must retry the whole pass with the
        # software fallback instead of failing with a Broken pipe, and the
        # result must report the codec that was ACTUALLY used.
        import videoomatic.hardware as hw
        from dataclasses import replace
        from unittest import mock

        caps = hw.detect()
        fake = replace(caps, encode_codec="h264_vaapi", platform="linux",
                       software_fallback="libx264", hwaccel=None)
        with mock.patch("videoomatic.hardware.detect", return_value=fake):
            proj = make_project(self.dir / "a.mp4", td=0.2, duration=0.5)
            out = self.dir / "out-fallback"
            result = Director(proj, YOUTUBE_SMALL).render(
                out, [YOUTUBE_SMALL])
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(result.codec, "libx264")
        mp4s = list(out.glob("*.mp4"))
        self.assertEqual(len(mp4s), 1)
        self.assertGreater(mp4s[0].stat().st_size, 0)

    def test_render_cancellation_leaves_no_outputs(self):
        proj = make_project(self.dir / "a.mp4", self.dir / "b.mp4", td=0.2, duration=0.5)
        out = self.dir / "out3"
        cancel = threading.Event()
        cancel.set()   # cancel before the first frame
        result = Director(proj, YOUTUBE_SMALL).render(
            out, [YOUTUBE_SMALL], cancel_event=cancel)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(list(out.glob("*.mp4")), [])
        self.assertEqual(list(out.glob("*.bak")), [])

    def test_render_failure_is_reported_and_clean(self):
        missing = self.dir / "missing.mp4"
        proj = make_project(self.dir / "a.mp4", missing, td=0.2, duration=0.5)
        out = self.dir / "out4"
        result = Director(proj, YOUTUBE_SMALL).render(out, [YOUTUBE_SMALL])
        self.assertEqual(result.status, "failed")
        self.assertIsNotNone(result.error)
        self.assertEqual(list(out.glob("*.mp4")), [])
        self.assertEqual(list(out.glob("*.tmp")), [])


class TestTempWorkspace(unittest.TestCase):
    def test_publish_all_commits_and_cleans_backups(self):
        ws = TempWorkspace()
        dest = Path(tempfile.mkdtemp())
        try:
            (dest / "a.mp4").write_bytes(b"old-a")
            (dest / "b.mp4").write_bytes(b"old-b")
            tmp_a = ws.root / "a.mp4"
            tmp_b = ws.root / "b.mp4"
            tmp_a.write_bytes(b"new-a")
            tmp_b.write_bytes(b"new-b")
            published = ws.publish_all({"a.mp4": tmp_a, "b.mp4": tmp_b}, dest)
            self.assertEqual(len(published), 2)
            self.assertEqual((dest / "a.mp4").read_bytes(), b"new-a")
            self.assertEqual((dest / "b.mp4").read_bytes(), b"new-b")
            self.assertEqual(list(dest.glob("*.bak")), [])
        finally:
            shutil.rmtree(dest)
            ws.cleanup()

    def test_publish_all_rolls_back_on_failure(self):
        ws = TempWorkspace()
        dest = Path(tempfile.mkdtemp())
        try:
            (dest / "a.mp4").write_bytes(b"old-a")
            tmp_a = ws.root / "a.mp4"
            tmp_a.write_bytes(b"new-a")
            missing = ws.root / "nope.mp4"
            with self.assertRaises(FileNotFoundError):
                ws.publish_all({"a.mp4": tmp_a, "b.mp4": missing}, dest)
            # a.mp4 restored to its previous content; no backups left
            self.assertEqual((dest / "a.mp4").read_bytes(), b"old-a")
            self.assertEqual(list(dest.glob("*.bak")), [])
        finally:
            shutil.rmtree(dest)
            ws.cleanup()


class TestCliRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("ffmpeg"):
            raise unittest.SkipTest("ffmpeg required")
        try:
            from videoomatic.analysis import backend_signature
        except ImportError:  # pragma: no cover
            raise unittest.SkipTest("analysis unavailable")
        if backend_signature()[0] == "none":
            raise unittest.SkipTest("no BPM backend")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        # Two decodable clips WITH audio: analyze_sources requires >= 2
        # sources with decodable audio (ADR-0008). Explicit codecs (like
        # test_audio.make_clip) so the runner's ffmpeg muxes a decodable
        # AAC track reliably.
        for name, color, freq in (("a.mp4", "red", 440),
                                  ("b.mp4", "blue", 660)):
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error",
                 "-f", "lavfi", "-i",
                 f"testsrc=duration=0.5:r=30:size=320x180",
                 "-f", "lavfi", "-i",
                 f"sine=frequency={freq}:duration=0.5",
                 "-shortest", "-c:v", "libx264", "-c:a", "aac",
                 "-pix_fmt", "yuv420p",
                 str(cls.dir / name)], check=True)
        proj = make_project(cls.dir / "a.mp4", cls.dir / "b.mp4",
                            td=0.2, duration=0.5)
        from videoomatic.persistence import project_to_dict
        (cls.dir / "project.json").write_text(
            json.dumps(project_to_dict(proj)))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_cli_render_exit_ok_and_produces_files(self):
        from videoomatic.cli import EXIT_OK, _cmd_render

        class Args:
            project_json = str(self.dir / "project.json")
            formats = ["youtube"]
            output_dir = str(self.dir / "cli-out")
            cache_dir = str(self.dir / "cache")

        result = _cmd_render(Args())
        self.assertEqual(result, EXIT_OK)
        outs = list((self.dir / "cli-out").glob("*.mp4"))
        self.assertEqual(len(outs), 1)                # T053: single 16:9
        self.assertTrue(all(p.stat().st_size > 0 for p in outs))


if __name__ == "__main__":
    unittest.main()
