"""Aspect-ratio math: contain/cover fitting and reframing boxes.

Pure stdlib math (no numpy) so it is trivially testable. Reframing strategy
from the discovery doc: 9:16 output is a center-crop of the 16:9 master
(1920×1080 → 607×1080 → scaled to 1080×1920).
"""

from __future__ import annotations

ANCHORS = ("top-left", "top-center", "top-right",
           "bottom-left", "bottom-center", "bottom-right", "center")


def anchor_to_rect(position: str, width: float, height: float | None = None
                   ) -> tuple[float, float]:
    """Normalized (x, y) top-left rect for `width` placed at a frame anchor.

    `height` defaults to `width` (square) — the legacy migration uses this
    because the PNG aspect is unknown at load time (ADR-0006 §2). At render
    time the actual aspect replaces it with the same (x, y) origin.
    """
    if position not in ANCHORS:
        raise ValueError(f"invalid anchor {position!r}; expected one of {ANCHORS}")
    h = width if height is None else height
    if position == "top-left":
        return (0.0, 0.0)
    if position == "top-center":
        return ((1.0 - width) / 2.0, 0.0)
    if position == "top-right":
        return (1.0 - width, 0.0)
    if position == "center":
        return ((1.0 - width) / 2.0, (1.0 - h) / 2.0)
    if position == "bottom-left":
        return (0.0, 1.0 - h)
    if position == "bottom-center":
        return ((1.0 - width) / 2.0, 1.0 - h)
    # bottom-right
    return (1.0 - width, 1.0 - h)


def rect_to_anchor(x: float, y: float, width: float, height: float | None = None
                   ) -> str:
    """Nearest anchor for a normalized rect — legacy `logo_position` rewrite.

    Inverse of `anchor_to_rect` (ties broken by ANCHORS order); used on save so
    old consumers of `logo_*` keep a meaningful position.
    """
    h = width if height is None else height
    best, best_dist = ANCHORS[0], float("inf")
    for position in ANCHORS:
        ax, ay = anchor_to_rect(position, width, h)
        dist = abs(ax - x) + abs(ay - y)
        if dist < best_dist:
            best, best_dist = position, dist
    return best


def aspect(width: int, height: int) -> float:
    return width / height


def contain_scale(src_w: int, src_h: int, dst_w: int, dst_h: int) -> tuple[float, int, int]:
    """Scale src to fit *inside* dst (contain).

    Returns (scale, offset_x, offset_y) where offset centers the scaled image;
    pillarbox/letterbox bars are the uncovered area.
    """
    scale = min(dst_w / src_w, dst_h / src_h)
    out_w = src_w * scale
    out_h = src_h * scale
    return scale, int((dst_w - out_w) / 2), int((dst_h - out_h) / 2)


def cover_crop_box(src_w: int, src_h: int, target_aspect: float) -> tuple[int, int, int, int]:
    """Smallest center-anchored crop of src that has `target_aspect`.

    Returns (x, y, w, h) in source pixel coordinates.
    """
    if src_w <= 0 or src_h <= 0 or target_aspect <= 0:
        raise ValueError("cover_crop_box requires positive dimensions/aspect")
    src_aspect = aspect(src_w, src_h)
    if src_aspect > target_aspect:
        # source is wider than target → crop the width
        crop_w = src_h * target_aspect
        return (int((src_w - crop_w) / 2), 0, int(crop_w), src_h)
    # source is taller than target → crop the height
    crop_h = src_w / target_aspect
    return (0, int((src_h - crop_h) / 2), src_w, int(crop_h))


def center_crop_box(src_w: int, src_h: int, dst_w: int, dst_h: int) -> tuple[int, int, int, int]:
    """Cover-crop src to the exact destination aspect ratio, center anchored."""
    return cover_crop_box(src_w, src_h, aspect(dst_w, dst_h))


def short_crop_from_16_9(src_w: int = 1920, src_h: int = 1080,
                         short_w: int = 1080, short_h: int = 1920) -> tuple[int, int, int, int]:
    """Convenience: the 9:16 crop box for a 16:9 master (default 607×1080)."""
    return center_crop_box(src_w, src_h, short_w, short_h)
