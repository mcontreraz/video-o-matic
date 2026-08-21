"""Director (Phase 7): orchestrates trim → compose → overlay → mix → encode.

Shared by preview and final render (chroma-tv Pattern A, ADR-0002). Frames
stream through the Director — never buffer the full output — and the same
`preview_frame(time)` path used by the PySide6 GUI is what the render loop
walks frame by frame.

`plan()` is implemented now: it computes the timeline (clips, transition
windows, total duration) and, when the project asks for BPM sync, snaps cut
times to the detected beat grid.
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


class Director:
    """Single composition engine shared by preview and final render."""

    def __init__(self, project: Project, profile: ExportProfile):
        self.project = project
        self.profile = profile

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
        return Plan(
            project_name=project.name,
            cuts=tuple(cuts),
            transition_kind=project.transition.kind,
            transition_duration_sec=project.transition.duration_sec,
            total_duration_sec=round(total, 4),
            bpm=bpm,
            beat_count=len(beat_info.beats_sec) if beat_info is not None else 0,
            notes=tuple(notes),
        )

    # ------------------------------------------------------------------ #
    # Render / preview (Phase 7)
    # ------------------------------------------------------------------ #
    def preview_frame(self, time_sec: float):
        """Compose the frame at `time_sec` — shared by GUI preview and render."""
        raise NotImplementedError("Phase 7 — renderer.Director.preview_frame")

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
