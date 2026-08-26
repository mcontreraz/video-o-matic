"""Tests for videoomatic.overlays — text + PNG overlays (Phase D, T017).

Covers SC-E25/E26 and ADR-0006:
- text: PIL → RGBA layer, anchor placement, color, window, alpha composite
- images: normalized rect → pixel rect, transparency (no black box), opacity,
  aspect-kept resize, z-order, time window, off-frame clipping, 16:9 and 9:16
- legacy logo_* → images[0] renders identically (SC-E26)
- deterministic combined overlay operation ready for Director wiring (T033)
"""

import os
import tempfile
import unittest
from pathlib import Path

import numpy as np

from videoomatic.models import (
    ClipConfig,
    ExportProfile,
    ImageOverlay,
    OverlayConfig,
    Project,
    TransitionConfig,
    VoiceOverConfig,
)
from videoomatic.overlays import (
    composite_text_layer,
    image_visible,
    render_image_overlays,
    render_overlay_frame,
    render_text_layer,
    text_bbox,
    text_visible,
)
from videoomatic.persistence import project_from_dict

YOUTUBE = ExportProfile(name="youtube", width=1920, height=1080)


def make_png(path: Path, rgb=(255, 0, 0), alpha=255, size=(8, 8)) -> None:
    """Solid-color RGBA PNG."""
    arr = np.zeros((size[1], size[0], 4), dtype=np.uint8)
    arr[..., 0], arr[..., 1], arr[..., 2] = rgb
    arr[..., 3] = alpha
    from PIL import Image

    Image.fromarray(arr, "RGBA").save(path)


def frame(h=32, w=64, value=0) -> np.ndarray:
    return np.full((h, w, 3), value, dtype=np.uint8)


def overlay(path, x=0.0, y=0.0, width=0.5, **kw) -> ImageOverlay:
    return ImageOverlay(path=str(path), x=x, y=y, width=width, **kw)


def near(a, b, tol=2) -> bool:
    return bool(np.max(np.abs(np.asarray(a, dtype=np.int16)
                              - np.asarray(b, dtype=np.int16))) <= tol)


