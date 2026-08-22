"""Frame-by-frame clip sequencing + transitions (Phase C, T010/T012).

The Director iterates clips in order (sequential timeline: total = Σ durations);
during a transition window **centered on the cut** `[C − td/2, C + td/2]` it
blends the outgoing and incoming frames (ADR-0001 Pattern A — preview and
render share this code).

MVP gate (ADR-0007): `cut` and `crossfade` (superposición) implemented;
`fade_to_black`, `wipe` and `slide` are post-MVP (P002) and raise
`NotImplementedError` while staying registered for config compatibility.
"""

from __future__ import annotations

from .models import TRANSITION_KINDS

__all__ = ["TRANSITION_KINDS", "blend", "cut", "crossfade", "fade_to_black", "wipe", "slide"]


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
