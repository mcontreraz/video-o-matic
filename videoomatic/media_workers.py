"""Background media/selection/render workers (T068 split of gui_impl)."""
from __future__ import annotations

import queue
import threading

from PySide6.QtCore import QThread, Signal

from .analysis import analyze_audio
from .gui_shared import (
    CACHE_DIR,
    DEFAULT_PROFILE,
    PREVIEW_SCALE,
    effective_fps,
)
from .models import BeatInfo, Project
from .trimmer import probe

class MediaWorker(QThread):
    """Background media jobs (source analysis + clip probing) — PR #16 review.

    The Qt thread never blocks: the worker owns librosa/ffprobe calls and
    posts results via signals. Analysis uses the persistent atomic cache
    (analysis.analyze_audio(cache_dir=...)), so repeats are cheap.
    """

    analysis_done = Signal(object)   # (generation, beats, bpm, error)
    probe_done = Signal(object)      # (generation, path, media_duration | None)
    frame_done = Signal(object)      # (generation, bgr_frame | None, error)

    def __init__(self):
        super().__init__()
        self._jobs: queue.Queue = queue.Queue()      # analysis/probe
        self._frame_jobs: queue.Queue = queue.Queue()  # frames: priority lane
        self._stop = threading.Event()
        self._preview_decoders = None       # T046: persistent-preview pipes

    def submit_analysis(self, generation: int, path: str):
        self._jobs.put({"kind": "analyze", "generation": generation, "path": path})

    def submit_probe(self, generation: int, path: str):
        self._jobs.put({"kind": "probe", "generation": generation,
                        "path": path})

    def submit_frame(self, generation: int, project_dict: dict,
                     playhead: float, beats: tuple, bpm: float | None,
                     exact: bool = False, ranges: tuple = (),
                     fps: int | None = None):
        # T046: `exact` decodes (scrub/pause/stop) use the accurate per-frame
        # path; playback ticks use the persistent ffmpeg pipe (ADR-0002).
        # P001b: `ranges` keep the preview plan == the selected highlights.
        # T050: frame jobs ride a priority lane so heavy jobs (selection/
        # analysis) never stall playback delivery.
        self._frame_jobs.put({"kind": "frame", "generation": generation,
                              "project_dict": project_dict, "playhead": playhead,
                              "beats": beats, "bpm": bpm, "exact": exact,
                              "ranges": tuple(ranges), "fps": fps})

    def request_shutdown(self):
        self._stop.set()
        self._jobs.put({"kind": "stop"})
        self._frame_jobs.put({"kind": "stop"})

    def shutdown(self):
        """Synchronous teardown for tests; product close is asynchronous."""
        self.request_shutdown()
        self.wait()       # never return while QThread is still alive

    def run(self):
        try:
            while not self._stop.is_set():
                # T050: BLOCK on the frame lane (the hot path during playback)
                # so a frame request is picked up the moment it arrives; the
                # analysis/probe lane is drained only when no frame is queued.
                try:
                    job = self._frame_jobs.get(timeout=0.2)
                except queue.Empty:
                    job = None
                if job is None:
                    try:
                        job = self._jobs.get_nowait()
                    except queue.Empty:
                        continue
                if job["kind"] == "stop":
                    continue
                if job["kind"] == "analyze":
                    generation = job["generation"]
                    try:
                        CACHE_DIR.mkdir(parents=True, exist_ok=True)
                        analysis = analyze_audio(job["path"], cache_dir=CACHE_DIR)
                        if analysis.bpm and len(analysis.beats_sec) >= 2:
                            self.analysis_done.emit(
                                (generation, analysis.beats_sec, analysis.bpm, None))
                        else:
                            self.analysis_done.emit((generation, (), None, None))
                    except Exception as exc:  # worker boundary: always report to Qt
                        self.analysis_done.emit((generation, (), None, str(exc)))
                elif job["kind"] == "probe":
                    try:
                        info = probe(job["path"])
                        media = info.duration_sec if info is not None else None
                        fps = info.fps if info is not None else None
                    except Exception:  # worker boundary: unprobeable → fallback shot
                        media = None
                        fps = None
                    self.probe_done.emit(
                        (job["generation"], job["path"], media, fps))
                elif job["kind"] == "frame":
                    # Master frame preview (T040/T042/T046): the SAME composition
                    # path the render uses — Director.preview_frame (resolve_segment
                    # → decode → composer.compose → overlays, FR-E11). Playback
                    # ticks feed it a persistent decoder (one ffmpeg pipe per
                    # source, ADR-0002); exact decodes (scrub/pause/stop) use the
                    # accurate per-frame extraction.
                    generation = job["generation"]
                    try:
                        from .formats import profile_by_name
                        from .persistence import project_from_dict
                        from .renderer import Director

                        project = project_from_dict(job["project_dict"])
                        profile = profile_by_name(DEFAULT_PROFILE)
                        director = Director(project, profile)
                        beats, bpm = job["beats"], job["bpm"]
                        beat_info = (BeatInfo(bpm=bpm or 0.0, beats_sec=beats,
                                              downbeats_sec=())
                                     if beats else None)
                        plan_fps = int(job.get("fps") or profile.fps)
                        plan = director.plan(beat_info,
                                             ranges=job.get("ranges", ()),
                                             fps=plan_fps)
                        director._cached_plan = plan
                        decoder = None
                        if not job.get("exact"):
                            if self._preview_decoders is None:
                                from .preview import PreviewDecoderCache
                                # T055/T056: normalize to the plan fps so a
                                # 24fps source plays with a uniform cadence.
                                self._preview_decoders = PreviewDecoderCache(
                                    scale=PREVIEW_SCALE, fps=plan_fps,
                                    max_open=3)   # overlap + active CTA
                            decoder = self._preview_decoders
                        # T050: the preview composes at half resolution (with a
                        # matching font scale) so playback stays fluid; the
                        # render path never passes a preview scale.
                        frame = director.preview_frame(
                            job["playhead"], decoder=decoder,
                            preview_scale=PREVIEW_SCALE)
                        videos = []
                        try:
                            from .compositor import overlay_geometries

                            h, w = frame.shape[:2]
                            videos = [g for g in overlay_geometries(
                                project, job["playhead"], (w, h),
                                font_scale=PREVIEW_SCALE)
                                if g["kind"] == "video"]
                        except Exception:
                            videos = []   # chrome is best-effort, not pixels
                        self.frame_done.emit(
                            (generation, frame, videos, None))
                    except Exception as exc:  # worker boundary: always report
                        self.frame_done.emit((generation, None, [], str(exc)))
        finally:
            if self._preview_decoders is not None:
                self._preview_decoders.close()
                self._preview_decoders = None


