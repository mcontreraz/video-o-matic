"""Extensible multilayer compositor shared by the Director (T069 / ADR-0009).

The legacy path composed text + image overlays in `overlays.render_overlay_frame`
with the timing/z-order logic scattered across that module. This module lifts the
overlay set into an explicit ``Layer`` model with time activation, z-order and
geometry, and is the single composition entry point for ``Director.preview_frame``
and the render loop (ADR-0001 Pattern A — preview == render).

Geometry is intentionally exposed separately (``overlay_geometries`` / the
``overlays.image_rect`` / ``overlays.text_rect`` primitives) so the GUI chrome and
hit-testing consume the *exact* rects the renderer draws — no second, drifting
implementation (FR-E29 / SC-E29).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import ImageOverlay, OverlayConfig, Project

__all__ = [
    "Layer",
    "build_layers",
    "compose_overlays",
    "overlay_geometries",
]


@dataclass(frozen=True)
class Layer:
    """One composable layer on the master frame.

    A layer is active during ``[start_sec, end_sec)`` (``None`` = unbounded) and
    stacks by ``z_order`` (higher on top). The payload fields cover the layers
    shipped today (text, image); the model is open for ``VideoOverlay`` CTA
    layers in T073 without touching the composition caller.
    """

    kind: str                       # "text" | "image" (extensible)
    z_order: int
    start_sec: float | None = None
    end_sec: float | None = None
    # text payload
    text: str | None = None
    color: str = "#FFFFFF"
    font_size: int = 48
    text_position: str | None = "bottom-center"
    text_anchor: str = "center"
    text_x: float = 0.5
    text_y: float = 0.5
    # image payload
    source: ImageOverlay | None = field(default=None, compare=False)

    def active_at(self, time_sec: float) -> bool:
        if self.start_sec is not None and time_sec < self.start_sec:
            return False
        if self.end_sec is not None and time_sec >= self.end_sec:
            return False
        return True


def build_layers(project: Project) -> list[Layer]:
    """Project overlays → ordered ``Layer`` list (text + images).

    Text becomes a single high z-order layer gated by ``text_duration_sec``;
    each ``ImageOverlay`` becomes a layer carrying its own activation window.
    """
    cfg: OverlayConfig = project.overlays
    layers: list[Layer] = []
    if cfg.text is not None:
        layers.append(Layer(
            kind="text", z_order=1000,
            start_sec=None, end_sec=cfg.text_duration_sec,
            text=cfg.text, color=cfg.text_color,
            font_size=cfg.text_font_size, text_position=cfg.text_position,
            text_anchor=cfg.text_anchor, text_x=cfg.text_x, text_y=cfg.text_y))
    for img in cfg.images:
        layers.append(Layer(
            kind="image", z_order=img.z_order,
            start_sec=img.start_sec, end_sec=img.end_sec,
            source=img))
    return layers


def compose_overlays(frame, project: Project, time_sec: float, *,
                     total_sec: float | None = None,
                     font_scale: float = 1.0):
    """Composite the project's overlay layers onto ``frame`` (BGR uint8).

    Pixel-equivalent to the legacy ``overlays.render_overlay_frame`` (it drives
    the same low-level ``overlays`` primitives) but ordered and gated through the
    ``Layer`` model so layers can be added/edited without special-casing the
    Director. ``font_scale`` (T050) scales the text font by the preview factor
    so a small preview canvas stays WYSIWYG with the full-res render.
    """
    from .overlays import (
        _composite_image,
        composite_text_layer,
        render_text_layer,
    )

    out = frame.copy()  # never mutate the caller's frame (SC-E25 / T033)
    # FR-E38/T069: every active layer — text, image, (future) video — is ordered
    # by a single global z_order and composited in that order, so the stacking
    # contract holds across types (an image with z > text draws above it).
    for lyr in sorted(
            (l for l in build_layers(project) if l.active_at(time_sec)),
            key=lambda l: l.z_order):
        if lyr.kind == "text":
            h, w = out.shape[:2]
            fs = max(1, int(round(lyr.font_size * font_scale)))
            layer = render_text_layer(
                lyr.text, frame_size=(w, h), font_size=fs, color=lyr.color,
                position=lyr.text_position, anchor=lyr.text_anchor,
                x=lyr.text_x, y=lyr.text_y)
            out = composite_text_layer(out, layer)
        elif lyr.kind == "image" and lyr.source is not None:
            out = _composite_image(out, lyr.source)
    return out


def overlay_geometries(project: Project, time_sec: float,
                       frame_size: tuple[int, int],
                       font_scale: float = 1.0) -> list[dict]:
    """Active layer pixel rects on a ``frame_size`` (w, h) frame.

    Returns ``[{"kind", "index", "rect": (x, y, w, h)}]`` for every layer that
    is on at ``time_sec``. The GUI consumes this (via the shared ``overlays``
    rect primitives) so chrome/hit-testing matches the rendered frame exactly.
    """
    from .overlays import image_rect, text_rect

    w, h = frame_size
    out: list[dict] = []
    for idx, lyr in enumerate(build_layers(project)):
        if not lyr.active_at(time_sec):
            continue
        if lyr.kind == "text":
            fs = max(1, int(round(lyr.font_size * font_scale)))
            rect = text_rect(
                lyr.text, (w, h), fs, position=lyr.text_position,
                anchor=lyr.text_anchor, x=lyr.text_x, y=lyr.text_y)
            out.append({"kind": "text", "index": -1, "rect": rect})
        elif lyr.source is not None:
            rect = image_rect(lyr.source, (w, h))
            if rect is None:
                continue
            out.append({"kind": "image", "index": idx, "rect": rect})
    return out
