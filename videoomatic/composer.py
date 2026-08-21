"""Frame-by-frame clip sequencing + transitions (Phase 3).

The Director iterates clips in order; during a transition window it blends the
outgoing and incoming frames. Supported kinds: cut, crossfade, fade-to-black,
wipe, slide. BPM alignment: when the project has `sync_to_bpm`, the composer
suggests cut times snapped to `BeatInfo` (see renderer.plan).
"""

from __future__ import annotations

from .models import TRANSITION_KINDS

__all__ = ["TRANSITION_KINDS", "blend", "cut", "crossfade", "fade_to_black", "wipe", "slide"]


def cut(outgoing, incoming, progress: float):
    """Hard cut: return the incoming frame regardless of progress."""
    return incoming


def crossfade(outgoing, incoming, progress: float):
    """Phase 3: alpha-blend outgoing/incoming by `progress` in [0, 1]."""
    raise NotImplementedError("Phase 3 — composer.crossfade")


def fade_to_black(outgoing, incoming, progress: float):
    """Phase 3: fade outgoing to black, then incoming from black."""
    raise NotImplementedError("Phase 3 — composer.fade_to_black")


def wipe(outgoing, incoming, progress: float):
    """Phase 3: directional wipe (incoming sweeps over outgoing)."""
    raise NotImplementedError("Phase 3 — composer.wipe")


def slide(outgoing, incoming, progress: float):
    """Phase 3: incoming slides in, pushing outgoing out."""
    raise NotImplementedError("Phase 3 — composer.slide")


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
