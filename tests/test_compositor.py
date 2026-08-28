"""T069: shared multilayer compositor — model, pixel parity, geometry parity."""

import os
import tempfile
import unittest

import numpy as np

from videoomatic.compositor import (
    Layer,
    build_layers,
    compose_overlays,
    overlay_geometries,
)
from videoomatic.models import (
    ImageOverlay,
    OverlayConfig,
    Project,
    TransitionConfig,
    VoiceOverConfig,
)
from videoomatic.overlays import image_rect, text_rect


def _make_png(path: str, w: int = 40, h: int = 20, color=(255, 0, 0, 255)):
    from PIL import Image
    Image.fromarray(
        np.zeros((h, w, 4), dtype=np.uint8) + np.array(color, dtype=np.uint8)
    ).save(path, "PNG")


def _project_with_overlays(text=None, images=()):
    cfg = OverlayConfig(text=text, text_font_size=48,
                        text_anchor="center", text_x=0.5, text_y=0.5,
                        text_duration_sec=2.0 if text is not None else None,
                        images=tuple(images))
    return Project(name="p", sources=(), transition=TransitionConfig(),
                   overlays=cfg, voice_over=VoiceOverConfig())


class TestLayerModel(unittest.TestCase):
    def test_active_at_unbounded(self):
        lyr = Layer(kind="text", z_order=1)
        self.assertTrue(lyr.active_at(-10))
        self.assertTrue(lyr.active_at(1e9))

    def test_active_at_window(self):
        lyr = Layer(kind="image", z_order=1, start_sec=1.0, end_sec=3.0)
        self.assertFalse(lyr.active_at(0.9))
        self.assertTrue(lyr.active_at(1.0))
        self.assertTrue(lyr.active_at(2.9))
        self.assertFalse(lyr.active_at(3.0))

    def test_build_layers_text_and_images(self):
        img = ImageOverlay(path="x.png", x=0.1, y=0.1, width=0.2, z_order=5)
        proj = _project_with_overlays(text="Hi", images=[img])
        layers = build_layers(proj)
        kinds = [l.kind for l in layers]
        self.assertEqual(kinds, ["text", "image"])
        # image carries the source model for pixel geometry
        self.assertIs(layers[1].source, img)


class TestPixelParity(unittest.TestCase):
    def setUp(self):
        self.frame = (np.ones((40, 80, 3), dtype=np.uint8) * 30)

    def _overlay(self, tmp):
        _make_png(os.path.join(tmp, "o.png"), 40, 20)
        return ImageOverlay(path=os.path.join(tmp, "o.png"),
                            x=0.1, y=0.1, width=0.25, z_order=5)

    def test_compose_applies_image_overlay(self):
        with tempfile.TemporaryDirectory() as tmp:
            ov = self._overlay(tmp)
            proj = _project_with_overlays(images=[ov])
            out = compose_overlays(self.frame, proj, 1.0)
            self.assertEqual(out.shape, self.frame.shape)
            # overlay PNG is red RGB → blue BGR channel, blended over gray frame
            self.assertTrue(np.any(out[:, :, 2] > 100))

    def test_compose_skips_out_of_window_overlay(self):
        with tempfile.TemporaryDirectory() as tmp:
            ov = self._overlay(tmp)
            ov = ImageOverlay(path=ov.path, x=0.1, y=0.1, width=0.25,
                              z_order=5, start_sec=2.0, end_sec=3.0)
            proj = _project_with_overlays(images=[ov])
            out = compose_overlays(self.frame, proj, 1.0)  # t=1.0 → inactive
            self.assertTrue(np.array_equal(out, self.frame))

    def test_compose_applies_text(self):
        proj = _project_with_overlays(text="Title")
        out = compose_overlays(self.frame, proj, 1.0)
        self.assertEqual(out.shape, self.frame.shape)
        # text draws white pixels somewhere on the frame
        self.assertTrue(np.any(out > 200))


