"""Frame-by-frame clip sequencing + transitions (Phase C, T010/T012).

The Director iterates clips in order (sequential timeline: total = Σ durations);
during a transition window **centered on the cut** `[C − td/2, C + td/2]` it
blends the outgoing and incoming frames (ADR-0001 Pattern A — preview and
render share this code).

MVP gate (ADR-0007): `cut`, `crossfade` (superposición) and the global fade
gain (`apply_fade`, SC-E14) implemented; `compose()` is the pure pixel path
shared by preview and render. `fade_to_black`, `wipe` and `slide` are post-MVP
(P002) and raise `NotImplementedError` while staying registered for config
compatibility.
"""

from __future__ import annotations

from .models import TRANSITION_KINDS

__all__ = ["TRANSITION_KINDS", "blend", "compose", "apply_fade",
           "cut", "crossfade", "fade_to_black", "wipe", "slide"]


def cut(outgoing, incoming, progress: float):
    """Hard cut: return the incoming frame regardless of progress."""
    return incoming


def crossfade(outgoing, incoming, progress: float):
    """Superposición: alpha-blend outgoing/incoming by `progress` in [0, 1].

    `p=0` → pure outgoing; `p=1` → pure incoming; `p=0.5` → equal mix.
    """
    import numpy as np  # lazy: AGENTS.md import rule

    p = float(progress)
    p = 0.0 if p < 0.0 else (1.0 if p > 1.0 else p)
    return (outgoing.astype(np.float32) * (1.0 - p)
            + incoming.astype(np.float32) * p).astype(np.uint8)


def apply_fade(frame, progress: float):
    """SC-E14: scale a composed frame by a global fade gain in [0, 1].

    `p=0` → black; `p=1` → unchanged. Applied *after* the transition blend
    so the master fades from/to black at the timeline edges.
    """
    import numpy as np  # lazy: AGENTS.md import rule

    p = float(progress)
    p = 0.0 if p < 0.0 else (1.0 if p > 1.0 else p)
    return (frame.astype(np.float32) * p).astype(np.uint8)


def compose(segment, outgoing_frame, incoming_frame):
    """Assemble the on-screen frame for a resolved `SegmentState` (T010/T012).

    Pure and **shared by preview and render** (ADR-0001 Pattern A): inside a
    transition window the two source frames go through `blend` driven by
    `segment.blend_progress` (SC-E03); the result is then scaled by the global
    fade gain `segment.fade_progress` (SC-E14). `segment` only needs the
    attributes `blend_kind`, `blend_progress`, `fade` and `fade_progress` —
    no import of renderer types, no cycles.
    """
    if segment.blend_kind is not None and segment.blend_progress is not None:
        frame = blend(segment.blend_kind, outgoing_frame, incoming_frame,
                      segment.blend_progress)
    else:
        frame = incoming_frame
    if segment.fade is not None and segment.fade_progress is not None:
        frame = apply_fade(frame, segment.fade_progress)
    return frame


def fade_to_black(outgoing, incoming, progress: float):
    """Post-MVP (P002): fade outgoing to black, then incoming from black."""
    raise NotImplementedError("P002 — composer.fade_to_black (post-MVP)")


def wipe(outgoing, incoming, progress: float):
    """Post-MVP (P002): directional wipe (incoming sweeps over outgoing)."""
    raise NotImplementedError("P002 — composer.wipe (post-MVP)")


def slide(outgoing, incoming, progress: float):
    """Post-MVP (P002): incoming slides in, pushing outgoing out."""
    raise NotImplementedError("P002 — composer.slide (post-MVP)")


def blend(kind: str, outgoing, incoming, progress: float):
    """Dispatch a transition blend by kind. `progress` is 0..1 within the window."""
    if kind not in TRANSITION_KINDS:
        raise ValueError(
            f"invalid transition kind {kind!r}; expected one of {TRANSITION_KINDS}"
        )
    try:
        fn = globals()[kind]
    except KeyError:  # pragma: no cover - guarded by TRANSITION_KINDS
        raise NotImplementedError(f"transition {kind!r} not implemented yet") from None
    return fn(outgoing, incoming, progress)