class TestTextOverlay(unittest.TestCase):
    def test_layer_shape_and_alpha(self):
        layer = render_text_layer("MIX", frame_size=(200, 100), font_size=24)
        self.assertEqual(layer.shape, (100, 200, 4))
        self.assertEqual(layer.dtype, np.uint8)
        self.assertGreater(int(layer[..., 3].max()), 0)   # text drawn

    def test_top_left_anchored_near_corner(self):
        layer = render_text_layer("MIX", frame_size=(200, 100), font_size=24,
                                  position="top-left")
        alpha = layer[..., 3]
        self.assertGreater(int(alpha[:40, :80].max()), 0)
        self.assertEqual(int(alpha[90:, 180:].max()), 0)  # far corner empty

    def test_bottom_right_anchored_near_corner(self):
        layer = render_text_layer("MIX", frame_size=(200, 100), font_size=24,
                                  position="bottom-right")
        alpha = layer[..., 3]
        self.assertGreater(int(alpha[70:, 130:].max()), 0)
        self.assertEqual(int(alpha[:30, :60].max()), 0)

    def test_color_applied(self):
        layer = render_text_layer("MIX", frame_size=(200, 100), font_size=24,
                                  color="#FF0000", position="top-left")
        mask = layer[..., 3] > 0
        self.assertEqual(int(layer[..., 0][mask].min()), 255)   # R (RGBA)
        self.assertEqual(int(layer[..., 1][mask].max()), 0)     # G
        self.assertEqual(int(layer[..., 2][mask].max()), 0)     # B

    def test_multiline(self):
        single = render_text_layer("AB", frame_size=(200, 100), font_size=20)
        multi = render_text_layer("AB\nCD", frame_size=(200, 100), font_size=20)
        self.assertGreater(int(multi[..., 3].sum()), int(single[..., 3].sum()))

    def test_invalid_position_rejected(self):
        with self.assertRaises(ValueError):
            render_text_layer("MIX", frame_size=(64, 64), position="middle")

    def test_composite_text_white_over_black(self):
        layer = render_text_layer("MIX", frame_size=(64, 32), font_size=20,
                                  position="center")
        out = composite_text_layer(frame(32, 64, 0), layer)
        self.assertGreater(int(out[..., 0].max()), 200)  # white-ish text

    def test_text_visible_window(self):
        self.assertFalse(text_visible(OverlayConfig(), 0.5, 10.0))      # no text
        self.assertTrue(text_visible(OverlayConfig(text="MIX"), 5.0, 10.0))
        cfg = OverlayConfig(text="MIX", text_duration_sec=1.0)
        self.assertTrue(text_visible(cfg, 0.5, 10.0))
        self.assertFalse(text_visible(cfg, 1.5, 10.0))     # window closed

    # ---- free placement (T048, ADR-0006 §3) -------------------------- #
    def test_free_placement_center(self):
        layer = render_text_layer("MIX", frame_size=(200, 100), font_size=24,
                                  position=None, anchor="center",
                                  x=0.5, y=0.5)
        alpha = layer[..., 3]
        self.assertGreater(int(alpha[35:65, 80:120].max()), 0)   # center band
        self.assertEqual(int(alpha[:10, :20].max()), 0)          # corners empty

    def test_free_placement_top_left_corner(self):
        layer = render_text_layer("MIX", frame_size=(200, 100), font_size=24,
                                  position=None, anchor="top-left",
                                  x=0.0, y=0.0)
        alpha = layer[..., 3]
        self.assertGreater(int(alpha[:20, :40].max()), 0)        # near origin
        self.assertEqual(int(alpha[60:, 150:].max()), 0)         # far corner empty

    def test_free_placement_bottom_right_anchor(self):
        # anchor bottom-right at (1, 1) → box flush to the bottom-right.
        layer = render_text_layer("MIX", frame_size=(200, 100), font_size=24,
                                  position=None, anchor="bottom-right",
                                  x=1.0, y=1.0)
        alpha = layer[..., 3]
        self.assertGreater(int(alpha[80:, 160:].max()), 0)
        self.assertEqual(int(alpha[:30, :60].max()), 0)

    def test_text_bbox_deterministic(self):
        self.assertEqual(text_bbox("MIX\nTWO", 24), text_bbox("MIX\nTWO", 24))
        w1, h1 = text_bbox("SHORT", 16)
        w2, h2 = text_bbox("MUCH LONGER TEXT", 24)
        self.assertGreater(w2, w1)
        self.assertGreater(h2, h1)

    def test_render_overlay_frame_free_text(self):
        config = OverlayConfig(text="MIX", text_position=None,
                               text_anchor="center", text_x=0.5, text_y=0.5)
        project = Project(
            name="p", sources=(), transition=TransitionConfig(kind="cut"),
            overlays=config, voice_over=VoiceOverConfig())
        out = render_overlay_frame(frame(100, 200), project, 0.5,
                                   total_sec=10.0)
        self.assertGreater(int(out[35:65, 80:120].max()), 0)    # text centered


