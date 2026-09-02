"""Extensible multilayer compositor shared by the Director (T069/T073, ADR-0009).

The legacy path composed text + image overlays in `overlays.render_overlay_frame`
with the timing/z-order logic scattered across that module. This module lifts the
overlay set into an explicit ``Layer`` model with time activation, z-order and
geometry, and is the single composition entry point for ``Director.preview_frame``
and the render loop (ADR-0001 Pattern A — preview == render).

Phase J (T070/T073): layers come from the editable `Timeline` items — text,
image and muted chroma-keyed video CTAs share one global z-order (FR-E31/E38).
Geometry is intentionally exposed separately (``overlay_geometries``) so the GUI
chrome and hit-testing consume the *exact* rects the renderer draws — no second,
drifting implementation (FR-E29 / SC-E29).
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
    stacks by ``z_order`` (higher on top). The payload fields cover text,
    image and (T073) muted chroma video-CTA layers.
    """

    kind: str                       # "text" | "image" | "video"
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
    # video (CTA) payload — T073: chroma keyed, muted, play-once
    video: object | None = field(default=None, compare=False)

    def active_at(self, time_sec: float) -> bool:
        if self.start_sec is not None and time_sec < self.start_sec:
            return False
        if self.end_sec is not None and time_sec >= self.end_sec:
            return False
        return True


def build_layers(project: Project, timeline=None) -> list[Layer]:
    """Project overlays → ordered ``Layer`` list (text / image / video).

    Phase J (``timeline`` present): layers come from the editable Timeline
    items — the single global z-order model (FR-E31/E38); legacy projects
    keep the proven OverlayConfig path with the historical text z-order.
    The legacy migration sets text z=1000, so both paths render identical
    pixels (SC-E29).
    """
    from .timeline import ImageTimelineItem, TextTimelineItem, VideoTimelineItem

    layers: list[Layer] = []
    if timeline is not None:
        for it in timeline.items:
            if isinstance(it, TextTimelineItem):
                layers.append(Layer(
                    kind="text", z_order=it.z_order,
                    start_sec=it.start_sec, end_sec=it.end_sec,
                    text=it.text, color=it.text_color,
                    font_size=it.text_font_size, text_position=None,
                    text_anchor=it.text_anchor, text_x=it.text_x,
                    text_y=it.text_y))
            elif isinstance(it, ImageTimelineItem):
                layers.append(Layer(
                    kind="image", z_order=it.z_order,
                    start_sec=it.start_sec, end_sec=it.end_sec,
                    source=ImageOverlay(
                        path=it.path, x=it.x, y=it.y, width=it.width,
                        opacity=it.opacity,
                        start_sec=None if it.unbounded else it.start_sec,
                        end_sec=None if it.unbounded else it.end_sec,
                        z_order=it.z_order,
                        legacy_anchor=it.legacy_anchor)))
            elif isinstance(it, VideoTimelineItem):
                layers.append(Layer(
                    kind="video", z_order=it.z_order,
                    start_sec=it.start_sec, end_sec=it.end_sec,
                    video=it))
        return layers
    cfg: OverlayConfig = project.overlays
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


def _video_rect(item, frame_size) -> tuple[int, int, int, int] | None:
    """Pixel rect of a video item; the CTA keeps its SOURCE aspect."""
    from .trimmer import probe

    w, h = frame_size
    pw = int(round(item.width * w))
    if pw < 1:
        return None
    info = probe(item.path)
    src_w, src_h = (info.width, info.height) if info else (16, 9)
    if not src_h or not src_w:
        src_w, src_h = 16, 9
    ph = max(1, int(round(pw * src_h / src_w)))
    px = int(round(item.x * w))
    py = int(round(item.y * h))
    return (px, py, pw, ph)


def compose_overlays(frame, project: Project, time_sec: float, *,
                     total_sec: float | None = None,
                     font_scale: float = 1.0,
                     video_frames: dict | None = None):
    """Composite the project's overlay layers onto ``frame`` (BGR uint8).

    Pixel-equivalent to the legacy ``overlays.render_overlay_frame`` (it drives
    the same low-level ``overlays`` primitives) but ordered and gated through the
    ``Layer`` model so layers can be added/edited without special-casing the
    Director. ``font_scale`` (T050) scales the text font by the preview factor
    so a small preview canvas stays WYSIWYG with the full-res render.
    ``video_frames`` (T073) carries pre-decoded CTA frames keyed by item id —
    the Director decodes them through its bounded decoder (muted, play-once).
    """
    from .overlays import _composite_image, composite_text_layer, render_text_layer

    out = frame.copy()  # never mutate the caller's frame (SC-E25 / T033)
    # FR-E38/T069: every active layer — text, image, video — is ordered
    # by a single global z_order and composited in that order, so the stacking
    # contract holds across types (an image with z > text draws above it).
    timeline = getattr(project, "timeline", None)
    for lyr in sorted(
            (l for l in build_layers(project, timeline)
             if l.active_at(time_sec)),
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
        elif lyr.kind == "video" and lyr.video is not None:
            from .chroma import composite_video_layer

            video_frame = (video_frames or {}).get(lyr.video.id)
            if video_frame is None:
                continue    # bounded decode fallback: CTA is best-effort
            rect = _video_rect(lyr.video, (out.shape[1], out.shape[0]))
            if rect is None:
                continue
            out = composite_video_layer(
                out, video_frame, rect, lyr.video.chroma_color,
                lyr.video.chroma_tolerance, lyr.video.softness,
                lyr.video.spill_suppression, lyr.video.opacity)
    return out


def overlay_geometries(project: Project, time_sec: float,
                       frame_size: tuple[int, int],
                       font_scale: float = 1.0) -> list[dict]:
    """Active layer pixel rects on a ``frame_size`` (w, h) frame.

    Returns ``[{"kind", "id", "index", "rect": (x, y, w, h)}]`` for every layer
    that is on at ``time_sec``. The GUI consumes this (via the shared
    ``overlays`` rect primitives) so chrome/hit-testing matches the rendered
    frame exactly (FR-E38).
    """
    from .overlays import image_rect, text_rect

    w, h = frame_size
    out: list[dict] = []
    timeline = getattr(project, "timeline", None)
    for idx, lyr in enumerate(build_layers(project, timeline)):
        if not lyr.active_at(time_sec):
            continue
        if lyr.kind == "text":
            fs = max(1, int(round(lyr.font_size * font_scale)))
            rect = text_rect(
                lyr.text, (w, h), fs, position=lyr.text_position,
                anchor=lyr.text_anchor, x=lyr.text_x, y=lyr.text_y)
            out.append({"kind": "text", "id": None, "index": -1,
                        "z": lyr.z_order, "rect": rect})
        elif lyr.kind == "image" and lyr.source is not None:
            rect = image_rect(lyr.source, (w, h))
            if rect is None:
                continue
            out.append({"kind": "image", "id": None, "index": idx,
                        "z": lyr.z_order, "rect": rect})
        elif lyr.kind == "video" and lyr.video is not None:
            rect = _video_rect(lyr.video, (w, h))
            if rect is None:
                continue
            out.append({"kind": "video", "id": lyr.video.id,
                        "index": idx, "z": lyr.z_order, "rect": rect})
    return out
