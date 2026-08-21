"""Aspect-ratio math: contain/cover fitting and reframing boxes.

Pure stdlib math (no numpy) so it is trivially testable. Reframing strategy
from the discovery doc: 9:16 output is a center-crop of the 16:9 master
(1920×1080 → 607×1080 → scaled to 1080×1920).
"""

from __future__ import annotations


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