class TestGeometryParity(unittest.TestCase):
    def test_image_rect_aspect_kept_and_in_frame(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "o.png")
            _make_png(path, 40, 20)
            ov = ImageOverlay(path=path, x=0.1, y=0.1, width=0.25)
            px, py, pw, ph = image_rect(ov, (80, 40))
            self.assertEqual(pw, 20)                 # 0.25 * 80
            self.assertEqual(ph, 10)                 # aspect kept (40:20 == 20:10)
            self.assertEqual(px, 8)                  # 0.1 * 80
            self.assertEqual(py, 4)                  # 0.1 * 40

    def test_text_rect_free_centered(self):
        x, y, w, h = text_rect("Hi", (80, 40), 48, position=None,
                               anchor="center", x=0.5, y=0.5)
        self.assertGreater(w, 0)
        self.assertGreater(h, 0)
        # centered anchor → box center near frame center (40, 20)
        self.assertTrue(abs((x + w / 2) - 40) <= 2)
        self.assertTrue(abs((y + h / 2) - 20) <= 2)

    def test_overlay_geometries_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "o.png")
            _make_png(path, 40, 20)
            ov = ImageOverlay(path=path,
                              x=0.1, y=0.1, width=0.25,
                              start_sec=2.0, end_sec=3.0)
            proj = _project_with_overlays(images=[ov])
            self.assertEqual(overlay_geometries(proj, 1.0, (80, 40)), [])
            g = overlay_geometries(proj, 2.5, (80, 40))
            self.assertEqual(len(g), 1)
            self.assertEqual(g[0]["kind"], "image")
            self.assertEqual(g[0]["rect"], (8, 4, 20, 10))

    def test_scaled_geometry_parity(self):
        """Geometry is resolution-independent: full-res rect * scale == scaled rect."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "o.png")
            _make_png(path, 40, 20)
            ov = ImageOverlay(path=path, x=0.1, y=0.2, width=0.25)
            full = image_rect(ov, (80, 40))
            scale = 0.5
            scaled = image_rect(ov, (int(80 * scale), int(40 * scale)))
            for a, b in zip(full, scaled):
                self.assertAlmostEqual(a * scale, b, delta=1)


class TestGlobalZOrder(unittest.TestCase):
    """PR #44 P1: one global z-order across text + image (and future video)."""

    def setUp(self):
        self.frame = np.ones((40, 80, 3), dtype=np.uint8) * 30

    def _project(self, tmp, image_z):
        path = os.path.join(tmp, "o.png")
        _make_png(path, 40, 20)            # red RGB -> blue BGR
        img = ImageOverlay(path=path, x=0.0, y=0.0, width=1.0, opacity=1.0,
                           z_order=image_z)
        cfg = OverlayConfig(text="Title", text_font_size=48,
                           text_anchor="center", text_x=0.5, text_y=0.5,
                           text_duration_sec=None, images=(img,))
        return Project(name="p", sources=(), transition=TransitionConfig(),
                      overlays=cfg, voice_over=VoiceOverConfig())

    def test_text_draws_above_lower_z_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            # text layer defaults to z_order=1000 > 5 -> text on top
            out = compose_overlays(self.frame, self._project(tmp, 5), 1.0)
            # text glyphs are white (all channels high) and drawn last
            self.assertTrue(np.any(np.all(out > 200, axis=2)))

    def test_image_draws_above_higher_z_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            # image z=2000 > text's 1000 -> image covers text entirely
            out = compose_overlays(self.frame, self._project(tmp, 2000), 1.0)
            # red PNG is blue in BGR ([0,0,255]); white text needs all 3 high
            self.assertFalse(np.any(np.all(out > 200, axis=2)))
            self.assertTrue(np.any(out[:, :, 2] > 100))  # red PNG -> blue BGR


if __name__ == "__main__":
    unittest.main()
