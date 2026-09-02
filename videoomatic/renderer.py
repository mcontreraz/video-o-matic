"""Director (Phase 7): orchestrates trim → compose → overlay → mix → encode.

Shared by preview and final render (chroma-tv Pattern A, ADR-0002). Frames
stream through the Director — never buffer the full output — and the same
`preview_frame(time)` path used by the PySide6 GUI is what the render loop
walks frame by frame.

`plan()`, `resolve_segment()` and `preview_frame()` (T033) are implemented:
the first two compute the timeline (clips, transition windows, total
duration) and map any timeline time to the active clip + blend progress; the
last decodes the active source frame(s), composes the transition blend +
global fade and draws the overlays — the exact pixels the render writes.
`render()` (T033/T034) walks every frame through `preview_frame` into one
FrameWriter per format, mixes the master audio once, publishes each output
atomically via `TempWorkspace.publish_all` (backup/rollback) and reports
progress/cancellation through a RenderEvent callback (FR-E09..E12).
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .mix_planner import snap_timeline
from .models import BeatInfo, ExportProfile, Project


@dataclass(frozen=True)
class Cut:
    """One generated cut: which clip is active and at what timeline offset."""

    index: int                # index into Project.sources
    start_sec: float          # timeline start (after BPM snapping when enabled)
    duration_sec: float       # effective duration of this cut
    snapped: bool = False     # True when BPM snapping moved the cut time
    media_duration_sec: float | None = None  # decodable source duration
    media_start_sec: float = 0.0  # offset INSIDE the source (ADR-0004 range)


@dataclass(frozen=True)
class Plan:
    """The full timeline plan produced by Director.plan()."""

    project_name: str
    cuts: tuple[Cut, ...]
    transition_kind: str
    transition_duration_sec: float
    total_duration_sec: float
    bpm: float | None = None
    beat_count: int = 0
    notes: tuple[str, ...] = field(default_factory=tuple)
    fade_in_sec: float = 0.0      # global fade-in at timeline start (SC-E14)
    fade_out_sec: float = 0.0     # global fade-out at timeline end (SC-E14)
    wipe_direction: str = "left-right"   # P002: wipe front direction
    fps: int = 30                 # target fps (trimmer default) for last-frame clamp
    # Phase J (T071, FR-E33/E34): per-boundary transition windows. Empty ()
    # = legacy sequential plan (clips abut, blend window centered on the cut).
    # Non-empty: len == len(cuts)-1; `overlaps[i]` is the single shared window
    # [cuts[i+1].start_sec, cuts[i].start_sec + cuts[i].duration_sec] consumed
    # once by visual composition, audio crossfade and total duration.
    overlaps: tuple[float, ...] = ()
    transition_kinds: tuple[str, ...] = ()


@dataclass(frozen=True)
class SegmentState:
    """What is on screen at a timeline time (T012, FR-E04).

    The active clip is `clip_index`; during a transition window the frame is a
    blend of `outgoing_index` (fading out) and `clip_index` (fading in) driven
    by `blend_progress` (0 → pure outgoing, 1 → pure incoming). Media times
    (`local_sec`, `outgoing_local_sec`) are clamped to the clip bounds so the
    boundary frames hold (first/last frame) while the other side fades in/out.
    Global edge fades are reported as `fade`/`fade_progress` (a 0..1 gain).
    """

    time_sec: float                # timeline time this state was resolved at
    clip_index: int                # active clip (incoming during a blend)
    local_sec: float               # media time inside the active clip (clamped)
    blend_kind: str | None = None  # transition kind while inside a window, else None
    blend_progress: float | None = None  # 0..1 across the window, None outside
    wipe_direction: str = "left-right"   # P002: wipe front direction (kind=wipe)
    outgoing_index: int | None = None    # clip fading out, None when not blending
    outgoing_local_sec: float | None = None
    fade: str | None = None        # "in" | "out" | None (global edge fade)
    fade_progress: float | None = None   # 0..1 gain applied to the composed frame


@dataclass(frozen=True)
class RenderResult:
    """Outcome of one render job (data-model, T033)."""

    status: str                    # "completed" | "failed" | "cancelled"
    outputs: tuple[str, ...] = ()
    frames: int = 0
    duration_sec: float = 0.0
    codec: str = ""
    error: str | None = None


@dataclass(frozen=True)
class RenderEvent:
    """Progress/status event delivered via the render callback (FR-E12)."""

    kind: str                      # "progress" | "status" | "completed" | ...
    progress: float | None = None  # 0..100 when kind == "progress"
    message: str | None = None
    outputs: tuple[str, ...] = ()


def preview_audio_state(plan, time_sec: float) -> tuple[tuple, bool]:
    """Sources audible at `time_sec`: ((clip_index, media_sec, gain), ...).

    T072 (E12.6/SC-E34): the preview transport auditions the overlap window
    with TWO sources at equal-power gains that match the render's crossfade
    envelopes exactly (sin/cos over the same window — no level dip). The
    queue is bounded by construction: at most two entries (outgoing +
    incoming). `media_sec` includes the cut's ADR-0004 `media_start_sec`
    offset, so the audible moment is the same one the render uses.

    Returns `(states, approximate)`: `approximate` is True when the active
    boundary carries a qualified `TempoMatchPlan` — real-time DSP/retiming
    is render-only (ADR-0008) and the caller must label the preview as
    approximate instead of claiming parity.
    """
    import math

    t = min(max(float(time_sec), 0.0), float(plan.total_duration_sec))
    cuts = plan.cuts
    if not cuts:
        return (), False
    active = 0
    for i, c in enumerate(cuts):
        if c.start_sec <= t:
            active = i
        else:
            break

    def media(index: int, local: float) -> float:
        return (getattr(cuts[index], "media_start_sec", 0.0) or 0.0) + local

    outgoing = None
    progress = None
    kinds = getattr(plan, "transition_kinds", ())
    if getattr(plan, "overlaps", ()):
        for i, overlap in enumerate(plan.overlaps):
            kind = kinds[i] if i < len(kinds) else plan.transition_kind
            if kind == "cut" or overlap <= 0:
                continue
            window_start = cuts[i + 1].start_sec
            window_end = cuts[i].start_sec + cuts[i].duration_sec
            if window_start <= t <= window_end:
                outgoing, progress = i, (t - window_start) / overlap
                break
    else:
        td = plan.transition_duration_sec
        if plan.transition_kind != "cut" and td > 0:
            half = td / 2.0
            for i in range(len(cuts) - 1):
                boundary = cuts[i + 1].start_sec
                if boundary - half <= t <= boundary + half:
                    outgoing = i
                    progress = (t - (boundary - half)) / td
                    break
    if outgoing is not None and progress is not None:
        p = min(max(progress, 0.0), 1.0)
        approximate = False
        for tr in getattr(plan, "transitions", ()):
            if getattr(tr, "outgoing_index", -1) != outgoing:
                continue
            tempo = getattr(tr, "tempo_match", None)
            if (tempo is not None
                    and getattr(tempo, "fallback_reason", "?") is None
                    and getattr(tempo, "anchors", ())):
                approximate = True
        return ((outgoing, media(outgoing, t - cuts[outgoing].start_sec),
                 math.cos(p * math.pi / 2.0)),
                (active, media(active, t - cuts[active].start_sec),
                 math.sin(p * math.pi / 2.0))), approximate
    return ((active, media(active, t - cuts[active].start_sec), 1.0),), False


class TempWorkspace:
    """Per-job temp dir + transactional multi-file publish (T034, hallazgo #6).

    - `root`: a unique directory for the job (`tempfile.mkdtemp`).
    - `cleanup()`: removes EVERYTHING — after success only the published files
      remain in the destination dir; after failure/cancel nothing remains.
    - `publish_all(outputs, dest_dir)`: commit with backup/rollback —
      1. existing destinations move to `<dest>.bak`;
      2. each temp `os.replace`s over its destination (with fsync);
      3. if ANY step fails, the `.bak` files are restored and the partial
         publications removed;
      4. `.bak` files are deleted only after total success.
    """

    def __init__(self, root: str | Path | None = None):
        self.root = Path(root) if root is not None else Path(
            tempfile.mkdtemp(prefix="vom-"))

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def publish_all(self, outputs: dict[str, Path], dest_dir: str | Path) -> list[Path]:
        """Commit `outputs` (destination name → temp path) into `dest_dir`.

        Returns the list of published paths. Raises on failure after restoring
        any pre-existing destination files (transactional, SC-E07).
        """
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        backups: dict[Path, Path] = {}
        published: list[Path] = []
        try:
            # 1. Park existing destinations as .bak.
            for name in outputs:
                target = dest / name
                if target.exists():
                    backup = target.with_suffix(target.suffix + ".bak")
                    os.replace(target, backup)
                    backups[target] = backup
            # 2. Move each temp into place (atomic), fsync.
            for name, tmp in outputs.items():
                target = dest / name
                os.replace(tmp, target)
                with open(target, "rb") as handle:
                    os.fsync(handle.fileno())
                published.append(target)
        except Exception:
            # 3. Rollback: drop partial publications, restore backups.
            for target in published:
                target.unlink(missing_ok=True)
            for target, backup in backups.items():
                if backup.exists():
                    os.replace(backup, target)
            raise
        # 4. Success: remove the backups.
        for backup in backups.values():
            backup.unlink(missing_ok=True)
        return published


class Director:
    """Single composition engine shared by preview and final render."""

    def __init__(self, project: Project, profile: ExportProfile):
        self.project = project
        self.profile = profile
        self._cached_plan: Plan | None = None

    # ------------------------------------------------------------------ #
    # Planning (implemented)
    # ------------------------------------------------------------------ #
    def plan(self, beat_info: BeatInfo | None = None,
             ranges: Sequence | None = None,
             fps: int | None = None) -> Plan:
        """Compute the cut timeline, snapping to beats when configured.

        `fps` (T056): the output cadence — defaults to the profile's fps; the
        GUI/RenderWorker pass the source fps (e.g. 24) so a 24fps source plays
        with a uniform cadence instead of a 3:2 pulldown into 30fps.

        Sequential timeline (FR-E04, hallazgo #1): cuts abut and **total always
        equals the sum of the source durations**. BPM snapping may move a cut
        off its content boundary; the deviation is redistributed into the
        effective durations so the invariant holds — the cut *before* the
        snapped boundary holds (delta > 0) or trims (delta < 0) by the delta,
        and the last cut absorbs the residual. Each hold/trim is recorded in
        `notes` so the frozen-frame decision is an explicit part of the plan.

        `ranges` (P001a, ADR-0004): per-clip `SelectedClipRange` — the plan
        then uses the range's `duration_sec`/`start_sec` exactly like
        `plan_mix` does, so the preview timeline shows the auto-selected
        highlights WYSIWYG with the render.
        """
        project = self.project
        by_index = {r.clip_index: r for r in (ranges or ())}
        durations = [by_index[i].duration_sec if i in by_index
                     else c.duration_sec
                     for i, c in enumerate(project.sources)]
        # Decodable media window per clip: the range/source duration, NOT the
        # snap-adjusted plan duration — beats may extend a cut beyond the
        # source end, and `media_duration_sec` is the EOF clamp for decoders.
        media_durations = list(durations)
        media_starts = [by_index[i].start_sec if i in by_index
                        else c.start_offset_sec
                        for i, c in enumerate(project.sources)]
        total = round(sum(durations), 4)
        beats = ()
        if project.sync_to_bpm and beat_info is not None and beat_info.beats_sec:
            beats = beat_info.beats_sec
        # Phase J (T071, FR-E33/E34): when the project carries an editable
        # Timeline, every boundary resolves its own (kind, overlap) cue. The
        # incoming clip's content starts `overlap` seconds BEFORE the content
        # boundary, the overlap window lives inside both clips, and the plan
        # total discounts each real overlap exactly once. Legacy projects
        # (timeline is None) keep the historical sequential plan byte-for-byte.
        overlaps: tuple[float, ...] = ()
        kinds: tuple[str, ...] = ()
        resolved: tuple = ()
        min_transition = (project.transition.duration_sec
                          if project.transition.kind != "cut" else 0.0)
        if project.timeline is not None and len(durations) > 1:
            from .timeline import resolve_boundary_overlaps, \
                validate_boundary_overlap

            resolved = resolve_boundary_overlaps(
                project.timeline, len(durations), project.transition)
            for i, (kind, overlap) in enumerate(resolved):
                validate_boundary_overlap(kind, overlap,
                                          durations[i], durations[i + 1])
            min_transition = max(min_transition,
                                 max(o for _, o in resolved) if resolved else 0)
        starts, snapped_flags, durations, notes = snap_timeline(
            durations, beats, min_duration_sec=min_transition)
        if resolved:
            for i, (kind, overlap) in enumerate(resolved):
                # BPM snapping may redistribute durations; re-validate the
                # window still fits the (possibly adjusted) effective spans.
                validate_boundary_overlap(kind, overlap,
                                          durations[i], durations[i + 1])
            shifted: list[float] = [starts[0]]
            for i in range(len(durations) - 1):
                boundary = shifted[i] + durations[i]
                shifted.append(round(boundary - resolved[i][1], 4))
            starts = shifted
            overlaps = tuple(round(o, 4) for _, o in resolved)
            kinds = tuple(k for k, _ in resolved)
            total = round(starts[-1] + durations[-1], 4)
            notes.append(
                f"phase J: {len(overlaps)} boundary overlap(s) — "
                f"total {total}s (each window discounted once, FR-E34)")

        cuts = tuple(
            Cut(index=i, start_sec=starts[i], duration_sec=durations[i],
                snapped=snapped_flags[i],
                media_duration_sec=media_durations[i],
                media_start_sec=media_starts[i])
            for i in range(len(starts))
        )

        bpm = beat_info.bpm if beat_info is not None and beat_info.bpm else None
        plan = Plan(
            project_name=project.name,
            cuts=cuts,
            transition_kind=project.transition.kind,
            transition_duration_sec=project.transition.duration_sec,
            total_duration_sec=total,
            bpm=bpm,
            beat_count=len(beat_info.beats_sec) if beat_info is not None else 0,
            notes=tuple(notes),
            fade_in_sec=project.fade_in_sec,
            fade_out_sec=project.fade_out_sec,
            wipe_direction=getattr(project.transition, "wipe_direction",
                                   "left-right"),
            fps=int(fps or self.profile.fps),
            overlaps=overlaps,
            transition_kinds=kinds,
        )
        self._cached_plan = plan
        return plan

    # ------------------------------------------------------------------ #
    # Segment resolution (Phase C, T012 / FR-E04)
    # ------------------------------------------------------------------ #
    def resolve_segment(self, time_sec: float,
                        plan: Plan | None = None) -> SegmentState:
        """Map a timeline time to the on-screen segment (T012, FR-E04).

        Timeline model (hallazgo #1 cerrado): clips abut sequentially —
        total = Σ durations, no overlap subtraction. The blend window is
        **centered on the cut** `[C − td/2, C + td/2]` with `p=0` → outgoing
        and `p=1` → incoming (SC-E02/E03). During the window the incoming
        clip's local time is clamped to ≥ 0 (first frame holds before C) and
        the outgoing's to the **last decodable frame** `duration − 1/fps`
        (last frame holds after C; requesting `duration` itself would hit
        EOF in the decoder).

        Global edge fades (`fade_in_sec`/`fade_out_sec`, SC-E14) are reported
        as a 0..1 gain: `fade="in"` starts at 0 (black) at t=0 and reaches 1
        at t=fade_in; `fade="out"` is 1 at t=total−fade_out and 0 (black) at
        t=total. Overlapping fades (fade_in + fade_out > total) are rejected
        by Project.validate, so the two branches can never both be live.

        Non-finite `time_sec` (NaN/±inf) and non-finite numeric fields on an
        externally supplied `plan` raise ValueError — NaN must never reach
        frame selection, fades or blend progress. `time_sec` is clamped into
        [0, total] so preview scrubbing past the ends is safe; an empty plan
        raises ValueError.
        """
        if plan is None:
            plan = self._cached_plan if self._cached_plan is not None else self.plan()
        try:
            t_raw = float(time_sec)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"time_sec must be a number, got {time_sec!r}") from exc
        if not math.isfinite(t_raw):
            raise ValueError(f"time_sec must be finite, got {time_sec!r}")
        cuts = plan.cuts
        if not cuts:
            raise ValueError("cannot resolve a segment: plan has no cuts")
        for name, value in (("total_duration_sec", plan.total_duration_sec),
                            ("transition_duration_sec", plan.transition_duration_sec),
                            ("fade_in_sec", plan.fade_in_sec),
                            ("fade_out_sec", plan.fade_out_sec)):
            try:
                finite = math.isfinite(value)
            except TypeError as exc:
                raise ValueError(
                    f"Plan.{name} must be numeric, got {value!r}"
                ) from exc
            if not finite:
                raise ValueError(f"Plan.{name} must be finite, got {value!r}")
        if plan.total_duration_sec <= 0:
            raise ValueError("Plan.total_duration_sec must be > 0")
        if plan.transition_duration_sec < 0:
            raise ValueError("Plan.transition_duration_sec must be >= 0")
        if plan.fade_in_sec < 0 or plan.fade_out_sec < 0:
            raise ValueError("Plan fades must be >= 0")
        if plan.fade_in_sec + plan.fade_out_sec > plan.total_duration_sec:
            raise ValueError("Plan fades must not overlap")
        if (isinstance(plan.fps, bool) or not isinstance(plan.fps, int)
                or plan.fps <= 0):
            raise ValueError(f"Plan.fps must be a positive integer, got {plan.fps!r}")

        previous_end = 0.0
        for position, candidate in enumerate(cuts):
            if (isinstance(candidate.index, bool)
                    or not isinstance(candidate.index, int)
                    or candidate.index != position
                    or candidate.index >= len(self.project.sources)):
                raise ValueError(
                    "Plan cuts must use consecutive source indices starting at 0"
                )
            media_duration = (candidate.media_duration_sec
                              if candidate.media_duration_sec is not None
                              else self.project.sources[candidate.index].duration_sec)
            for name, value in (("start_sec", candidate.start_sec),
                                ("duration_sec", candidate.duration_sec),
                                ("media_duration_sec", media_duration)):
                try:
                    finite = math.isfinite(value)
                except TypeError as exc:
                    raise ValueError(
                        f"Plan.cuts[{position}].{name} must be numeric, got {value!r}"
                    ) from exc
                if not finite:
                    raise ValueError(
                        f"Plan.cuts[{position}].{name} must be finite, got {value!r}"
                    )
            if candidate.start_sec < 0:
                raise ValueError(f"Plan.cuts[{position}].start_sec must be >= 0")
            if candidate.duration_sec <= 0 or media_duration <= 0:
                raise ValueError(f"Plan.cuts[{position}] durations must be > 0")
            if position > 0:
                # Phase J (T071, FR-E34): each real overlap is discounted
                # exactly once — the incoming cut starts `overlap` seconds
                # before the outgoing content ends; legacy plans stay
                # contiguous. Either way the junction must be exact.
                overlap = (plan.overlaps[position - 1]
                           if plan.overlaps else 0.0)
                expected = previous_end - overlap
                if not math.isclose(candidate.start_sec, expected, abs_tol=1e-4):
                    raise ValueError(
                        f"Plan.cuts[{position}] junction mismatch: "
                        f"start={candidate.start_sec!r}, "
                        f"expected={expected!r} "
                        f"(previous end {previous_end!r}"
                        + (f" minus overlap {overlap!r})" if overlap else ")")
                    )
            previous_end = candidate.start_sec + candidate.duration_sec
        if not math.isclose(previous_end, plan.total_duration_sec, abs_tol=1e-4):
            raise ValueError(
                "Plan cuts do not cover total_duration_sec: "
                f"end={previous_end!r}, total={plan.total_duration_sec!r}"
            )
        if plan.overlaps:
            # Phase J windows must fit inside both clips (FR-E34); cut
            # boundaries can never overlap.
            if len(plan.overlaps) != len(cuts) - 1:
                raise ValueError(
                    f"Plan.overlaps must have len(cuts)-1 = {len(cuts) - 1} "
                    f"entries, got {len(plan.overlaps)}")
            for i, overlap in enumerate(plan.overlaps):
                if not math.isfinite(overlap) or overlap < 0:
                    raise ValueError(
                        f"Plan.overlaps[{i}] must be finite >= 0, "
                        f"got {overlap!r}")
                shortest = min(cuts[i].duration_sec, cuts[i + 1].duration_sec)
                if overlap >= shortest:
                    raise ValueError(
                        f"Plan.overlaps[{i}] = {overlap} does not fit the "
                        f"shorter clip ({shortest}s)")
                if (i < len(plan.transition_kinds)
                        and plan.transition_kinds[i] == "cut"
                        and overlap > 0):
                    raise ValueError(
                        f"Plan.overlaps[{i}] must be 0 for a cut boundary")
        total = plan.total_duration_sec
        t = min(max(float(time_sec), 0.0), total)

        fps = plan.fps
        last_frame_step = 1.0 / fps

        def _local(t_: float, cut: Cut) -> float:
            """Media time inside `cut`, including its linked tempo map."""
            media_duration = (cut.media_duration_sec
                              if cut.media_duration_sec is not None
                              else self.project.sources[cut.index].duration_sec)
            local = t_ - cut.start_sec
            transitions = getattr(plan, "transitions", ())
            if cut.index > 0 and cut.index - 1 < len(transitions):
                tempo = transitions[cut.index - 1].tempo_match
                if (tempo is not None and tempo.fallback_reason is None
                        and tempo.anchors):
                    from .tempo import source_time_for_frame

                    # The anchor's source clock is relative to the selected
                    # media range; its output clock is the shared master.
                    local = source_time_for_frame(t_, tempo)
            return min(max(local, 0.0),
                       max(media_duration - last_frame_step, 0.0))

        # Active cut: cuts abut sequentially, so the last cut whose start
        # precedes `t` is the active one.
        active = 0
        for i, c in enumerate(cuts):
            if c.start_sec <= t:
                active = i
            else:
                break
        cut = cuts[active]
        local = _local(t, cut)

        # Transition window centered on the cut (SC-E03). Windows never
        # overlap (td < shortest clip, validated), so at most one boundary
        # matches. Only the *incoming* clip's index/progress are reported as
        # "active"; the outgoing clip is listed separately so preview_frame
        # can fetch both source frames.
        blend_kind: str | None = None
        blend_progress: float | None = None
        outgoing_index: int | None = None
        outgoing_local: float | None = None
        if plan.overlaps:
            # Phase J (FR-E34): the window is the incoming clip's head
            # overlapping the outgoing clip's tail — both sides play REAL
            # content (no hold frames): [start[i+1], end[i]].
            for i, overlap in enumerate(plan.overlaps):
                kind = (plan.transition_kinds[i]
                        if i < len(plan.transition_kinds)
                        else plan.transition_kind)
                if kind == "cut" or overlap <= 0:
                    continue
                window_start = cuts[i + 1].start_sec
                window_end = cuts[i].start_sec + cuts[i].duration_sec
                if window_start <= t <= window_end:
                    blend_kind = kind
                    p = (t - window_start) / overlap
                    blend_progress = min(max(p, 0.0), 1.0)
                    outgoing_index = i
                    outgoing_local = _local(t, cuts[i])
                    active = i + 1
                    local = _local(t, cuts[i + 1])
                    break
        else:
            td = plan.transition_duration_sec
            if plan.transition_kind != "cut" and td > 0:
                half = td / 2.0
                for i in range(len(cuts) - 1):
                    boundary = cuts[i + 1].start_sec
                    if boundary - half <= t <= boundary + half:
                        blend_kind = plan.transition_kind
                        p = (t - (boundary - half)) / td
                        blend_progress = min(max(p, 0.0), 1.0)
                        outgoing_index = i
                        outgoing_local = _local(t, cuts[i])
                        active = i + 1
                        local = _local(t, cuts[i + 1])
                        break

        # Global edge fades (SC-E14). Overlap (fade_in + fade_out > total) is
        # rejected by Project.validate, so at most one branch can be live.
        fade: str | None = None
        fade_progress: float | None = None
        if plan.fade_in_sec > 0 and t <= plan.fade_in_sec:
            fade, fade_progress = "in", min(max(t / plan.fade_in_sec, 0.0), 1.0)
        elif plan.fade_out_sec > 0 and t >= total - plan.fade_out_sec:
            fade, fade_progress = "out", min(max(
                (total - t) / plan.fade_out_sec, 0.0), 1.0)

        return SegmentState(
            time_sec=round(t, 6),
            clip_index=active,
            local_sec=round(local, 6),
            blend_kind=blend_kind,
            blend_progress=blend_progress,
            wipe_direction=plan.wipe_direction,
            outgoing_index=outgoing_index,
            outgoing_local_sec=(round(outgoing_local, 6)
                                if outgoing_local is not None else None),
            fade=fade,
            fade_progress=fade_progress,
        )

    # ------------------------------------------------------------------ #
    # Render / preview (Phase 7 — T033/T034, FR-E09..E12)
    # ------------------------------------------------------------------ #
    def _decode_frame(self, clip_index: int, local_sec: float,
                      media_start_sec: float = 0.0, decoder=None,
                      scale: float | None = None):
        """One BGR frame at media time `local_sec` of `clip_index` (T033).

        `media_start_sec` is the ADR-0004 range offset INSIDE the source (the
        automatic selection can start a clip past t=0); the video is decoded
        from `media_start_sec + local_sec` so A/V share the same moment as the
        audio mix (FR-E26/SC-E24).

        `decoder` (T046) is an optional persistent-preview facade with
        `frame_at(path, media_sec)`: when given, the raw frame comes from the
        long-lived ffmpeg pipe instead of a per-frame `extract_segment`
        launch (ADR-0002 continuous-preview contract). Any decoder failure
        falls back to the per-frame path, so preview never hard-depends on it.

        `scale` (T050) is a preview-resolution fraction (0..1): the preview
        decodes small frames so playback stays fluid; the render passes None
        and keeps full resolution.

        The trimmer's output-seek (`-ss` after `-i`) can return zero frames
        when `-t` ends exactly on a frame boundary and the requested time is
        not frame-aligned (arbitrary playhead scrub). Request up to two frames
        of headroom (bounded by the source duration) and take the first one.

        The whole segment is consumed (list) rather than a single `next()`:
        abandoning the generator mid-stream triggers GeneratorExit and the
        trimmer's terminate + `wait(timeout=10)` — with a hardware decoder
        (videotoolbox) SIGTERM does not stop ffmpeg quickly, so every dropped
        frame would cost ~10s. Consuming the short segment closes cleanly.
        """
        from .trimmer import extract_segment

        source = self.project.sources[clip_index].source_path
        fps = self.profile.fps
        step = 1.0 / fps
        media = self.project.sources[clip_index].duration_sec
        offset = media_start_sec + local_sec
        if decoder is not None:
            try:
                return decoder.frame_at(source, offset)
            except Exception:
                pass                     # fall back to the per-frame path
        duration = min(2.0 * step, max(step, media - offset))
        frames = list(extract_segment(source, offset, duration, fps=fps,
                                      scale=scale))
        if not frames:
            raise RuntimeError(
                f"no frame decoded from {source} at {offset:.4f}s")
        return frames[0]

    def preview_frame(self, time_sec: float, decoder=None,
                      preview_scale: float | None = None):
        """Compose the frame at `time_sec` — shared by GUI preview and render.

        Segment resolution (T012) runs here first; the pixel composition is
        `composer.compose(segment, outgoing_frame, incoming_frame)` — the pure
        path that runs the transition blend and the global fade gain (SC-E03/
        SC-E14) — and `render_overlay_frame` draws the WYSIWYG overlays
        (ADR-0006). This is the EXACT path the render loop walks frame by
        frame (ADR-0001 Pattern A / FR-E11): preview == render.

        `decoder` (T046) is the optional persistent-preview facade forwarded
        to `_decode_frame`; when omitted (render, exact scrub/pause/stop
        decodes) every frame uses the per-frame `extract_segment` path.

        `preview_scale` (T050): a preview-resolution fraction (0..1) — the
        frame is decoded and composed at that scale and the text font is
        scaled by the same factor (`font_scale`), so the small composed frame
        is WYSIWYG with the full-res render when displayed scaled to fit.
        The render loop passes None and stays at full resolution.
        """
        segment = self.resolve_segment(time_sec)
        # T066 (FR-E29/SC-E28): the two source frames that enter a blend MUST
        # land on the master composition canvas BEFORE `composer.blend`, so
        # mixed-resolution/orientation sources cannot trip a numpy broadcast
        # error. The canvas is the profile's frame (the 16:9 master) at the
        # preview scale; the render path already receives canvas-sized frames
        # from its persistent decoder, so those skip the resize below. Single
        # (non-blend) frames keep their decoded size — the same contract the
        # render reframes into the master anyway — so the public output shape
        # of `preview_frame` does not change outside a transition.
        scale = preview_scale or 1.0
        canvas_w = max(1, int(round(self.profile.width * scale)))
        canvas_h = max(1, int(round(self.profile.height * scale)))
        canvas_profile = ExportProfile(
            name="_canvas", width=canvas_w, height=canvas_h,
            reframing="pillarbox")

        def _to_canvas(frame, clip_index: int):
            if frame.shape[0] == canvas_h and frame.shape[1] == canvas_w:
                return frame
            return self._reframe(frame, canvas_profile)

        if (segment.blend_kind is not None and segment.outgoing_index is not None
                and segment.outgoing_local_sec is not None):
            from .composer import compose

            outgoing = _to_canvas(
                self._decode_frame(
                    segment.outgoing_index, segment.outgoing_local_sec,
                    self._media_start_for(segment.outgoing_index), decoder,
                    scale=preview_scale),
                segment.outgoing_index)
            incoming = _to_canvas(
                self._decode_frame(
                    segment.clip_index, segment.local_sec,
                    self._media_start_for(segment.clip_index), decoder,
                    scale=preview_scale),
                segment.clip_index)
            if outgoing.shape != incoming.shape:
                raise ValueError(
                    "blend frame shape mismatch: clip "
                    f"{segment.outgoing_index} {tuple(outgoing.shape)} vs clip "
                    f"{segment.clip_index} {tuple(incoming.shape)} "
                    f"(master canvas {canvas_w}x{canvas_h})")
            frame = compose(segment, outgoing, incoming)
        else:
            # P1 (T066 review): a single, non-blend frame must also land on the
            # master canvas so overlays keep a constant size/position before,
            # during and after a transition (E10 / FR-E29). The render path
            # already reframes to the master, so this also tightens WYSIWYG.
            frame = _to_canvas(
                self._decode_frame(
                    segment.clip_index, segment.local_sec,
                    self._media_start_for(segment.clip_index), decoder,
                    scale=preview_scale),
                segment.clip_index)
        from .compositor import compose_overlays

        plan = self._cached_plan if self._cached_plan is not None else self.plan()
        video_frames = self._decode_video_overlays(
            segment.time_sec, decoder, preview_scale)
        return compose_overlays(
            frame, self.project, segment.time_sec,
            total_sec=plan.total_duration_sec,
            font_scale=preview_scale or 1.0,
            video_frames=video_frames)

    def _decode_video_overlays(self, time_sec: float, decoder,
                               scale: float | None) -> dict:
        """T073: decode the active muted CTA video overlays (bounded).

        Play-once semantics: the source time is
        ``source_start_sec + (t − start_sec)`` — each CTA plays its window
        once and never loops; past EOF the last decodable frame holds so the
        CTA stays visible. Decoding goes through the same bounded
        persistent-preview facade as the sources (LRU eviction), with the
        per-frame trimmer path as fallback; the queue is one frame per
        active CTA. Muted: no audio path exists for overlays (ADR-0009 §5).
        """
        timeline = getattr(self.project, "timeline", None)
        if timeline is None:
            return {}
        from .timeline import VideoTimelineItem
        from .trimmer import extract_segment

        out: dict = {}
        for it in timeline.items:
            if not isinstance(it, VideoTimelineItem):
                continue
            if time_sec < it.start_sec or time_sec >= it.end_sec:
                continue
            source_time = it.source_start_sec + (time_sec - it.start_sec)
            try:
                if decoder is not None:
                    frame = decoder.frame_at(it.path, source_time)
                else:
                    from .trimmer import probe

                    info = probe(it.path)
                    media = (info.duration_sec if info is not None
                             and info.duration_sec else 1e9)
                    step = 1.0 / max(1, self.profile.fps)
                    clamp = max(0.0, min(source_time,
                                         media - step))
                    frames = list(extract_segment(
                        it.path, clamp, step, fps=self.profile.fps,
                        scale=scale))
                    if not frames:
                        continue
                    frame = frames[0]
            except Exception:
                continue                     # bounded CTA is best-effort
            out[it.id] = frame
        return out

    def _media_start_for(self, clip_index: int) -> float:
        """ADR-0004 offset inside the source for `clip_index` (0 = start).

        Reads the persisted cut's `media_start_sec` (the automatic selection
        can begin a clip past t=0); falls back to the clip's manual offset and
        then 0. Preview and render must decode the SAME moment (FR-E11).
        """
        plan = self._cached_plan if self._cached_plan is not None else None
        if plan is not None:
            for cut in plan.cuts:
                if cut.index == clip_index:
                    return getattr(cut, "media_start_sec", 0.0) or 0.0
        return self.project.sources[clip_index].start_offset_sec

    def _plan_from_mix(self, mix_plan) -> Plan:
        """Convert an N-track `MixPlan` (plan_mix) to the Director `Plan`.

        The mix plan carries the exact cuts (renderer.Cut), transitions and
        fades that preview walked (persisted plan, FR-E11); converting here
        lets `render` walk the very same timeline frame by frame. `mix_plan`
        is duck-typed so renderer stays free of a mix_planner import cycle.
        """
        notes = tuple(getattr(mix_plan, "notes", ()))
        return Plan(
            project_name=self.project.name,
            cuts=tuple(mix_plan.cuts),
            transition_kind=mix_plan.transition_kind,
            transition_duration_sec=mix_plan.transition_duration_sec,
            total_duration_sec=float(mix_plan.total_duration_sec),
            overlaps=tuple(getattr(mix_plan, "overlaps", ()) or ()),
            transition_kinds=tuple(
                getattr(mix_plan, "transition_kinds", ()) or ()),
            bpm=getattr(mix_plan, "bpm", None),
            notes=notes,
            fade_in_sec=float(getattr(mix_plan, "fade_in_sec", 0.0)),
            fade_out_sec=float(getattr(mix_plan, "fade_out_sec", 0.0)),
            wipe_direction=getattr(mix_plan, "wipe_direction", "left-right"),
            fps=int(getattr(mix_plan, "fps", self.profile.fps)),
        )

    @staticmethod
    def _reframe(frame, profile: ExportProfile):
        """Fit a decoded frame to the profile's canvas (T034).

        FR-E10: the short (9:16) output is the center-crop of the 16:9 master;
        `reframing` on the profile decides contain (pillarbox/letterbox) vs
        center-crop. Resize is pure numpy (AGENTS.md: no cv2 at module level;
        the project avoids the cv2 dependency entirely).
        """
        import numpy as np

        h, w = frame.shape[:2]
        target_w, target_h = profile.width, profile.height
        if (w, h) == (target_w, target_h):
            return frame
        if profile.reframing == "center-crop":
            from .geometry import center_crop_box

            x, y, cw, ch = center_crop_box(w, h, target_w, target_h)
            cropped = frame[y:y + ch, x:x + cw]
            if (cw, ch) == (target_w, target_h):
                return cropped.copy()
            return _resize_nearest(cropped, target_w, target_h)
        # contain: scale to fit, center with black bars.
        from .geometry import contain_scale

        scale, off_x, off_y = contain_scale(w, h, target_w, target_h)
        out_w, out_h = max(1, int(w * scale)), max(1, int(h * scale))
        canvas = np.zeros((target_h, target_w, 3), dtype=np.uint8)
        scaled = frame if (out_w, out_h) == (w, h) \
            else _resize_nearest(frame, out_w, out_h)
        canvas[off_y:off_y + out_h, off_x:off_x + out_w] = scaled
        return canvas

    def render(
        self,
        out_dir: str | Path,
        profiles: list[ExportProfile] | None = None,
        *,
        cancel_event=None,
        on_progress=None,
        workers: int | None = None,
        beat_info: BeatInfo | None = None,
        mix_plan=None,
    ) -> RenderResult:
        """Render the project to one MP4 per profile (FR-E09) and publish.

        Walks every frame of the master (16:9) through `preview_frame` —
        preview == render (FR-E11) — streaming each into its FrameWriter
        (bounded memory, FR-E12). The short (9:16) output is the center-crop
        of the master (FR-E10). The master audio is mixed ONCE and muxed as
        AAC into every output. Each output is published atomically via
        `TempWorkspace.publish_all` (backup/rollback, T034). Cancellation is
        checked between frames (`cancel_event: threading.Event`) and progress
        is reported 0..100 through `on_progress(RenderEvent)`.

        `mix_plan` (an N-track `MixPlan` from `plan_mix`, ADR-0008) makes the
        master audio retime the qualified incoming tracks (phase-locked
        automix); when absent the mix falls back to the plain N-track bed
        (no retiming). Its `cuts` ARE the render timeline — preview and render
        reproduce the exact same cuts (persisted plan).

        Returns a RenderResult; a failed/cancelled job never leaves partial
        files and never truncates previous outputs.
        """
        from .audio import mix_master_audio
        from .encoder import FrameWriter
        from .formats import default_profiles
        from .hardware import detect

        if mix_plan is not None:
            # ADR-0008: the persisted N-track plan is the single source of
            # truth for the timeline (cuts, transitions, fades, fps) — the
            # same one preview walked (FR-E11, persisted plan).
            self._cached_plan = self._plan_from_mix(mix_plan)

        dest = Path(out_dir)
        profiles = list(profiles) if profiles is not None else default_profiles()
        if not profiles:
            raise ValueError("render requires at least one export profile")
        if mix_plan is not None:
            # The N-track plan carries the timeline; plan() would recompute it
            # (snapping from raw beats) and could diverge from what preview
            # showed. Use the plan's own fields directly.
            plan = self._plan_from_mix(mix_plan)
        else:
            plan = self.plan(beat_info)
        total = plan.total_duration_sec
        fps = plan.fps
        n_frames = max(1, math.ceil(total * fps))
        master_profile = profiles[0]   # FR-E10: short formats crop the master
        if master_profile.reframing != "pillarbox":
            # The master canvas must be the 16:9 reference; every other
            # profile derives from it (center-crop).
            master_profile = ExportProfile(
                name=master_profile.name, width=master_profile.width,
                height=master_profile.height, fps=master_profile.fps,
                codec=master_profile.codec, bitrate=master_profile.bitrate,
                audio_codec=master_profile.audio_codec,
                audio_bitrate=master_profile.audio_bitrate,
                reframing="pillarbox")

        caps = detect()
        codec = caps.encode_codec
        workspace = TempWorkspace()
        writers: list[FrameWriter] = []
        outputs: dict[str, Path] = {}
        # T052: the render decodes through the SAME persistent ffmpeg pipe as
        # the preview (one launch per source, sequential frames) instead of
        # T052/T055: the render decodes through the SAME persistent ffmpeg pipe
        # as the preview (one launch per source, sequential frames) instead of
        # spawning ffmpeg per frame — the per-frame launch path measured
        # ~427ms/frame; the pipe decodes ~60fps at 1080p. Full resolution
        # (scale=None): the master must stay pixel-exact for the export. The
        # pipe normalizes to the plan fps (T055) so a 24fps source renders a
        # smooth 30fps output (no slow-motion/jerky cadence, no EOF tail).
        from .preview import PreviewDecoderCache

        # T058: final render uses the platform decoder (VideoToolbox on this
        # Mac) with a decoder-local software fallback. GUI preview deliberately
        # stays software-only so scrub/teardown remains predictable.
        decoder_cache = PreviewDecoderCache(
            canvas=(master_profile.width, master_profile.height),
            fps=fps, hwaccel=caps.hwaccel,
            max_open=3)   # T073: transition + active CTA share the LRU
        try:
            # Master audio: mixed once (lossless PCM in the workspace) and
            # muxed as AAC into every MP4 (data-model, "Audio maestro" §5).
            master_wav = workspace.root / "master.wav"
            mix_master_audio(self.project, str(master_wav),
                             total_sec=total, target_lufs=-14.0,
                             true_peak_dbtp=-1.0, mix_plan=mix_plan)

            def _run_pass(active_codec: str) -> None:
                nonlocal writers, outputs
                writers = []
                outputs = {}
                for profile in profiles:
                    name = f"{_safe_name(self.project.name)}-{profile.name}.mp4"
                    writer = FrameWriter(
                        workspace.root / name, width=profile.width,
                        height=profile.height, fps=fps,
                        codec=active_codec, audio_wav=str(master_wav),
                        audio_codec=profile.audio_codec,
                        audio_bitrate=profile.audio_bitrate)
                    writers.append(writer)
                    outputs[name] = writer.tmp_path
                for i in range(n_frames):
                    if cancel_event is not None and cancel_event.is_set():
                        raise _RenderCancelled(frames=i)
                    t = i / fps
                    master = self._reframe(
                        self.preview_frame(t, decoder=decoder_cache),
                        master_profile)
                    for writer, profile in zip(writers, profiles):
                        frame = master if profile.name == master_profile.name \
                            else self._reframe(master, profile)
                        writer.write(frame)
                    if on_progress is not None:
                        on_progress(RenderEvent(
                            kind="progress",
                            progress=round(100.0 * (i + 1) / n_frames, 2)))
                for writer in writers:
                    writer.close()

            try:
                _run_pass(codec)
                used_codec = codec
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                # T031 retry: a hardware encoder that is announced but cannot
                # initialize (e.g. h264_vaapi on a GPU-less runner) kills the
                # pipe mid-write; re-run the whole pass with the software
                # fallback before reporting failure.
                for writer in writers:
                    writer.cancel()
                software = detect().software_fallback
                if software == codec:
                    raise
                _run_pass(software)
                used_codec = software
            published = workspace.publish_all(outputs, dest)
            return RenderResult(
                status="completed", outputs=tuple(str(p) for p in published),
                frames=n_frames, duration_sec=total, codec=used_codec)
        except _RenderCancelled as cancelled:
            for writer in writers:
                writer.cancel()
            return RenderResult(
                status="cancelled", frames=cancelled.frames,
                duration_sec=total, codec=codec)
        except Exception as exc:
            for writer in writers:
                writer.cancel()
            return RenderResult(
                status="failed", error=str(exc),
                duration_sec=total, codec=codec)
        finally:
            workspace.cleanup()
            decoder_cache.close()    # T052: reap the persistent pipes


class _RenderCancelled(Exception):
    """Internal: cancellation requested between frames (T033)."""

    def __init__(self, frames: int):
        super().__init__("render cancelled")
        self.frames = frames


def _safe_name(name: str) -> str:
    """Filesystem-safe version of the project name (FR-E09 filenames)."""
    safe = "".join(ch if (ch.isalnum() or ch in "-_.") else "-" for ch in name)
    return safe.strip("-.") or "project"


def _resize_nearest(src, out_w: int, out_h: int):
    """Nearest-neighbour resize in pure numpy (no cv2 dependency).

    Sufficient for the MVP reframe (scale/crop of BGR frames); the encoder
    pipe keeps the pixel work cheap and deterministic.
    """
    import numpy as np

    h, w = src.shape[:2]
    rows = (np.arange(out_h) * h // out_h).astype(np.int64)
    cols = (np.arange(out_w) * w // out_w).astype(np.int64)
    return src[rows][:, cols]
