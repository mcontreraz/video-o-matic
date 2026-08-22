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

from dataclasses import dataclass, field

from .models import BeatInfo, ExportProfile, Project


@dataclass(frozen=True)
class Cut:
    """One generated cut: which clip is active and at what timeline offset."""

    index: int                # index into Project.sources
    start_sec: float          # timeline start (after BPM snapping when enabled)
    duration_sec: float       # effective duration of this cut
    snapped: bool = False     # True when BPM snapping moved the cut time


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
        """Compute the cut timeline, snapping to beats when configured."""
        project = self.project
        notes: list[str] = []
        cuts: list[Cut] = []
        t = 0.0
        prev = 0.0

        for i, clip in enumerate(project.sources):
            start = t
            snapped = False
            if project.sync_to_bpm and beat_info is not None and beat_info.beats_sec:
                snapped_time = beat_info.snap(start)
                if abs(snapped_time - start) > 1e-6:
                    snapped = True
                start = snapped_time
            cuts.append(Cut(index=i, start_sec=round(start, 4),
                            duration_sec=clip.duration_sec, snapped=snapped))
            t = start + clip.duration_sec
            if snapped and start != prev:
                notes.append(f"clip {i + 1}: cut snapped from {prev:.2f}s to {start:.2f}s")
            prev = start

        # Recompute total from the last cut end.
        total = cuts[-1].start_sec + cuts[-1].duration_sec if cuts else 0.0

        bpm = beat_info.bpm if beat_info is not None and beat_info.bpm else None
        plan = Plan(
            project_name=project.name,
            cuts=tuple(cuts),
            transition_kind=project.transition.kind,
            transition_duration_sec=project.transition.duration_sec,
            total_duration_sec=round(total, 4),
            bpm=bpm,
            beat_count=len(beat_info.beats_sec) if beat_info is not None else 0,
            notes=tuple(notes),
            fade_in_sec=project.fade_in_sec,
            fade_out_sec=project.fade_out_sec,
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
        the outgoing's to its duration (last frame holds after C).

        Global edge fades (`fade_in_sec`/`fade_out_sec`, SC-E14) are reported
        as a 0..1 gain: `fade="in"` starts at 0 (black) at t=0 and reaches 1
        at t=fade_in; `fade="out"` is 1 at t=total−fade_out and 0 (black) at
        t=total. Overlapping fades (fade_in + fade_out > total) are rejected
        by Project.validate, so the two branches can never both be live.

        `time_sec` is clamped into [0, total] so preview scrubbing past the
        ends is safe; an empty plan raises ValueError.
        """
        if plan is None:
            plan = self._cached_plan if self._cached_plan is not None else self.plan()
        cuts = plan.cuts
        if not cuts or plan.total_duration_sec <= 0:
            raise ValueError("cannot resolve a segment: plan has no cuts")
        total = plan.total_duration_sec
        t = min(max(float(time_sec), 0.0), total)

        # Active cut: cuts abut sequentially, so the last cut whose start
        # precedes `t` is the active one.
        active = 0
        for i, c in enumerate(cuts):
            if c.start_sec <= t:
                active = i
            else:
                break
        cut = cuts[active]
        local = min(max(t - cut.start_sec, 0.0), cut.duration_sec)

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
                    outgoing_local = min(max(
                        t - cuts[i].start_sec, 0.0), cuts[i].duration_sec)
                    active = i + 1
                    local = min(max(
                        t - cuts[i + 1].start_sec, 0.0), cuts[i + 1].duration_sec)
                    break

        # Global edge fades (SC-E14): fade-out wins if the windows overlap
        # (fade_in + fade_out > total).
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
            outgoing_local_sec=outgoing_local,
            fade=fade,
            fade_progress=fade_progress,
        )

    # ------------------------------------------------------------------ #
    # Render / preview (Phase 7)
    # ------------------------------------------------------------------ #
    def preview_frame(self, time_sec: float):
        """Compose the frame at `time_sec` — shared by GUI preview and render.

        Segment resolution (T012) runs here first; frame decode/blend/overlay
        is assembled on top of the resolved segment in Phase 7 (T033).
        """
        segment = self.resolve_segment(time_sec)
        raise NotImplementedError(
            "Phase 7 — renderer.Director.preview_frame "
            f"(segment: clip={segment.clip_index} @ {segment.time_sec:.3f}s)"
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
