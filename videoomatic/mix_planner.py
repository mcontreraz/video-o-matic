"""N-track mix planner (Phase E, T022/T024b; ADR-0008).

Integrates ADR-0004 `SelectedClipRange` (effective per-clip durations),
maps every source beat grid onto the shared master clock, and
falls back to deterministic time-based cuts otherwise — sync is never faked.
Deterministic for the declared host capability; the resulting `MixPlan` is
persisted so preview and render reproduce the exact same cuts.

`snap_timeline` is the single snapping implementation shared with
`Director.plan` (Phase C): BPM snapping may move a cut off its content
boundary, and the deviation is redistributed into effective durations so the
total always equals the sum of the content durations (FR-E04, hallazgo #1).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Sequence

from .analysis import audible_bounds_in_range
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
    fade_in_sec: float = 0.0
    fade_out_sec: float = 0.0
    wipe_direction: str = "left-right"   # P002: wipe front direction
    fps: int = 30
    # Phase J (T071, FR-E33/E34): per-boundary shared windows; () = legacy.
    overlaps: tuple = ()
    transition_kinds: tuple = ()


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


def plan_mix(project: Project, analyses=None, ranges=None, *,
             sync_to_bpm: bool | None = None,
             phase_lock_available: bool | None = None,
             fps: int = 30) -> MixPlan:
    """Plan the whole-mix cuts + per-transition tempo (T022/T024b, ADR-0008).

    - `analyses` is the per-source `AudioAnalysis` sequence (N-track, ADR-0008).
    - Visual cuts: time-based with deterministic fallback; the beat snap stays
      available for the current single-grid flow and is refined in Phase H.
    - Per boundary, `tempo.build_tempo_match` produces the constant-tempo
      `TempoMatchPlan` (`playback_rate = target/source`, never inverted) or an
      honest fallback that still preserves the transition selected in Controls.
    - T063 Auto Cue removes detected silent edges from automatic clips and
      reserves half the transition on each side for real musical overlap.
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
    media_starts = [
        (range_by_index[i].start_sec if i in range_by_index
         else project.sources[i].start_offset_sec)
        for i in range(len(project.sources))
    ]
    td = (project.transition.duration_sec
          if project.transition.kind != "cut" else 0.0)

    # Phase J (T071): the editable Timeline resolves per-boundary
    # (kind, overlap) — manual cues win; missing boundaries inherit the
    # effective TransitionConfig; a cut never overlaps (FR-E33/E34).
    phase_j: tuple = ()
    if project.timeline is not None and len(durations) > 1:
        from .timeline import resolve_boundary_overlaps, \
            validate_boundary_overlap

        phase_j = resolve_boundary_overlaps(
            project.timeline, len(durations), project.transition)
        for i, (kind, overlap) in enumerate(phase_j):
            validate_boundary_overlap(kind, overlap,
                                      durations[i], durations[i + 1])

    # T063 Auto Cue: automatic clips start at the first audible sample and end
    # at the last audible sample inside their configured/selected range. This
    # removes music-video intro/outro silence before the transition window is
    # placed. Explicit fixed ranges remain exact user instructions.
    # T074 (FR-E39/SC-E35): the cue anchors to `audible_start_sec` — the FIRST
    # audible sample — and never snaps to the first detected beat, so a soft
    # a-cappella intro before a late beat is preserved (no pre-beat vocal trim).
    # The conservative edge-silence policy (analysis.SILENCE_NOISE_DB=-55 dBFS,
    # SILENCE_MIN_DUR_SEC=0.5 s) keeps interior pauses and avoids fabricating
    # a range when the clip is (near) silent.
    # T074 review P1: silence is trimmed *within the selected range*, not only
    # at the file's edges, so an interior fragment whose cue-in lands in silence
    # is cleaned via audible_bounds_in_range(analysis, base_start, base_end).
    autocue_notes: list[str] = []
    if len(analyses) == len(project.sources):
        for i, (clip, analysis) in enumerate(zip(project.sources, analyses)):
            chosen = range_by_index.get(i)
            automatic = (chosen.automatic if chosen is not None
                         else clip.selection_mode == "auto")
            audible_start, audible_end = audible_bounds_in_range(
                analysis, media_starts[i], media_starts[i] + durations[i])
            if not automatic or audible_end <= audible_start:
                continue
            base_start = media_starts[i]
            base_end = base_start + durations[i]
            # The stored cut begins/ends at the CENTER of its adjacent
            # transition. Audio rendering extends it by td/2 on each side, so
            # offset those centers to keep the entire fade inside audible
            # material. Consequently N clips subtract td*(N-1) from the
            # audible running time: a true overlap, not sequential playback.
            lead = td / 2.0 if i > 0 else 0.0
            tail = td / 2.0 if i < len(project.sources) - 1 else 0.0
            cue_start = max(base_start, audible_start + lead)
            cue_end = min(base_end, audible_end - tail)
            cue_duration = cue_end - cue_start
            # A transition must still fit inside the retained musical content.
            if cue_duration <= max(td, 1.0 / fps):
                continue
            if abs(cue_start - base_start) > 1e-6 or abs(cue_end - base_end) > 1e-6:
                media_starts[i] = round(cue_start, 6)
                durations[i] = round(cue_duration, 6)
                autocue_notes.append(
                    f"clip {i + 1}: auto cue {cue_start:.2f}s → {cue_end:.2f}s")

    # Visual beat grid used by the legacy/incomplete-analysis path.
    beats: tuple[float, ...] = ()
    confidence = 0.0
    bpm = None
    sync_source = "time-based"
    notes: list[str] = list(autocue_notes)
    for analysis in analyses:
        if (sync and analysis.bpm
                and analysis.tempo_confidence >= BEAT_SNAP_CONFIDENCE
                and len(analysis.beats_sec) >= 2):
            beats = analysis.beats_sec
            confidence = analysis.tempo_confidence
            bpm = analysis.bpm
            sync_source = "track-beats"
            break

    plan_td = max(td, 2.0)          # nominal phase-validation window
    transitions: list[TransitionPlan] = []
    complete_grid = len(analyses) == len(project.sources) and bool(analyses)
    if phase_lock_available is None:
        from .audio import phase_lock_backend_available

        phase_lock_available = phase_lock_backend_available()

    if complete_grid:
        # N-track master coordinates. Track 0 establishes the master. Each
        # qualified incoming track inherits that master tempo; after an honest
        # fallback it becomes the new master for the next boundary.
        starts = [0.0]
        flags = [False]
        effective = [durations[0]]
        output_grids: list[tuple[float, ...]] = [tuple(
            b - media_starts[0] for b in analyses[0].beats_sec
            if b >= media_starts[0]
        )]
        master_bpm = analyses[0].bpm

        for i in range(len(project.sources) - 1):
            boundary = round(starts[i] + effective[i], 6)
            incoming = analyses[i + 1]
            outgoing = replace(analyses[i], bpm=master_bpm)
            tempo_match = build_tempo_match(
                incoming, outgoing, media_starts[i + 1], boundary, plan_td,
                target_beats_sec=output_grids[i],
                source_duration_sec=durations[i + 1])
            if tempo_match.fallback_reason is None and not phase_lock_available:
                tempo_match = replace(
                    tempo_match, playback_rate=1.0, anchors=(), segments=(),
                    phase_error_ms=(), confidence=0.0,
                    fallback_reason=("phase-lock backend unavailable "
                                     "(Rubber Band required)"))
            if (tempo_match.fallback_reason is None
                    and tempo_match.segments[0].output_end_sample
                    <= int(round(boundary * 48000))):
                tempo_match = replace(
                    tempo_match, playback_rate=1.0, anchors=(), segments=(),
                    phase_error_ms=(), confidence=0.0,
                    fallback_reason="insufficient linked media after phase anchor")

            starts.append(boundary)
            flags.append(False)
            if tempo_match.fallback_reason is None:
                segment = tempo_match.segments[0]
                output_end = segment.output_end_sample / 48000.0
                effective.append(round(max(output_end - boundary, 1.0 / fps), 6))
                anchor = tempo_match.anchors[0]
                source_anchor = (media_starts[i + 1]
                                 + anchor.source_sample / 48000.0)
                output_anchor = anchor.output_sample / 48000.0
                output_grids.append(tuple(
                    output_anchor + (beat - source_anchor)
                    / tempo_match.playback_rate
                    for beat in incoming.beats_sec
                ))
                master_bpm = tempo_match.target_bpm
            else:
                effective.append(durations[i + 1])
                output_grids.append(tuple(
                    boundary + (beat - media_starts[i + 1])
                    for beat in incoming.beats_sec
                ))
                master_bpm = incoming.bpm
                notes.append(f"transition {i + 1}: {tempo_match.fallback_reason}")

            transition_notes = ((f"tempo: {tempo_match.fallback_reason}",)
                                if tempo_match.fallback_reason else ())
            transitions.append(TransitionPlan(
                outgoing_index=i, incoming_index=i + 1,
                outgoing_start_sec=starts[i], incoming_start_sec=boundary,
                duration_sec=td, confidence=tempo_match.confidence,
                tempo_match=tempo_match, notes=transition_notes))
    else:
        minimum = td
        starts, flags, effective, snap_notes = snap_timeline(
            durations, beats, min_duration_sec=minimum)
        notes.extend(snap_notes)
        for i in range(len(starts) - 1):
            transitions.append(TransitionPlan(
                outgoing_index=i, incoming_index=i + 1,
                outgoing_start_sec=starts[i], incoming_start_sec=starts[i + 1],
                duration_sec=td, confidence=0.0, tempo_match=None,
                notes=("tempo: analysis unavailable",)))

    # Phase J (FR-E34): the incoming clip's content starts `overlap` seconds
    # before the content boundary; the total discounts each real window once.
    overlaps: tuple = ()
    kinds: tuple = ()
    if phase_j:
        shifted = [starts[0]]
        for i in range(len(starts) - 1):
            boundary = shifted[i] + effective[i]
            shifted.append(round(boundary - phase_j[i][1], 6))
        starts = shifted
        overlaps = tuple(round(o, 6) for _, o in phase_j)
        kinds = tuple(k for k, _ in phase_j)
        notes.append(
            f"phase J: {len(overlaps)} boundary overlap(s) — total "
            f"{round(starts[-1] + effective[-1], 6)}s (single deduction)")

    cuts = tuple(
        Cut(index=i, start_sec=round(starts[i], 6),
            duration_sec=round(effective[i], 6), snapped=flags[i],
            media_duration_sec=durations[i],
            media_start_sec=media_starts[i])
        for i in range(len(starts))
    )

    return MixPlan(
        project_name=project.name,
        cuts=cuts,
        transition_kind=project.transition.kind,
        transition_duration_sec=project.transition.duration_sec,
        total_duration_sec=round(cuts[-1].start_sec + cuts[-1].duration_sec, 6),
        sync_source=sync_source,
        ranges=tuple(ranges or ()),
        transitions=tuple(transitions),
        confidence=round(confidence, 4),
        bpm=bpm,
        notes=tuple(notes),
        wipe_direction=getattr(project.transition, "wipe_direction",
                               "left-right"),
        fade_in_sec=project.fade_in_sec,
        fade_out_sec=project.fade_out_sec,
        fps=fps,
        overlaps=overlaps,
        transition_kinds=kinds,
    )
