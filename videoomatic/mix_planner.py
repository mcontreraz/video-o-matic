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

from .models import (
    AudioAnalysis,
    Project,
    SelectedClipRange,
    TransitionPlan,
)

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
    transitions: tuple = ()   # tuple[TransitionPlan, ...] — one per boundary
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


def plan_mix(project: Project, analyses=None, ranges=None, *,
             sync_to_bpm: bool | None = None) -> MixPlan:
    """Plan the whole-mix cuts + per-transition tempo (T022/T024b, ADR-0008).

    - `analyses` is the per-source `AudioAnalysis` sequence (N-track, ADR-0008).
    - Visual cuts: time-based with deterministic fallback; the beat snap stays
      available for the current single-grid flow and is refined in Phase H.
    - Per boundary, `tempo.build_tempo_match` produces the constant-tempo
      `TempoMatchPlan` (`playback_rate = target/source`, never inverted) or an
      honest fallback (clean cut / short fade — never labelled synchronized).
    - The FULL `SelectedClipRange` objects ride on the `MixPlan` (FR-E26/
      SC-E24) so preview/render know which fragment to trim.
    - `Cut.media_duration_sec` carries the decodable source duration so snaps
      never ask the decoder for beyond-EOF frames.
    """
    from .renderer import Cut  # lazy: avoids a renderer ⇄ mix_planner import cycle
    from .tempo import build_tempo_match

    analyses = tuple(analyses or ())
    sync = project.sync_to_bpm if sync_to_bpm is None else sync_to_bpm
    range_by_index = {r.clip_index: r for r in (ranges or ())}
    durations = effective_durations(project, ranges)

    # Visual beat grid (single-grid flow, refined per track in Phase H).
    beats: tuple[float, ...] = ()
    confidence = 0.0
    bpm = None
    sync_source = "time-based"
    notes: list[str] = []
    for analysis in analyses:
        if (sync and analysis.bpm
                and analysis.tempo_confidence >= BEAT_SNAP_CONFIDENCE
                and len(analysis.beats_sec) >= 2):
            beats = analysis.beats_sec
            confidence = analysis.tempo_confidence
            bpm = analysis.bpm
            sync_source = "track-beats"
            break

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

    # Per-boundary tempo plans (T024b): the outgoing track owns the target
    # tempo; the incoming linked segment is retimed (or honestly falls back).
    td = (project.transition.duration_sec
          if project.transition.kind != "cut" else 0.0)
    plan_td = max(td, 2.0)          # nominal phase-validation window
    transitions: list[TransitionPlan] = []
    for i in range(len(cuts) - 1):
        incoming = analyses[i + 1] if i + 1 < len(analyses) else None
        outgoing = analyses[i] if i < len(analyses) else None
        in_start = (range_by_index[i + 1].start_sec
                    if i + 1 in range_by_index
                    else project.sources[i + 1].start_offset_sec)
        tempo_match = None
        if incoming is not None and outgoing is not None:
            tempo_match = build_tempo_match(
                incoming, outgoing, in_start, cuts[i + 1].start_sec, plan_td)
        transition_notes = ()
        if tempo_match is not None and tempo_match.fallback_reason:
            transition_notes = (f"tempo: {tempo_match.fallback_reason}",)
            notes.append(f"transition {i + 1}: {tempo_match.fallback_reason}")
        transitions.append(TransitionPlan(
            outgoing_index=i, incoming_index=i + 1,
            outgoing_start_sec=cuts[i].start_sec,
            incoming_start_sec=cuts[i + 1].start_sec,
            duration_sec=td,
            confidence=tempo_match.confidence if tempo_match else 0.0,
            tempo_match=tempo_match,
            notes=transition_notes))

    return MixPlan(
        project_name=project.name,
        cuts=cuts,
        transition_kind=project.transition.kind,
        transition_duration_sec=project.transition.duration_sec,
        total_duration_sec=round(sum(effective), 4),
        sync_source=sync_source,
        ranges=tuple(ranges or ()),
        transitions=tuple(transitions),
        confidence=round(confidence, 4),
        bpm=bpm,
        notes=tuple(notes),
    )
