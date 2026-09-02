"""Deterministic chroma keyer for muted CTA video overlays (T073, ADR-0009 §5).

Pure numpy (lazy, AGENTS.md import rule — no cv2): a per-pixel key-distance
alpha with a softness ramp and spill suppression on the key channel. The
same math runs in preview and render (preview == render, FR-E38).

Not used on musical source clips: chroma here is ONLY the bounded CTA
video-overlay case (ADR-0009).
"""
from __future__ import annotations


def _validate_key(key_rgb) -> tuple[int, int, int]:
    if not (isinstance(key_rgb, (tuple, list)) and len(key_rgb) == 3
            and all(isinstance(c, int) and 0 <= c <= 255 for c in key_rgb)):
        raise ValueError(f"key color must be an (R,G,B) int triple, "
                         f"got {key_rgb!r}")
    return tuple(int(c) for c in key_rgb)


def _bgr_to_hsv(bgr_float):
    """BGR float (0..255) → (hue 0..360, saturation 0..1, value 0..1)."""
    import numpy as np

    b, g, r = bgr_float[..., 0], bgr_float[..., 1], bgr_float[..., 2]
    mx = bgr_float.max(axis=2)
    mn = bgr_float.min(axis=2)
    d = mx - mn
    v = mx / 255.0
    s = np.zeros_like(mx)
    np.divide(d, mx, out=s, where=mx > 0)
    h = np.zeros_like(mx)
    np.divide(g - b, d, out=h, where=(d > 0) & (mx == r))
    h = np.where((d > 0) & (mx == r), h % 6.0, h)
    h = np.where((d > 0) & (mx == g), (b - r) / np.where(d > 0, d, 1) + 2.0, h)
    h = np.where((d > 0) & (mx == b), (r - g) / np.where(d > 0, d, 1) + 4.0, h)
    h = h * 60.0 % 360.0
    return h, s, v


def chroma_alpha(frame_bgr, key_rgb, tolerance: float = 0.10,
                 softness: float = 0.0,
                 spill_suppression: float = 0.0):
    """Alpha mask (float32, 0..1) + despilled BGR for one frame.

    `tolerance`/`softness`/`spill_suppression` are normalized 0..1 (the
    contract on `VideoTimelineItem`). Keying works on **hue + saturation**
    (luma-independent): a limited-range encoded green (0,127,0) has the
    same hue/saturation as the key color (0,255,0) and keys away
    identically — preview and render behave the same for typical yuv420p
    CTAs. Distance is ``max(hue_deviation/180°, saturation_deviation)``:
    pixels within `tolerance − softness` are fully transparent, beyond
    `tolerance` fully opaque, with a linear ramp between. Low-saturation
    (gray) pixels never match a saturated key, so grays stay opaque.
    Spill suppression pulls the key channel down toward its non-key
    channels (removes the fringe on edges).
    Returns ``(alpha, despilled_bgr)``.
    """
    import numpy as np

    key_rgb = _validate_key(key_rgb)
    for name, value in (("tolerance", tolerance), ("softness", softness),
                        ("spill_suppression", spill_suppression)):
        if not np.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ValueError(f"{name} must be within [0,1], got {value!r}")

    bgr = np.asarray(frame_bgr, dtype=np.float32)
    h, s, _v = _bgr_to_hsv(bgr)
    kr, kg, kb = key_rgb
    key_h, key_s, _kv = _bgr_to_hsv(
        np.array([[[kb, kg, kr]]], dtype=np.float32))
    hue_dev = np.abs(h - float(key_h[0, 0]))
    hue_dev = np.minimum(hue_dev, 360.0 - hue_dev) / 180.0
    sat_dev = np.abs(s - float(key_s[0, 0]))
    dist = np.maximum(hue_dev, sat_dev)
    tol = float(tolerance)
    soft = min(float(softness), tol)
    low = max(0.0, tol - soft)
    alpha = np.clip((dist - low) / max(tol - low, 1e-6), 0.0, 1.0)

    if spill_suppression > 0:
        # the dominant channel of the KEY color is the one to despill
        if kg >= max(kr, kb):
            spill_chan, others = 1, (0, 2)          # green (BGR idx 1)
        elif kr >= max(kg, kb):
            spill_chan, others = 2, (0, 1)          # red
        else:
            spill_chan, others = 0, (1, 2)          # blue
        other_max = np.maximum(bgr[:, :, others[0]], bgr[:, :, others[1]])
        excess = bgr[:, :, spill_chan] - other_max
        spill = np.clip(excess * float(spill_suppression), 0.0, None)
        bgr[:, :, spill_chan] -= spill

    return alpha, bgr.astype("uint8")


def composite_video_layer(frame_bgr, video_frame_bgr, rect, key_rgb,
                          tolerance: float, softness: float,
                          spill_suppression: float,
                          opacity: float) -> "object":
    """Alpha-composite a keyed CTA frame onto `rect` (x, y, w, h).

    The overlay frame is resized (nearest — no cv2) to the target rect,
    keyed, and blended with `opacity`. `frame_bgr` is never mutated.
    """
    import numpy as np

    x, y, w, h = (int(v) for v in rect)
    if w <= 0 or h <= 0 or x >= frame_bgr.shape[1] or y >= frame_bgr.shape[0]:
        return frame_bgr
    src_h, src_w = video_frame_bgr.shape[:2]
    if src_w <= 0 or src_h <= 0:
        return frame_bgr
    ys = (np.linspace(0, src_h - 1, h).round().astype(int))
    xs = (np.linspace(0, src_w - 1, w).round().astype(int))
    resized = video_frame_bgr[ys[:, None], xs[None, :]]
    alpha, despilled = chroma_alpha(resized, key_rgb, tolerance, softness,
                                    spill_suppression)
    x0 = max(0, x)
    y0 = max(0, y)
    x1 = min(frame_bgr.shape[1], x + w)
    y1 = min(frame_bgr.shape[0], y + h)
    aw = x1 - x0
    ah = y1 - y0
    if aw <= 0 or ah <= 0:
        return frame_bgr
    a = alpha[:ah, :aw, None] * float(opacity)
    region = frame_bgr[y0:y1, x0:x1].astype(np.float32)
    blended = despilled[:ah, :aw] * a + region * (1.0 - a)
    out = frame_bgr.copy()
    out[y0:y1, x0:x1] = blended.astype(np.uint8)
    return out
