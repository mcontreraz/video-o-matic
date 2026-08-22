"""Director (Phase 7): orchestrates trim → compose → overlay → mix → encode.

Shared by preview and final render (chroma-tv Pattern A, ADR-0002). Frames
stream through the Director — never buffer the full output — and the same
`preview_frame(time)` path used by the PySide6 GUI is what the render loop
walks frame by frame.

`plan()` and `resolve_segment()` are implemented now: the former computes the
timeline (clips, transition windows, total duration) and snaps cut times to the
detected beat grid when the project asks for BPM sync; the latter maps any
timeline time to the active clip + blend progress (Phase C, T012).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .models import BeatInfo, ExportProfile, Project


@dataclass(frozen=True)
class Cut:
    """One generated cut: which clip is active and at what timeline offset."""

    index: int                # index into Project.sources
    start_sec: float          # timeline start (after BPM snapping when enabled)
    duration_sec: float       # effective duration of this cut
    snapped: bool = False     # True when BPM snapping moved the cut time
    media_duration_sec: float | None = None  # decodable source duration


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
    fps: int = 30                 # target fps (trimmer default) for last-frame clamp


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
    outgoing_index: int | None = None    # clip fading out, None when not blending
    outgoing_local_sec: float | None = None
    fade: str | None = None        # "in" | "out" | None (global edge fade)
    fade_progress: float | None = None   # 0..1 gain applied to the composed frame


class Director:
    """Single composition engine shared by preview and final render."""

    def __init__(self, project: Project, profile: ExportProfile):
        self.project = project
        self.profile = profile
        self._cached_plan: Plan | None = None

    # ------------------------------------------------------------------ #
    # Planning (implemented)
    # ------------------------------------------------------------------ #
    def plan(self, beat_info: BeatInfo | None = None) -> Plan:
        """Compute the cut timeline, snapping to beats when configured.

        Sequential timeline (FR-E04, hallazgo #1): cuts abut and **total always
        equals the sum of the source durations**. BPM snapping may move a cut
        off its content boundary; the deviation is redistributed into the
        effective durations so the invariant holds — the cut *before* the
        snapped boundary holds (delta > 0) or trims (delta < 0) by the delta,
        and the last cut absorbs the residual. Each hold/trim is recorded in
        `notes` so the frozen-frame decision is an explicit part of the plan.
        """
        project = self.project
        notes: list[str] = []
        total = project.total_duration_sec()
        starts: list[float] = []
        snapped_flags: list[bool] = []
        base = 0.0

        for i, clip in enumerate(project.sources):
            start = base
            snapped = False
            # The timeline origin is structural, not a musical cut: moving it
            # would create an initial gap and break sum(cut durations) == total.
            if (i > 0 and project.sync_to_bpm and beat_info is not None
                    and beat_info.beats_sec):
                snapped_time = beat_info.snap(start)
                if abs(snapped_time - start) > 1e-6:
                    snapped = True
                start = snapped_time
                if i and start < starts[-1]:
                    # Degenerate: the nearest beat would move the cut backward
                    # past the previous cut. Keep the boundary (zero-length cut
                    # surfaces) so the timeline stays ordered.
                    start = starts[-1]
                    notes.append(
                        f"clip {i + 1}: snap clamped to {start:.2f}s "
                        f"(nearest beat {snapped_time:.2f}s would overlap)")
            starts.append(round(start, 4))
            snapped_flags.append(snapped)
            if snapped:
                notes.append(f"clip {i + 1}: cut snapped from {base:.2f}s to {start:.2f}s")
            base = start + clip.duration_sec   # content end of this clip

        # Effective durations: contiguous cuts from each start to the next; the
        # last cut fills to the total, so Σ effective durations == Σ content
        # durations exactly (snap drift is redistributed, never added).
        durations = [starts[i + 1] - starts[i] for i in range(len(starts) - 1)]
        last = total - starts[-1]
        if last < 0:
            notes.append(
                f"clip {len(starts)}: duration clamped to 0 "
                f"(snap pushed start past the total)")
            last = 0.0
        durations.append(last)
        cuts = tuple(
            Cut(index=i, start_sec=starts[i], duration_sec=round(durations[i], 4),
                snapped=snapped_flags[i],
                media_duration_sec=project.sources[i].duration_sec)
            for i in range(len(starts))
        )

        bpm = beat_info.bpm if beat_info is not None and beat_info.bpm else None
        plan = Plan(
            project_name=project.name,
            cuts=cuts,
            transition_kind=project.transition.kind,
            transition_duration_sec=project.transition.duration_sec,
            total_duration_sec=round(total, 4),
            bpm=bpm,
            beat_count=len(beat_info.beats_sec) if beat_info is not None else 0,
            notes=tuple(notes),
            fade_in_sec=project.fade_in_sec,
            fade_out_sec=project.fade_out_sec,
            fps=self.profile.fps,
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
            if not math.isclose(candidate.start_sec, previous_end, abs_tol=1e-4):
                raise ValueError(
                    f"Plan.cuts[{position}] is not contiguous: "
                    f"start={candidate.start_sec!r}, expected={previous_end!r}"
                )
            previous_end = candidate.start_sec + candidate.duration_sec
        if not math.isclose(previous_end, plan.total_duration_sec, abs_tol=1e-4):
            raise ValueError(
                "Plan cuts do not cover total_duration_sec: "
                f"end={previous_end!r}, total={plan.total_duration_sec!r}"
            )
        total = plan.total_duration_sec
        t = min(max(float(time_sec), 0.0), total)

        fps = plan.fps
        last_frame_step = 1.0 / fps

        def _local(t_: float, cut: Cut) -> float:
            """Media time inside `cut`, clamped to a decodable frame."""
            media_duration = (cut.media_duration_sec
                              if cut.media_duration_sec is not None
                              else self.project.sources[cut.index].duration_sec)
            decodable_duration = min(cut.duration_sec, media_duration)
            return min(max(t_ - cut.start_sec, 0.0),
                       max(decodable_duration - last_frame_step, 0.0))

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
            outgoing_index=outgoing_index,
            outgoing_local_sec=(round(outgoing_local, 6)
                                if outgoing_local is not None else None),
            fade=fade,
            fade_progress=fade_progress,
        )

    # ------------------------------------------------------------------ #
    # Render / preview (Phase 7)
    # ------------------------------------------------------------------ #
    def preview_frame(self, time_sec: float):
        """Compose the frame at `time_sec` — shared by GUI preview and render.

        Segment resolution (T012) runs here first; the pixel composition is
        `composer.compose(segment, outgoing_frame, incoming_frame)` — the pure
        path that runs the transition blend and the global fade gain (SC-E03/
        SC-E14) and that render will reuse frame by frame (ADR-0001 Pattern A).
        What remains for Phase 7 (T033) is the *decode* of the two source
        frames from `SegmentState` and the overlay/mix/encode wiring.
        """
        segment = self.resolve_segment(time_sec)
        raise NotImplementedError(
            "Phase 7 — renderer.Director.preview_frame: frame decode pending "
            "(composition path: composer.compose on "
            f"clip={segment.clip_index} @ {segment.time_sec:.3f}s)"
        )

    def render(self, writer, cancel_event=None, workers: int | None = None) -> dict:
        """Walk every frame through preview_frame and stream to `writer`.

        `writer` is a FrameWriter (encoder pipe); `cancel_event` is a
        threading.Event checked between frames. `workers` defaults to the
        host's detected parallelism (hardware.detect) and drives the parallel
        segment pre-processing (decode/trim per source). Returns a
        RenderResult dict.
        """
        from .hardware import detect

        workers = workers or detect().parallel_workers
        raise NotImplementedError(
            f"Phase 7 — renderer.Director.render (workers={workers})"
        )