class SelectionWorker(QThread):
    """P001b/T050: ADR-0004 auto selection on its own thread.

    Runs the audio-scored highlight selection (`sample_clip` visual sampling
    spawns ffmpeg per source; the persistent cache makes repeats cheap). The
    selection NEVER shares the frame-decoding queue, so a heavy first-run
    selection cannot stall preview playback.
    """

    # (generation, ranges, indices, bpm_rows, error), where bpm_rows contains
    # (source_path, bpm|None, confidence) for every clip.
    selection_done = Signal(object)

    def __init__(self):
        super().__init__()
        self._jobs: queue.Queue = queue.Queue()
        self._stop = threading.Event()

    def submit(self, generation: int, project_dict: dict,
               candidate_indices: tuple):
        self._jobs.put((generation, project_dict, tuple(candidate_indices)))

    def request_shutdown(self):
        self._stop.set()
        self._jobs.put(None)

    def shutdown(self):
        """Synchronous teardown for tests; product close is asynchronous."""
        self.request_shutdown()
        self.wait()

    def run(self):
        while not self._stop.is_set():
            try:
                job = self._jobs.get(timeout=0.2)
            except queue.Empty:
                continue
            if job is None:
                break
            generation, project_dict, indices = job
            bpm_rows: tuple = ()
            try:
                from .clip_analysis import (
                    SelectionConfig, sample_clip, select_all_ranges,
                )
                from .persistence import project_from_dict

                project = project_from_dict(project_dict)
                analyses: list = []
                audio_analyses: list = []
                for clip in project.sources:
                    try:
                        analyses.append(sample_clip(
                            clip.source_path, cache_dir=CACHE_DIR))
                    except Exception:
                        # Visual and musical analysis degrade independently:
                        # a missing BPM backend must not discard valid frames.
                        analyses.append(None)
                    try:
                        audio_analyses.append(analyze_audio(
                            clip.source_path, cache_dir=CACHE_DIR))
                    except Exception:
                        audio_analyses.append(None)
                bpm_rows = tuple(
                    (clip.source_path,
                     (float(audio.bpm) if audio is not None and audio.bpm
                      else None),
                     (float(audio.tempo_confidence) if audio is not None
                      else 0.0))
                    for clip, audio in zip(project.sources, audio_analyses)
                )
                if not any(a is not None for a in analyses):
                    raise RuntimeError(
                        "no source could be sampled for selection")
                ranges = select_all_ranges(
                    project, analyses, audio_analyses=audio_analyses,
                    candidate_indices=indices,
                    config=SelectionConfig(audio_weight=0.35))
                self.selection_done.emit(
                    (generation, ranges, indices, bpm_rows, None))
            except Exception as exc:  # worker boundary: always report
                self.selection_done.emit(
                    (generation, (), indices, bpm_rows, str(exc)))


