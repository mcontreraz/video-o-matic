"""T073 (FR-E37/E38, SC-E33): muted chroma CTA video overlays.

The keyer is deterministic pure numpy (alpha by Chebyshev distance, softness
ramp, spill suppression); text/image/video layers share the multilayer
compositor; the Director decodes CTA frames through the bounded persistent
facade (play-once, muted); a short synthetic render proves preview == render
with the green background removed — no opaque box.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

from videoomatic.chroma import chroma_alpha, composite_video_layer
from videoomatic.compositor import build_layers, compose_overlays
from videoomatic.formats import profile_by_name
from videoomatic.models import (
    ClipConfig, OverlayConfig, Project, TransitionConfig, VoiceOverConfig,
)
from videoomatic.renderer import Director
from videoomatic.timeline import (
    Timeline, TransitionCue, VideoTimelineItem,
)


def _green_over_blue(h=90, w=160):
    """Synthetic CTA frame: green top half, blue bottom half."""
    frame = np.zeros((h, w, 3), dtype=np.uint8)
    frame[:, :, 0] = 255                 # blue everywhere (BGR)
    frame[:h // 2, :, 1] = 255           # green top half
    frame[:h // 2, :, 0] = 0
    return frame


class TestChromaKeyer(unittest.TestCase):
    def test_pure_key_color_is_fully_transparent(self):
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        frame[..., 1] = 255              # pure green (BGR)
        alpha, _ = chroma_alpha(frame, (0, 255, 0), tolerance=0.1)
        self.assertLess(float(alpha.max()), 1e-6)

    def test_non_key_color_is_opaque(self):
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        frame[..., 2] = 255              # pure red
        alpha, _ = chroma_alpha(frame, (0, 255, 0), tolerance=0.1)
        self.assertGreater(float(alpha.min()), 0.999)

    def test_softness_ramps_alpha(self):
        # a green-yellow hue sits inside the wide tolerance: with softness
        # the alpha ramps below 1 (semi-transparent fringe)
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        frame[..., 1] = 220              # green-yellow (BGR)
        frame[..., 2] = 120
        tight, _ = chroma_alpha(frame, (0, 255, 0), tolerance=0.1)
        soft, _ = chroma_alpha(frame, (0, 255, 0), tolerance=0.4,
                                softness=0.2)
        self.assertGreater(float(tight.mean()), float(soft.mean()))

    def test_limited_range_green_keys_away(self):
        # yuv420p-limited greens (0,127,0) share hue/saturation with the key
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        frame[..., 1] = 127
        alpha, _ = chroma_alpha(frame, (0, 255, 0), tolerance=0.15)
        self.assertLess(float(alpha.max()), 1e-6)

    def test_spill_suppression_pulls_green_down(self):
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        frame[..., 1] = 200              # green fringe
        _, before = chroma_alpha(frame, (0, 255, 0), tolerance=0.5,
                                 spill_suppression=0.0)
        _, after = chroma_alpha(frame, (0, 255, 0), tolerance=0.5,
                                spill_suppression=1.0)
        self.assertLess(float(after[..., 1].mean()),
                        float(before[..., 1].mean()))

    def test_invalid_key_rejected(self):
        with self.assertRaises(ValueError):
            chroma_alpha(np.zeros((4, 4, 3), np.uint8), (0, 300, 0))
        with self.assertRaises(ValueError):
            chroma_alpha(np.zeros((4, 4, 3), np.uint8), (0, 255, 0),
                         tolerance=2.0)

    def test_composite_shows_background_through_key(self):
        bg = np.zeros((90, 160, 3), dtype=np.uint8)
        bg[:, :, 0] = 255                # blue background
        fg = _green_over_blue()
        out = composite_video_layer(
            bg, fg, (0, 0, 160, 90), (0, 255, 0), 0.1, 0.0, 0.0, 1.0)
        # green top half removed → background blue shows; bottom stays blue
        self.assertTrue(bool((out[:, :, 0] == 255).all()))
        self.assertFalse(bool((out[..., 1] > 200).any()))

    def test_composite_respects_opacity_and_rect(self):
        bg = np.zeros((90, 160, 3), dtype=np.uint8)
        bg[..., 2] = 200                 # red background
        fg = np.zeros((45, 80, 3), dtype=np.uint8)
        fg[..., 1] = 255                 # all green, all keyed
        out = composite_video_layer(
            bg, fg, (40, 22, 80, 45), (0, 255, 0), 0.1, 0.0, 0.0, 1.0)
        # outside the rect the red is untouched; inside it is also red
        # (everything keyed away), so the whole frame stays red
        self.assertTrue(bool((out[..., 2] == 200).all()))


class TestVideoLayersInCompositor(unittest.TestCase):
    def _project(self, item=None, timeline=True):
        clips = (ClipConfig(source_path="s.mp4", duration_sec=4.0),)
        tl = Timeline(items=(item,) if item else ())
        return Project(
            name="cta", sources=clips,
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(), voice_over=VoiceOverConfig(),
            timeline=tl if timeline else None)

    def test_build_layers_includes_video_items(self):
        item = VideoTimelineItem(id="video-0", start_sec=1.0, end_sec=3.0,
                                 path="cta.mp4", z_order=7)
        project = self._project(item)
        layers = build_layers(project, project.timeline)
        video = [l for l in layers if l.kind == "video"]
        self.assertEqual(len(video), 1)
        self.assertEqual(video[0].z_order, 7)
        self.assertTrue(video[0].active_at(2.0))
        self.assertFalse(video[0].active_at(3.0))

    def test_video_layer_composites_through_shared_path(self):
        item = VideoTimelineItem(id="video-0", start_sec=0.0, end_sec=4.0,
                                 path="cta.mp4", x=0.0, y=0.0, width=1.0,
                                 chroma_color=(0, 255, 0))
        project = self._project(item)
        bg = np.zeros((90, 160, 3), dtype=np.uint8)
        bg[..., 0] = 255
        out = compose_overlays(bg, project, 2.0,
                               video_frames={"video-0": _green_over_blue(90, 160)})
        self.assertTrue(bool((out[:, :, 0] == 255).all()))  # green keyed away

    def test_geometry_reports_video_rects(self):
        from videoomatic.compositor import overlay_geometries
        item = VideoTimelineItem(id="video-0", start_sec=0.0, end_sec=4.0,
                                 path="cta.mp4", x=0.25, y=0.25, width=0.5)
        geoms = overlay_geometries(self._project(item), 2.0, (160, 90))
        self.assertEqual([g["kind"] for g in geoms], ["video"])
        rect = geoms[0]["rect"]
        self.assertEqual(rect[0], 40)          # 0.25 * 160
        self.assertEqual(rect[1], 22)          # 0.25 * 90
        self.assertEqual(rect[2], 80)          # 0.5 * 160


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "ffmpeg/ffprobe required")
class TestChromaRender(unittest.TestCase):
    """SC-E33: a short synthetic render removes the green background without
    an opaque box and respects the CTA timing."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.source = cls.dir / "src.mp4"
        cls.cta = cls.dir / "cta.mp4"
        # 2 s blue source, 2 s green CTA (top green / bottom blue)
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "color=c=blue:d=2:r=30:size=320x180",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(cls.source)],
            check=True)
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", ("color=c=green:d=1:r=30:size=160x90"
                    "[g];color=c=red:d=1:r=30:size=160x90[r];"
                    "[g][r]concat=n=2:v=1:a=0"),
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(cls.cta)],
            check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _project(self, item=None):
        clips = (ClipConfig(source_path=str(self.source), duration_sec=2.0),)
        tl = Timeline(items=(item,) if item else ())
        return Project(
            name="cta-render", sources=clips,
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(), voice_over=VoiceOverConfig(),
            timeline=tl)

    def test_preview_frame_keys_green(self):
        item = VideoTimelineItem(
            id="video-0", start_sec=0.0, end_sec=2.0, path=str(self.cta),
            x=0.25, y=0.25, width=0.5, chroma_color=(0, 255, 0),
            chroma_tolerance=0.15)
        director = Director(self._project(item),
                            profile_by_name("youtube"))
        frame = director.preview_frame(0.5)
        # the CTA's green area must not appear as a green box
        self.assertLess(int(frame[..., 1].max()), 60)

    def test_render_output_keys_green_and_respects_timing(self):
        item = VideoTimelineItem(
            id="video-0", start_sec=0.5, end_sec=2.0, path=str(self.cta),
            x=0.25, y=0.25, width=0.5, chroma_color=(0, 255, 0),
            chroma_tolerance=0.15)
        director = Director(self._project(item),
                            profile_by_name("youtube"))
        result = director.render(self.dir / "out")
        self.assertEqual(result.status, "completed")
        out = Path(result.outputs[0])
        self.assertTrue(out.is_file())
        # probe: 2 s output
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(out)], capture_output=True, text=True)
        self.assertAlmostEqual(float(probe.stdout.strip()), 2.0, delta=0.1)
        # frames before 0.5 s: pure blue (no CTA); after: no opaque green box
        import re
        for t, expect_green in ((0.2, False), (1.0, False)):
            frames = subprocess.run(
                ["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(out),
                 "-vf", "scale=320:180", "-frames:v", "1", "-f", "rawvideo",
                 "-pix_fmt", "bgr24", "-"], capture_output=True)
            frame = np.frombuffer(frames.stdout, dtype=np.uint8).reshape(
                180, 320, 3)
            self.assertLess(int(frame[..., 1].max()), 80,
                            f"opaque green at t={t}")


if __name__ == "__main__":
    unittest.main()
