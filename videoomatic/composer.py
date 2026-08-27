"""Frame-by-frame clip sequencing + transitions (Phase C, T010/T012).

The Director iterates clips in order (sequential timeline: total = Σ durations);
during a transition window **centered on the cut** `[C − td/2, C + td/2]` it
blends the outgoing and incoming frames (ADR-0001 Pattern A — preview and
render share this code).

MVP gate (ADR-0007): `cut`, `crossfade` (superposición) and the global fade
gain (`apply_fade`, SC-E14) implemented; `compose()` is the pure pixel path
shared by preview and render.

P002 (T011): `fade_to_black` and `wipe` (directional, honors `wipe_direction`)
are implemented; `slide` stays registered in `TRANSITION_KINDS` for config
compatibility but raises `NotImplementedError` (FR-E05 defers it).
"""

from __future__ import annotations

from .models import TRANSITION_KINDS, WIPE_DIRECTIONS

__all__ = ["TRANSITION_KINDS", "blend", "compose", "apply_fade",
           "cut", "crossfade", "fade_to_black", "wipe", "slide"]

# Config kind (may contain hyphens) → blend function name.
_KIND_TO_FN = {
    "cut": "cut",
    "crossfade": "crossfade",
    "fade-to-black": "fade_to_black",
    "wipe": "wipe",
    "slide": "slide",
}


def _clamp(p: float) -> float:
    p = float(p)
    return 0.0 if p < 0.0 else (1.0 if p > 1.0 else p)


def cut(outgoing, incoming, progress: float):
    """Hard cut: return the incoming frame regardless of progress."""
    return incoming


def crossfade(outgoing, incoming, progress: float):
    """Superposición: alpha-blend outgoing/incoming by `progress` in [0, 1].

    `p=0` → pure outgoing; `p=1` → pure incoming; `p=0.5` → equal mix.
    """
    import numpy as np  # lazy: AGENTS.md import rule

    p = _clamp(progress)
    return (outgoing.astype(np.float32) * (1.0 - p)
            + incoming.astype(np.float32) * p).astype(np.uint8)


def apply_fade(frame, progress: float):
    """SC-E14: scale a composed frame by a global fade gain in [0, 1].

    `p=0` → black; `p=1` → unchanged. Applied *after* the transition blend
    so the master fades from/to black at the timeline edges.
    """
    import numpy as np  # lazy: AGENTS.md import rule

    p = _clamp(progress)
    return (frame.astype(np.float32) * p).astype(np.uint8)


def compose(segment, outgoing_frame, incoming_frame):
    """Assemble the on-screen frame for a resolved `SegmentState` (T010/T012).

    Pure and **shared by preview and render** (ADR-0001 Pattern A): inside a
    transition window the two source frames go through `blend` driven by
    `segment.blend_progress` (SC-E03); the result is then scaled by the global
    fade gain `segment.fade_progress` (SC-E14). `segment` only needs the
    attributes `blend_kind`, `blend_progress`, `fade`, `fade_progress` and
    `wipe_direction` (optional, wipe only) — no import of renderer types, no
    cycles.
    """
    if segment.blend_kind is not None and segment.blend_progress is not None:
        direction = getattr(segment, "wipe_direction", "left-right")
        frame = blend(segment.blend_kind, outgoing_frame, incoming_frame,
                      segment.blend_progress, direction=direction)
    else:
        frame = incoming_frame
    if segment.fade is not None and segment.fade_progress is not None:
        frame = apply_fade(frame, segment.fade_progress)
    return frame


def fade_to_black(outgoing, incoming, progress: float):
    """Fade to black: outgoing → black during [0, 0.5], black → incoming.

    `p=0` → pure outgoing; `p=0.5` → black; `p=1` → pure incoming. The
    midpoint is a single black frame (FR-E05 "fades").
    """
    import numpy as np  # lazy: AGENTS.md import rule

    p = _clamp(progress)
    out = outgoing.astype(np.float32)
    inc = incoming.astype(np.float32)
    if p <= 0.5:
        # outgoing fading to black (gain 1 → 0)
        gain = 1.0 - (p / 0.5)
        return (out * gain).astype(np.uint8)
    # black fading in the incoming (gain 0 → 1)
    gain = (p - 0.5) / 0.5
    return (inc * gain).astype(np.uint8)


def wipe(outgoing, incoming, progress: float, direction: str = "left-right"):
    """Directional wipe: the incoming sweeps over the outgoing (FR-E05).

    The wipe front position advances with `progress` along `direction`
    (`"left-right"` | `"right-left"` | `"top-bottom"` | `"bottom-top"`).
    Pixels ahead of the front show the incoming; behind show the outgoing —
    no alpha blend (a hard barrido edge).
    """
    import numpy as np  # lazy: AGENTS.md import rule

    if direction not in WIPE_DIRECTIONS:
        raise ValueError(
            f"invalid wipe direction {direction!r}; "
            f"expected one of {WIPE_DIRECTIONS}"
        )
    p = _clamp(progress)
    h, w = outgoing.shape[:2]
    out = outgoing.copy()
    if direction in ("left-right", "right-left"):
        front = int(round(p * w))
        front = max(0, min(w, front))
        if direction == "left-right":
            out[:, :front] = incoming[:, :front]
        else:
            out[:, front:] = incoming[:, front:]
    else:
        front = int(round(p * h))
        front = max(0, min(h, front))
        if direction == "top-bottom":
            out[:front, :] = incoming[:front, :]
        else:
            out[front:, :] = incoming[front:, :]
    return out


def slide(outgoing, incoming, progress: float):
    """Post-MVP (FR-E05): incoming slides in, pushing outgoing out."""
    raise NotImplementedError("P002 — composer.slide (diferido, FR-E05)")


def blend(kind: str, outgoing, incoming, progress: float,
          direction: str = "left-right"):
    """Dispatch a transition blend by kind. `progress` is 0..1 in the window.

    `direction` only applies to `wipe` (P002); other kinds ignore it. Kinds
    registered but not implemented raise `NotImplementedError` (slide).
    """
    if kind not in TRANSITION_KINDS:
        raise ValueError(
            f"invalid transition kind {kind!r}; expected one of {TRANSITION_KINDS}"
        )
    # P2 (T066 review / FR-E29 / ADR-0009): the two frames must share a shape
    # before any pixel op. Raise actionable context here (the composition
    # boundary) so direct `composer.blend`/`composer.compose` calls cannot
    # surface a raw numpy broadcast error.
    if outgoing.shape != incoming.shape:
        raise ValueError(
            f"blend frame shape mismatch for transition {kind!r}: "
            f"{tuple(outgoing.shape)} vs {tuple(incoming.shape)}")
    fn_name = _KIND_TO_FN.get(kind)
    if fn_name is None or fn_name not in globals():
        raise NotImplementedError(f"transition {kind!r} not implemented yet")
    fn = globals()[fn_name]
    if kind == "wipe":
        return fn(outgoing, incoming, progress, direction=direction)
    return fn(outgoing, incoming, progress)
