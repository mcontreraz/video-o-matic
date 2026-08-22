"""Mix planner (Phase E, T022; FR-E16, SC-E10, ADR-0007).

Integrates ADR-0004 `SelectedClipRange` (effective per-clip durations),
adjusts visual cuts to the BGM beat grid when confidence is sufficient, and
falls back to deterministic time-based cuts otherwise — sync is never faked.
Pure and deterministic; the resulting `MixPlan` is persisted so preview and
render reproduce the exact same cuts (FR-E19 determinism).

`snap_timeline` is the single snapping implementation shared with
`Director.plan` (Phase C): BPM snapping may move a cut off its content
boundary, and the deviation is redistributed into effective durations so the
total always equals the sum of the content durations (FR-E04, hallazgo #1).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

from .models import AudioAnalysis, Project, SelectedClipRange

BEAT_SNAP_CONFIDENCE = 0.6   # below this → time-based fallback (SC-E10 gate)


@dataclass(frozen=True)
class MixPlan:
    """Whole-timeline visual plan consumed by preview and render."""

    project_name: str
    cuts: tuple  # tuple[renderer.Cut, ...] — imported lazily to avoid a cycle
    transition_kind: str
    transition_duration_sec: float
    total_duration_sec: float
    sync_source: str          # "bgm-beats" | "time-based"
    confidence: float
    bpm: float | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)


def snap_timeline(durations: Sequence[float],
                  beats: Sequence[float]) -> tuple[list[float], list[bool],
                                                   list[float], list[str]]:
    """Snap sequential cut starts to `beats`, redistributing the deviation.

    Single snapping implementation shared with `Director.plan` (Phase C):

    - The timeline origin is **structural**, not a musical cut — the first
      cut never snaps (moving it would create an initial gap and break
      sum(effective) == total).
    - Cut i's base is the previous *snapped* start + its content duration; it
      snaps to the nearest beat; degenerate backward snaps are clamped to keep
      ordering.
    - Effective duration of each cut = distance to the next snapped start; the
      last cut absorbs the residual — Σ effective == Σ content exactly
      (FR-E04, hallazgo #1). Holds/trims are recorded in `notes`.

    Returns (snapped_starts, snapped_flags, effective_durations, notes).
    """
    notes: list[str] = []
    starts: list[float] = []
    flags: list[bool] = []
    total = sum(durations)
    base = 0.0

    for i, duration in enumerate(durations):
        start = base
        snapped = False
        if i > 0 and beats:
            snapped_time = min(beats, key=lambda b: abs(b - start))
            if abs(snapped_time - start) > 1e-6:
                snapped = True
            start = snapped_time
            if start < starts[-1]:
                # Degenerate: the nearest beat would move the cut backward
                # past the previous cut. Keep the boundary (zero-length cut
                # surfaces) so the timeline stays ordered.
                start = starts[-1]
                notes.append(
                    f"clip {i + 1}: snap clamped to {start:.2f}s "
                    f"(nearest beat {snapped_time:.2f}s would overlap)")
        starts.append(round(start, 4))
        flags.append(snapped)
        if snapped:
            notes.append(f"clip {i + 1}: cut snapped from {base:.2f}s to {start:.2f}s")
        base = start + duration   # content end of this clip

    effective = [starts[i + 1] - starts[i] for i in range(len(starts) - 1)]
    last = total - starts[-1]
    if last < 0:
        notes.append(
            f"clip {len(starts)}: duration clamped to 0 "
            f"(snap pushed start past the total)")
        last = 0.0
    effective.append(last)
    return starts, flags, [round(d, 4) for d in effective], notes


def effective_durations(project: Project,
                        ranges: Sequence[SelectedClipRange] | None = None
                        ) -> list[float]:
    """Per-clip timeline durations: ADR-0004 range when present, else clip."""
    by_index = {r.clip_index: r for r in (ranges or ())}
    durations = []
    for i, clip in enumerate(project.sources):
        chosen = by_index.get(i)
        durations.append(chosen.duration_sec if chosen is not None
                         else clip.duration_sec)
    return durations


def plan_mix(project: Project, analysis: AudioAnalysis | None = None,
             ranges: Sequence[SelectedClipRange] | None = None,
             *, sync_to_bpm: bool | None = None) -> MixPlan:
    """Plan the whole-mix visual cuts (T022, FR-E16/SC-E10).

    - `sync_to_bpm` defaults to `project.sync_to_bpm`.
    - With BGM beats **and** `tempo_confidence >= BEAT_SNAP_CONFIDENCE`, cuts
      snap to the beat grid (within a frame, SC-E10).
    - Otherwise the cuts stay deterministic time-based and `sync_source` is
      `"time-based"` — sync is never declared when confidence is low (SC-E10
      scenario 2 / ADR-0007: "Use BGM beats; low confidence → deterministic").
    """
    from .renderer import Cut  # lazy: avoids a renderer ⇄ mix_planner import cycle

    sync = project.sync_to_bpm if sync_to_bpm is None else sync_to_bpm
    durations = effective_durations(project, ranges)

    beats: tuple[float, ...] = ()
    confidence = 0.0
    bpm = None
    sync_source = "time-based"
    notes: list[str] = []
    if (sync and analysis is not None
            and analysis.tempo_confidence >= BEAT_SNAP_CONFIDENCE
            and len(analysis.beats_sec) >= 2):
        beats = analysis.beats_sec
        confidence = analysis.tempo_confidence
        bpm = analysis.bpm
        sync_source = "bgm-beats"
    elif sync and analysis is not None:
        notes.append(
            f"BGM confidence {analysis.tempo_confidence:.2f} < "
            f"{BEAT_SNAP_CONFIDENCE} — time-based cuts, no fake sync")

    starts, flags, effective, snap_notes = snap_timeline(durations, beats)
    notes.extend(snap_notes)
    cuts = tuple(
        Cut(index=i, start_sec=starts[i], duration_sec=effective[i],
            snapped=flags[i])
        for i in range(len(starts))
    )

    return MixPlan(
        project_name=project.name,
        cuts=cuts,
        transition_kind=project.transition.kind,
        transition_duration_sec=project.transition.duration_sec,
        total_duration_sec=round(sum(effective), 4),
        sync_source=sync_source,
        confidence=round(confidence, 4),
        bpm=bpm,
        notes=tuple(notes),
    )