class RenderWorker(QThread):
    """Background N-track render job (T043, ADR-0001/0002).

    Runs `Director.render` off the Qt thread with a bounded job model: one
    job at a time, cancellation via `threading.Event`, progress 0..100 and
    final result/error posted through signals. The UI never blocks.
    """

    progress = Signal(float)             # 0..100
    finished_ok = Signal(object)         # RenderResult (outputs)
    failed = Signal(str)                 # error message
    cancelled = Signal()

    def __init__(self, project: Project, profiles: list | None = None,
                 out_dir: str | None = None, ranges: tuple = ()):
        super().__init__()
        self._project = project
        self._profiles = profiles
        self._out_dir = out_dir
        self._ranges = tuple(ranges)        # P001b: selected highlights
        self._cancel = threading.Event()

    def cancel(self):
        self._cancel.set()

    def run(self):
        from .formats import default_profiles
        from .renderer import Director

        profiles = self._profiles or default_profiles()
        out_dir = self._out_dir or self._project.output_dir or "output"
        director = Director(self._project, profiles[0])
        try:
            # N-track automix plan (ADR-0008): the persisted MixPlan drives
            # both the timeline and the phase-locked audio retiming.
            from .analysis import analyze_sources
            from .mix_planner import plan_mix

            try:
                analyses = analyze_sources(self._project)
            except ValueError:
                # ADR-0008 requires ≥2 musical sources for the tempo grid; a
                # single-source render still works (time-based, no retiming).
                analyses = ()
            # T058: preserve the source cadence. Artificial 60fps optical-flow
            # interpolation was CPU-bound and made 1080p renders impractical.
            render_fps = effective_fps(self._project, profiles[0].fps)
            mix_plan = plan_mix(self._project, analyses,
                                ranges=self._ranges,   # P001b: highlights
                                fps=render_fps)
            result = director.render(
                out_dir, profiles=profiles, mix_plan=mix_plan,
                cancel_event=self._cancel,
                on_progress=lambda ev: self.progress.emit(
                    ev.progress if ev.progress is not None else 0.0))
        except Exception as exc:  # worker boundary: always report to Qt
            self.failed.emit(str(exc))
            return
        if result.status == "cancelled":
            self.cancelled.emit()
        elif result.status == "completed":
            self.finished_ok.emit(result)
        else:
            self.failed.emit(result.error or "render failed")


