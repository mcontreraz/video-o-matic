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
    """Whole-timeline visual plan consumed by preview and render.

    `ranges` carries the full ADR-0004 `SelectedClipRange` objects (start_sec,
    mode, candidate, score, reasons) so preview/render know exactly which
    automatic fragment to trim (FR-E26/SC-E24) — not just the effective
    duration (PR #13 review).
    """

    project_name: str
    cuts: tuple  # tuple[renderer.Cut, ...] — imported lazily to avoid a cycle
    transition_kind: str
    transition_duration_sec: float
    total_duration_sec: float
    sync_source: str          # "bgm-beats" | "time-based"
    confidence: float
    bpm: float | None = None
    ranges: tuple = ()        # tuple[SelectedClipRange, ...] — full selection info
    notes: tuple[str, ...] = field(default_factory=tuple)


def snap_timeline(durations: Sequence[float],
                  beats: Sequence[float], *,
                  min_duration_sec: float = 0.0
                  ) -> tuple[list[float], list[bool], list[float], list[str]]:
    """Snap sequential cut starts to `beats`, redistributing the deviation.

    Single snapping implementation shared with `Director.plan` (Phase C):

    - The timeline origin is **structural**, not a musical cut — the first
      cut never snaps (moving it would create an initial gap and break
      sum(effective) == total).
    - Cut i's base is the previous *snapped* start + its content duration.
      Only beats inside a **feasible window** that reserves a positive duration
      for every remaining cut are candidates. `min_duration_sec` additionally
      keeps every cut longer than the transition window. When the grid does not
      cover that window, the cut falls back to its temporal base, clamped to the
      same feasible interval (PR #13 review: beats exhausted/sparse/far-ahead).
    - Effective duration of each cut = distance to the next snapped start; the
      last cut absorbs the residual — Σ effective == Σ content exactly
      (FR-E04, hallazgo #1). Holds/trims are recorded in `notes`.

    Returns (snapped_starts, snapped_flags, effective_durations, notes).
    """
    notes: list[str] = []
    starts: list[float] = []
    flags: list[bool] = []
    if not durations:
        return [], [], [], []   # empty project → empty plan (GUI empty state)
    total = sum(durations)
    count = len(durations)
    quantum = 1e-4             # starts/effective durations are persisted at 4 dp
    minimum = max(quantum, float(min_duration_sec) + quantum)
    base = 0.0

    for i, duration in enumerate(durations):
        start = base
        snapped = False
        if i > 0:
            lower = round(starts[-1] + minimum, 4)
            upper = round(total - minimum * (count - i), 4)
            if beats:
                feasible = [round(b, 4) for b in beats
                            if lower <= round(b, 4) <= upper]
                if feasible:
                    snapped_time = min(feasible, key=lambda b: abs(b - start))
                    if abs(snapped_time - start) > 1e-6:
                        snapped = True
                    start = snapped_time
                else:
                    notes.append(
                        f"clip {i + 1}: no beat in feasible window "
                        f"[{lower:.4f}s, {upper:.4f}s] — temporal fallback")
            if start < lower or start > upper:
                unclamped = start
                start = min(max(start, lower), upper)
                notes.append(
                    f"clip {i + 1}: temporal fallback clamped to {start:.2f}s "
                    f"(content base {unclamped:.2f}s outside feasible window)")
        starts.append(round(start, 4))
        flags.append(snapped)
        if snapped:
            notes.append(f"clip {i + 1}: cut snapped from {base:.2f}s to {start:.2f}s")
        base = start + duration   # content end of this clip

    effective = [starts[i + 1] - starts[i] for i in range(len(starts) - 1)]
    last = total - starts[-1]
    if last <= 0:
        raise ValueError("snap timeline cannot represent positive cut durations")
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
    - The FULL `SelectedClipRange` objects are persisted on the `MixPlan`
      (PR #13 review): preview/render must know which automatic fragment to
      trim (`start_sec`, candidate, score, reasons — FR-E26/SC-E24), not just
      the effective duration.
    - `Cut.media_duration_sec` carries the **decodable** source duration (the
      selected fragment or the clip), so a snap that extends the effective
      duration past it never asks the decoder for beyond-EOF frames — the
      last decodable frame holds (resolve_segment clamps to
      `media_duration_sec − 1/fps`).
    """
    from .renderer import Cut  # lazy: avoids a renderer ⇄ mix_planner import cycle

    sync = project.sync_to_bpm if sync_to_bpm is None else sync_to_bpm
    range_by_index = {r.clip_index: r for r in (ranges or ())}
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

    minimum = (project.transition.duration_sec
               if project.transition.kind != "cut" else 0.0)
    starts, flags, effective, snap_notes = snap_timeline(
        durations, beats, min_duration_sec=minimum)
    notes.extend(snap_notes)
    cuts = tuple(
        Cut(index=i, start_sec=starts[i], duration_sec=effective[i],
            snapped=flags[i],
            media_duration_sec=(range_by_index[i].duration_sec
                                if i in range_by_index
                                else project.sources[i].duration_sec))
        for i in range(len(starts))
    )

    return MixPlan(
        project_name=project.name,
        cuts=cuts,
        transition_kind=project.transition.kind,
        transition_duration_sec=project.transition.duration_sec,
        total_duration_sec=round(sum(effective), 4),
        sync_source=sync_source,
        ranges=tuple(ranges or ()),
        confidence=round(confidence, 4),
        bpm=bpm,
        notes=tuple(notes),
    )
