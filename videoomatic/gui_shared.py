"""Shared GUI constants and pure helpers (T068 split of gui_impl).

Kept dependency-free of Qt so the widget/preview/worker modules can reuse
them without importing the whole monolith (no circular imports).
"""
from __future__ import annotations

from pathlib import Path

from .models import (
    OverlayConfig,
    Project,
    TransitionConfig,
    VoiceOverConfig,
)

DEFAULT_PROFILE = "youtube"
PX_PER_SEC = 60.0          # timeline horizontal scale
_RULER_H = 26
_LANE_H = 64

MVP_TRANSITIONS = ("cut", "crossfade", "fade-to-black", "wipe")  # slide P002-deferred
DEFAULT_SHOT_SEC = 5.0    # ADR-0007 default shot duration (never the whole file)
CACHE_DIR = Path.home() / ".video-o-matic" / "analysis-cache"
DEBOUNCE_MS = 350         # form-change → plan refresh debounce
PLAYBACK_TICK_MS = 33     # preview transport playhead cadence (≈30 Hz)
PREVIEW_SCALE = 0.5       # T050: preview decodes/composes at half resolution


def new_project() -> Project:
    return Project(
        name="untitled",
        sources=(),
        transition=TransitionConfig(kind="crossfade", duration_sec=20.0),
        overlays=OverlayConfig(),
        voice_over=VoiceOverConfig(),
    )


def shot_duration(media_duration: float | None) -> float:
    """ADR-0007 (historical): a shot is at most the 5 s default."""
    if media_duration is None or media_duration <= 0:
        return DEFAULT_SHOT_SEC
    return min(DEFAULT_SHOT_SEC, media_duration)


def initial_clip_duration(media_duration: float | None) -> float:
    """Default clip length when adding a video (T051, product change).

    The editor defaults to the FULL source duration — the user asked for the
    whole video, not a 5s sample (ADR-0007's cap is replaced by the per-clip
    duration control). Unprobeable sources keep the 5s default.
    """
    if media_duration is None or media_duration <= 0:
        return DEFAULT_SHOT_SEC
    return float(media_duration)


def effective_fps(project, fallback: int = 30) -> int:
    """T056: the output cadence follows the source fps when consistent.

    A 24fps source rendered into a 30fps container gets a 3:2 pulldown with
    irregular hold times — perceived as micro-freezes. When every source
    shares one frame rate, plan/render/preview use it so each frame is held
    uniformly (absolute smoothness); mixed or unknown sources fall back to the
    profile cadence.
    """
    from .trimmer import probe  # lazy: AGENTS.md import rule

    rates = set()
    for clip in getattr(project, "sources", ()) or ():
        info = probe(clip.source_path)
        if info is not None and info.fps > 0:
            rates.add(round(info.fps))
    if len(rates) == 1:
        return int(rates.pop())
    return int(fallback)