class TestImageOverlayRendering(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        make_png(self.dir / "red.png", rgb=(255, 0, 0))
        make_png(self.dir / "blue.png", rgb=(0, 0, 255))
        make_png(self.dir / "wide.png", rgb=(0, 255, 0), size=(8, 4))

    def tearDown(self):
        self.tmp.cleanup()

    def test_opaque_image_no_black_box(self):
        # Rect (0, 0, 0.5) en 64×32 → mitad izquierda roja; resto intacto.
        out = render_image_overlays(frame(32, 64, 0),
                                    [overlay(self.dir / "red.png")], 0.0)
        self.assertTrue(near(out[:32, :32], (0, 0, 255)))
        self.assertTrue(near(out[:, 32:], (0, 0, 0)))

    def test_opacity_scales_alpha(self):
        # bg gris 100 + rojo opacidad 0.5 → mezcla alfa real (sin caja negra).
        out = render_image_overlays(frame(32, 64, 100),
                                    [overlay(self.dir / "red.png", opacity=0.5)], 0.0)
        px = out[8, 8]
        self.assertTrue(near(px, (50, 50, 177), tol=2))

    def test_partial_alpha_png_respected(self):
        make_png(self.dir / "half.png", rgb=(255, 0, 0), alpha=128)
        out = render_image_overlays(frame(32, 64, 0),
                                    [overlay(self.dir / "half.png")], 0.0)
        px = out[8, 8]
        self.assertTrue(near(px, (0, 0, 127), tol=2))     # half red, no black

    def test_aspect_kept_from_png(self):
        # PNG 8×4 (h/w = 0.5) con width 0.5 en 64×32 → 32×16 px.
        out = render_image_overlays(frame(32, 64, 0),
                                    [overlay(self.dir / "wide.png")], 0.0)
        self.assertTrue(near(out[:16, :32], (0, 255, 0)))
        self.assertTrue(near(out[16:, :], (0, 0, 0)))     # height respects aspect
        self.assertTrue(near(out[:, 32:], (0, 0, 0)))

    def test_z_order_higher_on_top(self):
        images = [overlay(self.dir / "blue.png", width=0.5, z_order=0),
                  overlay(self.dir / "red.png", width=0.5, z_order=1)]
        out = render_image_overlays(frame(32, 64, 0), images, 0.0)
        self.assertTrue(near(out[8, 8], (0, 0, 255)))     # red (z=1) on top
        swapped = [overlay(self.dir / "blue.png", width=0.5, z_order=1),
                   overlay(self.dir / "red.png", width=0.5, z_order=0)]
        out = render_image_overlays(frame(32, 64, 0), swapped, 0.0)
        self.assertTrue(near(out[8, 8], (255, 0, 0)))     # blue (z=1) on top

    def test_time_window(self):
        img = overlay(self.dir / "red.png", start_sec=1.0, end_sec=2.0)
        self.assertFalse(image_visible(img, 0.5))
        self.assertTrue(image_visible(img, 1.5))
        self.assertFalse(image_visible(img, 2.0))         # end exclusive
        self.assertEqual(int(render_image_overlays(frame(), [img], 0.5)[8, 8, 0]), 0)
        self.assertTrue(near(render_image_overlays(frame(), [img], 1.5)[8, 8], (0, 0, 255)))

    def test_off_frame_clipped_without_error(self):
        img = overlay(self.dir / "red.png", x=0.9, y=0.9, width=0.5)
        out = render_image_overlays(frame(32, 64, 0), [img], 0.0)
        # Rect (58, 29) → (90, 61): solo la esquina visible (filas 29..31,
        # cols 58..63) tiene rojo.
        self.assertTrue(near(out[29:32, 58:64], (0, 0, 255)))
        self.assertTrue(near(out[:20, :40], (0, 0, 0)))

    def test_16_9_and_9_16_placement(self):
        # El rect normalizado mapea idéntico en 16:9 (1920×1080) y 9:16 (1080×1920).
        rect = (0.25, 0.25, 0.25)
        outs = []
        for (w, h) in ((1920, 1080), (1080, 1920)):
            out = render_image_overlays(frame(h, w, 0),
                                        [overlay(self.dir / "red.png",
                                                 x=rect[0], y=rect[1], width=rect[2])],
                                        0.0)
            outs.append(out)
        a, b = outs
        # Centro del rect en píxeles: (0.375w, 0.375h) dentro de la imagen.
        for i, (w, h) in enumerate(((1920, 1080), (1080, 1920))):
            out = outs[i]
            self.assertTrue(near(out[int(0.375 * h), int(0.375 * w)], (0, 0, 255)))


class TestRenderOverlayFrame(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        make_png(self.dir / "logo.png", rgb=(255, 0, 0))
        self.project = Project(
            name="ov",
            sources=[ClipConfig(source_path="s.mp4", duration_sec=5.0)],
            transition=TransitionConfig(kind="cut", duration_sec=0.0),
            overlays=OverlayConfig(
                text="MIX", text_duration_sec=1.0,
                images=[overlay(self.dir / "logo.png", x=0.0, y=0.0, width=0.25)],
            ),
            voice_over=VoiceOverConfig(),
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_text_and_image_both_composed(self):
        out = render_overlay_frame(frame(32, 64, 0), self.project, 0.5)
        # Logo en la esquina + texto centrado inferior.
        self.assertTrue(near(out[4, 4], (0, 0, 255)))
        self.assertGreater(int(out[..., 0].max()), 150)   # texto blanco presente

    def test_text_window_respected(self):
        with_text = render_overlay_frame(frame(32, 64, 0), self.project, 0.5)
        without = render_overlay_frame(frame(32, 64, 0), self.project, 2.0)
        self.assertGreater(int(with_text[..., 0].sum()), int(without[..., 0].sum()))
        # El logo (sin ventana) sigue presente en ambos.
        self.assertTrue(near(without[4, 4], (0, 0, 255)))

    def test_combined_operation_is_deterministic(self):
        # Pure-operation determinism; actual preview/render parity remains T033/T035.
        a = render_overlay_frame(frame(32, 64, 0), self.project, 0.5)
        b = render_overlay_frame(frame(32, 64, 0), self.project, 0.5)
        self.assertTrue(np.array_equal(a, b))

    def test_input_frame_not_mutated(self):
        base = frame(32, 64, 0)
        render_overlay_frame(base, self.project, 0.5)
        self.assertTrue(np.array_equal(base, np.zeros_like(base)))


class TestLegacyMigrationRendering(unittest.TestCase):
    """SC-E26: un proyecto v1 con logo_* migra y renderiza idéntico."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        make_png(self.dir / "logo.png", rgb=(255, 0, 0))

    def tearDown(self):
        self.tmp.cleanup()

    def test_migrated_rect_renders_deterministically(self):
        data = {
            "name": "v1",
            "sources": [{"source_path": "s.mp4", "duration_sec": 5.0}],
            "overlays": {"logo_path": str(self.dir / "logo.png"),
                         "logo_position": "top-right", "logo_scale": 1.0},
        }
        migrated = project_from_dict(data)
        out1 = render_image_overlays(frame(32, 64, 0), migrated.overlays.images, 0.0)
        # top-right + width 0.2 → rect (0.8, 0, 0.2): esquina superior derecha.
        self.assertTrue(near(out1[4, 52], (0, 0, 255)))
        self.assertTrue(near(out1[:, :40], (0, 0, 0)))
        # Segunda vuelta (save → load) produce píxeles idénticos (SC-E26).
        from videoomatic.persistence import project_to_dict

        again = project_from_dict(project_to_dict(migrated))
        out2 = render_image_overlays(frame(32, 64, 0), again.overlays.images, 0.0)
        self.assertTrue(np.array_equal(out1, out2))

    def test_bottom_anchor_uses_real_square_png_height(self):
        data = {
            "name": "v1",
            "sources": [{"source_path": "s.mp4", "duration_sec": 5.0}],
            "overlays": {"logo_path": str(self.dir / "logo.png"),
                         "logo_position": "bottom-right", "logo_scale": 1.0},
        }
        migrated = project_from_dict(data)
        out = render_image_overlays(frame(32, 64, 0), migrated.overlays.images, 0.0)
        ys, xs = np.where(out[..., 2] > 0)
        self.assertEqual((int(xs.min()), int(xs.max())), (51, 63))
        self.assertEqual((int(ys.min()), int(ys.max())), (19, 31))

    def test_center_anchor_uses_real_wide_png_height(self):
        make_png(self.dir / "wide.png", rgb=(255, 0, 0), size=(8, 4))
        data = {
            "name": "v1",
            "sources": [{"source_path": "s.mp4", "duration_sec": 5.0}],
            "overlays": {"logo_path": str(self.dir / "wide.png"),
                         "logo_position": "center", "logo_scale": 1.0},
        }
        migrated = project_from_dict(data)
        out = render_image_overlays(frame(32, 64, 0), migrated.overlays.images, 0.0)
        ys, xs = np.where(out[..., 2] > 0)
        self.assertEqual((int(xs.min()), int(xs.max())), (26, 38))
        self.assertEqual((int(ys.min()), int(ys.max())), (13, 18))


if __name__ == "__main__":
    unittest.main()
