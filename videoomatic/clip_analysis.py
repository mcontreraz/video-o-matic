"""Sparse clip metrics + sampler (T002/T003, ADR-0004).

Pure functions over grayscale float32 [0,1] frames (T002). The sparse sampler
(T003) decodes a source at low resolution via an FFmpeg rawvideo pipe, builds
the `ClipAnalysis` envelopes with bounded memory, and caches the result
atomically.

**numpy is imported lazily inside each function** (AGENTS.md import rule), so
merely importing this module never requires numpy; type annotations use
``TYPE_CHECKING``. All 3-channel inputs are assumed **BGR** (same convention as
cv2 and the rawvideo pipe contract ``pix_fmt=bgr24``).

MVP gate (ADR-0007): black/exposure, freeze/motion and blur. Scene boundaries,
audio-driven scoring and semantic quality are post-MVP (P001).
"""

from __future__ import annotations

import functools
import hashlib
import math
import queue
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Sequence

from .models import ClipAnalysis, ClipConfig, ClipRegion, SelectedClipRange, ValidationError
from .persistence import (
    atomic_write,
    clip_analysis_from_dict,
    clip_analysis_to_dict,
    read_json,
)
from .trimmer import probe

if TYPE_CHECKING:  # pragma: no cover - static checking only
    import numpy as np

# Bump this when metric formulas/thresholds change so analysis caches built
# with an older version are invalidated (ADR-0004 §7: analyzer_version).
METRICS_VERSION = "t002-1"
# Bump when the sampling strategy changes (interval, scale, refinement).
SAMPLER_VERSION = "t003-2"  # cache interpretation change: sample_interval_sec

# Versioned metric thresholds (ADR-0004 §5) — not hidden mutable preferences.
# Chosen so synthetic tests are unambiguous; real tuning happens later against
# the acceptance corpus (bump METRICS_VERSION when tuning).
DARK_THRESHOLD = 0.05          # pixels below this luminance count as near-black
HIGHLIGHT_THRESHOLD = 0.98     # pixels above this count as clipped/overexposed
FREEZE_MOTION_THRESHOLD = 1e-4  # mean abs diff below this = frozen/static
DARK_VISUAL_BOUND_THRESHOLD = 0.9  # dark_ratio above this = unusable lead/tail
BOUNDARY_MOTION_THRESHOLD = 0.05   # motion peak above this = scene candidate


@functools.lru_cache(maxsize=1)
def _ffmpeg_version() -> str:
    """FFmpeg version for the cache key (backend identity, ADR-0004 §7)."""
    try:
        out = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=10)
        first = out.stdout.splitlines()[0] if out.stdout else "unknown"
        parts = first.split()
        return parts[2] if len(parts) > 2 else "unknown"
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return "unknown"


def analyzer_version(config: SampleConfig | None = None) -> str:
    """Cache-relevant analyzer identity (ADR-0004 §7).

    Includes metric/sampler versions, a deterministic signature of the
    effective `SampleConfig` and the FFmpeg backend version — a change in any
    of them invalidates cached analysis.
    """
    cfg = config or SampleConfig()
    cfg_sig = hashlib.sha256(
        f"{cfg.max_long_edge}|{cfg.interval_sec}|"
        f"{cfg.refine_window_sec}|{cfg.refine_rate_fps}".encode()
    ).hexdigest()[:12]
    return (f"clip-{METRICS_VERSION}-sampler-{SAMPLER_VERSION}"
            f"-cfg-{cfg_sig}-ffmpeg-{_ffmpeg_version()}")


def to_gray(frame: "np.ndarray") -> "np.ndarray":
    """Convert a frame to float32 [0,1] luminance.

    Accepts 2D (already gray) or 3D (H, W, 3|4) arrays in **BGR order**;
    4-channel inputs use the first three channels. uint8 input is scaled by
    1/255; float input is assumed to be already in [0,1] (never silently
    re-scaled). Other unsigned widths (e.g. uint16) are out of contract —
    the sampler produces uint8. No cv2.
    """
    import numpy as np  # lazy: AGENTS.md import rule

    arr = np.asarray(frame)
    if arr.ndim == 2:
        gray = arr.astype(np.float32)
        return gray / 255.0 if arr.dtype.kind == "u" else gray
    bgr = arr[..., :3].astype(np.float32)
    if arr.dtype.kind == "u":
        bgr = bgr / 255.0
    # Rec.601 luma with BGR weights — same result as
    # cv2.cvtColor(..., COLOR_BGR2GRAY): B*0.114 + G*0.587 + R*0.299.
    return bgr[..., 0] * 0.114 + bgr[..., 1] * 0.587 + bgr[..., 2] * 0.299


def mean_luminance(gray: "np.ndarray") -> float:
    """Mean luminance in [0,1]. Low values indicate dark/black frames."""
    import numpy as np  # lazy: AGENTS.md import rule

    return float(np.mean(gray))


def dark_ratio(gray: "np.ndarray", threshold: float = DARK_THRESHOLD) -> float:
    """Fraction of near-black pixels in [0,1] (black lead-in rejection)."""
    import numpy as np  # lazy: AGENTS.md import rule

    return float(np.mean(gray < threshold))


def clipped_highlight_ratio(gray: "np.ndarray",
                            threshold: float = HIGHLIGHT_THRESHOLD) -> float:
    """Fraction of clipped/overexposed pixels in [0,1] (exposure rejection)."""
    import numpy as np  # lazy: AGENTS.md import rule

    return float(np.mean(gray > threshold))


def frame_difference(prev_gray: "np.ndarray", curr_gray: "np.ndarray") -> float:
    """Mean absolute frame difference — motion energy in [0,1]."""
    import numpy as np  # lazy: AGENTS.md import rule

    return float(np.mean(np.abs(curr_gray - prev_gray)))


def is_frozen(prev_gray: "np.ndarray", curr_gray: "np.ndarray",
              threshold: float = FREEZE_MOTION_THRESHOLD) -> bool:
    """True when consecutive frames are effectively static (freeze rejection)."""
    return frame_difference(prev_gray, curr_gray) < threshold


def laplacian_variance(gray: "np.ndarray") -> float:
    """Variance of the discrete Laplacian — sharpness/blur metric.

    High values mean sharp edges; flat images approach ~0. Pure numpy
    (4-neighbour Laplacian via slicing) — no cv2 required. Frames with any
    dimension < 3 have an empty interior and are reported as 0.0 (no texture
    ⇒ no sharpness), never NaN.
    """
    import numpy as np  # lazy: AGENTS.md import rule

    g = gray.astype(np.float64)
    if g.shape[0] < 3 or g.shape[1] < 3:
        return 0.0
    inner = g[1:-1, 1:-1]
    lap = (4.0 * inner
           - g[:-2, 1:-1] - g[2:, 1:-1]
           - g[1:-1, :-2] - g[1:-1, 2:])
    return float(np.var(lap))


def frame_pair_metrics(prev_frame: "np.ndarray", curr_frame: "np.ndarray") -> "dict[str, float | bool]":
    """Composite metrics for one sampled frame pair (used by T003 envelopes).

    Returns scalar values (floats plus a bool `frozen`) so they can feed
    `ClipAnalysis` envelopes. Both frames must share the same shape.
    """
    prev = to_gray(prev_frame)
    curr = to_gray(curr_frame)
    return {
        "luminance": mean_luminance(curr),
        "dark_ratio": dark_ratio(curr),
        "highlight_ratio": clipped_highlight_ratio(curr),
        "motion": frame_difference(prev, curr),
        "frozen": is_frozen(prev, curr),
        "sharpness": laplacian_variance(curr),
    }


# --------------------------------------------------------------------------- #
# T003 — sparse FFmpeg sampler + atomic cache (ADR-0004)
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class SampleConfig:
    """Sampling parameters (versioned via SAMPLER_VERSION for the cache)."""

    max_long_edge: int = 320     # analysis resolution cap (ADR-0004 §3)
    interval_sec: float = 0.25   # coarse sampling interval (250 ms)
    refine_window_sec: float = 0.5  # denser sampling around boundary candidates
    refine_rate_fps: int = 10    # dense rate inside refinement windows


def _scale_filter(width: int, height: int, max_long_edge: int) -> tuple[str, int, int]:
    """ffmpeg scale expression + expected output (w, h) with even dims.

    The cap applies to the **long** edge: `max(out_w, out_h) <= max_long_edge`
    (review PR #3). Aspect is preserved; dims are kept even.
    """
    if width >= height:  # landscape: long edge is the width
        out_w = min(width, max_long_edge)
        out_w = max(2, out_w - (out_w % 2))
        out_h = max(2, round(out_w * height / width / 2) * 2)
        return f"scale={out_w}:-2", out_w, out_h
    # portrait: long edge is the height
    out_h = min(height, max_long_edge)
    out_h = max(2, out_h - (out_h % 2))
    out_w = max(2, round(out_h * width / height / 2) * 2)
    return f"scale=-2:{out_h}", out_w, out_h


class _SamplingTimeout(Exception):
    """Raised when an ffmpeg rawvideo pipe exceeds its deadline."""


def _run_frame_pipe(cmd: list[str], out_w: int, out_h: int, deadline_sec: float,
                    on_frame: "Callable[[int, np.ndarray], None]") -> tuple[int, str]:
    """Run a rawvideo pipe, calling `on_frame(index, bgr)` per complete frame.

    Timeout-safe, **portable** and leak-free (review PR #3): a daemon reader
    thread drains stdout into a bounded queue; the main loop consumes with
    `queue.get(timeout=...)` so the wall-clock deadline holds without
    `select()`/non-blocking pipes (not portable to Windows). stderr goes to a
    temp file (cannot deadlock). On timeout the process is `terminate()`d,
    then `wait(timeout=10)`, then `kill()` as a last resort.

    **No reader-thread leak**: every `put` is bounded by `timeout=0.25` and
    re-checks an `abort` event, so a full queue at deadline cannot strand the
    reader; EOF is delivered via an `eof` event (the main loop drains any
    queued frames once EOF is seen).

    Returns `(returncode, stderr_text)`; raises `_SamplingTimeout` on deadline.
    """
    import numpy as np  # lazy: AGENTS.md import rule

    with tempfile.TemporaryFile() as errf:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf)
        frame_bytes = out_w * out_h * 3
        frames: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=4)
        abort = threading.Event()
        eof = threading.Event()

        def _put(frame: "np.ndarray") -> bool:
            """Queue a frame; False when aborted (never blocks forever)."""
            while not abort.is_set():
                try:
                    frames.put(frame, timeout=0.25)
                    return True
                except queue.Full:
                    continue
            return False

        def _reader() -> None:
            # Blocking reads live only in this daemon thread; the main loop
            # never blocks longer than its queue timeout.
            try:
                buf = b""
                while not abort.is_set():
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        break
                    buf += chunk
                    while len(buf) >= frame_bytes:
                        frame = np.frombuffer(buf[:frame_bytes], dtype=np.uint8)
                        buf = buf[frame_bytes:]
                        if not _put(frame.reshape(out_h, out_w, 3)):
                            return
            finally:
                eof.set()

        threading.Thread(target=_reader, daemon=True).start()
        deadline = time.monotonic() + deadline_sec
        index = 0
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _SamplingTimeout()
                try:
                    item = frames.get(timeout=min(0.25, remaining))
                except queue.Empty:
                    if eof.is_set():
                        # drain whatever the reader already queued
                        while True:
                            try:
                                item = frames.get_nowait()
                            except queue.Empty:
                                break
                            on_frame(index, item)
                            index += 1
                        break
                    continue
                on_frame(index, item)
                index += 1
        except _SamplingTimeout:
            abort.set()
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            raise
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            proc.kill()
            proc.wait()
        errf.seek(0)
        stderr = errf.read().decode(errors="replace").strip()
    return proc.returncode, stderr


def _sample_coarse(source: Path, config: SampleConfig,
                   info) -> tuple[list[float], list[float], list[float], list[float], list[str]]:
    """Coarse sparse pass → (times, motion, dark_ratio, sharpness, warnings)."""
    import numpy as np  # lazy: AGENTS.md import rule

    scale, out_w, out_h = _scale_filter(info.width, info.height, config.max_long_edge)
    fps = 1.0 / config.interval_sec
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(source),
        "-vf", f"{scale},fps={fps:.4f}",
        "-pix_fmt", "bgr24", "-f", "rawvideo", "-",
    ]

    times: list[float] = []
    motion: list[float] = []
    dark: list[float] = []
    sharp: list[float] = []
    warnings: list[str] = []
    prev: list["np.ndarray | None"] = [None]

    def on_frame(i: int, frame: "np.ndarray") -> None:
        gray = to_gray(frame)
        dark.append(dark_ratio(gray))
        sharp.append(laplacian_variance(gray))
        if prev[0] is None:
            motion.append(0.0)
        else:
            motion.append(frame_difference(to_gray(prev[0]), gray))
        prev[0] = frame
        times.append(round(i * config.interval_sec, 3))

    deadline_sec = max(30.0, info.duration_sec * 2.0 + 30.0)
    try:
        rc, stderr = _run_frame_pipe(cmd, out_w, out_h, deadline_sec, on_frame)
    except _SamplingTimeout:
        warnings.append("sampling timed out; partial results")
        rc, stderr = None, ""
    if rc:
        if not times:
            raise RuntimeError(f"ffmpeg sampling failed ({source}): {stderr[:300]}")
        warnings.append(f"decode failure (rc={rc}): {stderr[:300]}")
    elif stderr:
        warnings.append(f"decode warnings: {stderr[:300]}")
    return times, motion, dark, sharp, warnings


def _visual_bounds(dark: list[float], times: list[float], duration_sec: float,
                   interval_sec: float, warnings: list[str]) -> tuple[float, float]:
    """First/last usable (non-near-black) bounds, bucket-aligned (review PR #3).

    The end is the **end of the last usable sample's bucket**
    (`last + interval_sec`, clamped to the source duration) so a fully usable
    clip reports its complete range instead of losing the final interval.
    """
    usable = [t for t, d in zip(times, dark) if d < DARK_VISUAL_BOUND_THRESHOLD]
    if not usable:
        warnings.append("no usable (non-black) visual content found")
        return 0.0, duration_sec
    start = usable[0]
    end = min(usable[-1] + interval_sec, duration_sec)
    return start, end


def _refine_boundaries(source: Path, config: SampleConfig, info,
                       times: list[float], motion: list[float]) -> tuple[float, ...]:
    """Dense re-sampling around motion peaks → scene-boundary candidates.

    Heuristic candidates only: scene *scoring* remains post-MVP (P001). The
    dense pass replaces coarse samples inside each window, so peak positions
    are not quantized to the coarse grid.
    """
    scale, out_w, out_h = _scale_filter(info.width, info.height, config.max_long_edge)
    candidates = [
        t for i, t in enumerate(times)
        if 0 < i < len(motion) - 1
        and motion[i] > BOUNDARY_MOTION_THRESHOLD
        and motion[i] >= motion[i - 1] and motion[i] >= motion[i + 1]
    ]
    refined_peaks: list[float] = []
    for t0 in candidates:
        lo = max(0.0, t0 - config.refine_window_sec)
        hi = t0 + config.refine_window_sec
        cmd = [
            "ffmpeg", "-v", "error",
            "-ss", f"{lo:.3f}", "-to", f"{hi:.3f}", "-i", str(source),
            "-vf", f"{scale},fps={config.refine_rate_fps}",
            "-pix_fmt", "bgr24", "-f", "rawvideo", "-",
        ]
        # Boundaries are optional heuristics: a failed/timed-out window is
        # skipped, never fatal. Same timeout-safe pipe as the coarse pass.
        dense_motion: list[float] = []
        prev: list["np.ndarray | None"] = [None]

        def on_frame(i: int, frame: "np.ndarray") -> None:
            if prev[0] is not None:
                dense_motion.append(frame_difference(to_gray(prev[0]), to_gray(frame)))
            prev[0] = frame

        try:
            rc, _ = _run_frame_pipe(cmd, out_w, out_h, deadline_sec=10.0, on_frame=on_frame)
        except _SamplingTimeout:
            continue
        except OSError:  # pragma: no cover - ffmpeg vanished between passes
            return tuple()
        if rc != 0:
            continue  # window failed → skip
        for j in range(1, len(dense_motion) - 1):
            if (dense_motion[j] > BOUNDARY_MOTION_THRESHOLD
                    and dense_motion[j] >= dense_motion[j - 1]
                    and dense_motion[j] >= dense_motion[j + 1]):
                refined_peaks.append(round(lo + j / config.refine_rate_fps, 3))
    return tuple(sorted(set(refined_peaks)))


def _fast_fingerprint(path: Path) -> str:
    """Cheap identity fingerprint: resolved path + size + mtime_ns.

    ADR-0004 §7 fast key; content-hash confirmation is a later refinement.
    """
    stat = path.stat()
    raw = f"{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _cache_path(cache_dir: Path, fingerprint: str, version: str) -> Path:
    return cache_dir / f"clip-{fingerprint[:16]}-{version}.json"


def _load_cached(path: Path) -> ClipAnalysis | None:
    """Read + validate a cache entry; corrupt/mismatched → miss (never fails)."""
    data = read_json(path)
    if data is None:
        return None
    try:
        analysis = clip_analysis_from_dict(data)
        analysis.validate()
        return analysis
    except (KeyError, TypeError, ValueError, ValidationError):
        return None


def sample_clip(source: str | Path, config: SampleConfig | None = None,
                cache_dir: str | Path | None = None) -> ClipAnalysis:
    """Sparse-sample a source and build a validated `ClipAnalysis`.

    - Decodes at ≤ `max_long_edge` px via an FFmpeg rawvideo pipe; frames
      stream one at a time (memory is bounded regardless of source size).
    - Coarse pass every `interval_sec`; dense refinement around motion peaks.
    - Decode problems become `warnings`; unreadable sources raise.
    - `cache_dir` enables the atomic cache (fast key + analyzer version).
    """
    src = Path(source)
    if not src.is_file():
        raise FileNotFoundError(f"source not found: {src}")
    config = config or SampleConfig()
    info = probe(src)
    if info is None:
        raise FileNotFoundError(f"cannot probe source (ffprobe unavailable?): {src}")

    fingerprint = _fast_fingerprint(src)
    version = analyzer_version(config)
    if cache_dir is not None:
        cache_path = _cache_path(Path(cache_dir), fingerprint, version)
        cached = _load_cached(cache_path)
        if cached is not None:
            return cached

    times, motion, dark, sharp, warnings = _sample_coarse(src, config, info)
    if not times:
        raise RuntimeError(f"no frames decoded from {src} (decode failed?)")
    visual_start, visual_end = _visual_bounds(dark, times, info.duration_sec,
                                               config.interval_sec, warnings)
    scene_boundaries = _refine_boundaries(src, config, info, times, motion)
    if not info.has_audio:
        warnings.append("source has no audio stream (audible bounds set to full range)")

    analysis = ClipAnalysis(
        source_fingerprint=fingerprint,
        analyzer_version=version,
        duration_sec=info.duration_sec,
        audible_start_sec=0.0,
        audible_end_sec=info.duration_sec,
        visual_start_sec=visual_start,
        visual_end_sec=visual_end,
        scene_boundaries_sec=scene_boundaries,
        motion_envelope=tuple(motion),
        sharpness_envelope=tuple(sharp),
        luminance_envelope=tuple(dark),  # dark_ratio is the luminance-quality signal
        warnings=tuple(warnings),
        sample_interval_sec=config.interval_sec,  # T004 review: cadence travels with analysis
    )
    analysis.validate()

    if cache_dir is not None:
        atomic_write(cache_path, clip_analysis_to_dict(analysis))
    return analysis

# --------------------------------------------------------------------------- #
# T004 — candidate generation + scoring (ADR-0004 §1/§4/§5)
# --------------------------------------------------------------------------- #

# Bump when scoring weights/formulas change so persisted plans stay comparable.
SELECTION_VERSION = "t004-2"

# Versioned scoring weights (ADR-0004 §5) — not hidden mutable preferences.
W_VISUAL_ACTIVITY = 0.35
W_SHARPNESS_EXPOSURE = 0.20
W_SCENE_BOUNDARY = 0.15
W_AUDIO_ACTIVITY = 0.15   # P001a: fed by the musical-audio onset density (× audio_weight)
W_TEMPORAL_STABILITY = 0.15

EXCLUSION_DARK_RATIO = 0.9       # mean dark_ratio above this → hard exclusion
EXCLUSION_FROZEN_FRACTION = 0.5  # frozen-sample fraction above this → hard exclusion
MOTION_ACTIVE_REF = 0.1          # mean |frame diff| considered fully active
SHARPNESS_REF = 0.1              # laplacian variance considered sharp
LOW_CONFIDENCE_RATIO = 0.25      # best confidence below this → fallback
GRID_STEP_SEC = 1.0              # regular fallback grid step
BOUNDARY_TOLERANCE_SEC = 0.3     # scene boundary within this of start → bonus
ONSET_DENSITY_REF = 2.0          # onsets/sec considered fully musical (P001a)
PHRASE_BOUNDARY_BONUS = 0.15     # phrase boundary inside the window (P001a)


@dataclass(frozen=True)
class SelectionConfig:
    """Candidate/scoring parameters (versioned). `duration_sec` is NOT part of
    the config — the function argument is the single source of truth (P1 #1).

    `audio_weight` (P001a): how much the musical-audio interest (onset density
    from `AudioAnalysis.onsets_sec`, with a phrase-boundary bonus) contributes
    to the candidate ranking. 0.0 = visual-only (legacy behavior).
    """

    grid_step_sec: float = GRID_STEP_SEC
    boundary_tolerance_sec: float = BOUNDARY_TOLERANCE_SEC
    audio_weight: float = 0.0

    def __post_init__(self) -> None:
        # P1 #3: an invalid config must never hang the automix.
        for name, value in (("grid_step_sec", self.grid_step_sec),
                            ("boundary_tolerance_sec", self.boundary_tolerance_sec),
                            ("audio_weight", self.audio_weight)):
            if not math.isfinite(value) or value < 0:
                raise ValidationError(f"SelectionConfig.{name} must be finite and >= 0")
        if self.grid_step_sec <= 0:
            raise ValidationError("SelectionConfig.grid_step_sec must be > 0")


def _env_window(analysis: ClipAnalysis, start_sec: float,
                duration_sec: float) -> tuple[int, int]:
    """Envelope index window [i0, i1) for a time range.

    P1 #4: uses `analysis.sample_interval_sec` (the cadence the sampler
    actually used) instead of a module-level magic constant.
    """
    interval = analysis.sample_interval_sec
    i0 = max(0, round(start_sec / interval))
    i1 = min(len(analysis.motion_envelope),
             round((start_sec + duration_sec) / interval) + 1)
    return i0, i1


def _mean(values: tuple[float, ...]) -> float:
    return sum(values) / len(values) if values else 0.0


def _std(values: tuple[float, ...]) -> float:
    if len(values) < 2:
        return 0.0
    m = _mean(values)
    return (sum((v - m) ** 2 for v in values) / len(values)) ** 0.5


def _score_range(analysis: ClipAnalysis, config: SelectionConfig,
                 start_sec: float, duration_sec: float,
                 audio=None
                 ) -> tuple[float, float, float, float, float, float,
                            tuple[str, ...]]:
    """Score one candidate range → normalized components (P1 review #6).

    Returns (visual, sharp_expo, scene, stability, audio, confidence, reasons)
    — the weighted total is computed by the caller for ranking/score, so the
    `ClipRegion` components keep their real semantics (P1 #2). `audio` is the
    optional `AudioAnalysis` feeding the P001a musical-interest component.
    Hard exclusions are recorded in `reasons` and make the candidate
    ineligible in `generate_candidates`, never just cheaper (P1 #4 PR #4).
    """
    i0, i1 = _env_window(analysis, start_sec, duration_sec)
    motion = analysis.motion_envelope[i0:i1]
    dark = analysis.luminance_envelope[i0:i1]
    sharp = analysis.sharpness_envelope[i0:i1]
    if not motion:
        return 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, ("empty envelope range",)

    mean_motion = _mean(motion)
    mean_dark = _mean(dark)
    mean_sharp = _mean(sharp) if sharp else 0.0
    frozen_frac = sum(1 for m in motion if m < FREEZE_MOTION_THRESHOLD) / len(motion)

    reasons: list[str] = []
    if mean_dark > EXCLUSION_DARK_RATIO:
        reasons.append(f"excluded: dark ({mean_dark:.2f})")
    if frozen_frac > EXCLUSION_FROZEN_FRACTION:
        reasons.append(f"excluded: frozen ({frozen_frac:.2f})")

    visual = min(1.0, mean_motion / MOTION_ACTIVE_REF)
    sharp_expo = min(1.0, mean_sharp / SHARPNESS_REF) * (1.0 - mean_dark)
    scene = 1.0 if any(abs(b - start_sec) <= config.boundary_tolerance_sec
                       for b in analysis.scene_boundaries_sec) else 0.0
    # Temporal stability: quality persists, but a static image is not rewarded.
    stability = 0.0 if mean_motion < 1e-3 else max(0.0, 1.0 - _std(motion) / (mean_motion + 1e-9))
    audio_score = _audio_interest(audio, start_sec, duration_sec)

    expected = round(duration_sec / analysis.sample_interval_sec) + 1
    coverage = min(1.0, len(motion) / max(1, expected))
    confidence = coverage * (0.8 if analysis.warnings else 1.0)

    reasons.append(
        f"score={_weighted_total(visual, sharp_expo, scene, stability,
                                 audio_score, config.audio_weight):.3f} "
        f"conf={confidence:.2f}")
    return (visual, sharp_expo, scene, stability, audio_score,
            confidence, tuple(reasons))


def _weighted_total(visual: float, sharp_expo: float, scene: float,
                    stability: float, audio: float = 0.0,
                    audio_weight: float = 0.0) -> float:
    """Weighted total used for ranking and SelectedClipRange.score.

    P001a: the musical-audio component contributes `W_AUDIO_ACTIVITY * audio`
    when `audio_weight > 0` (config opt-in); otherwise the audio budget stays
    redistributed to visual activity (legacy behavior).
    """
    if audio_weight > 0:
        return (W_VISUAL_ACTIVITY * visual
                + W_SHARPNESS_EXPOSURE * sharp_expo
                + W_SCENE_BOUNDARY * scene
                + W_TEMPORAL_STABILITY * stability
                + W_AUDIO_ACTIVITY * audio * audio_weight)
    return ((W_VISUAL_ACTIVITY + W_AUDIO_ACTIVITY) * visual
            + W_SHARPNESS_EXPOSURE * sharp_expo
            + W_SCENE_BOUNDARY * scene
            + W_TEMPORAL_STABILITY * stability)


def _audio_interest(audio, start_sec: float, duration_sec: float) -> float:
    """Normalized musical-audio interest of a window (P001a).

    Onset density (count / duration, scaled by `ONSET_DENSITY_REF`) plus a
    small bonus when a phrase boundary falls inside the window. Pure and
    deterministic over `AudioAnalysis.onsets_sec` / `phrase_boundaries_sec`.
    """
    if audio is None:
        return 0.0
    onsets = getattr(audio, "onsets_sec", ()) or ()
    count = sum(1 for t in onsets if start_sec - 1e-6 <= t
                <= start_sec + duration_sec + 1e-6)
    density = count / duration_sec if duration_sec > 0 else 0.0
    score = min(1.0, density / ONSET_DENSITY_REF)
    phrases = getattr(audio, "phrase_boundaries_sec", ()) or ()
    if any(start_sec - 1e-6 <= t <= start_sec + duration_sec + 1e-6
           for t in phrases):
        score = min(1.0, score + PHRASE_BOUNDARY_BONUS)
    return score


def _candidate_starts(analysis: ClipAnalysis, config: SelectionConfig,
                      duration_sec: float) -> list[float]:
    """Deterministic candidate start times (ADR-0004 §4).

    P1 #2 (PR #4): candidates are restricted to ranges that fit **completely
    inside the visual bounds** [visual_start_sec, visual_end_sec] (not just the
    file), so a scene boundary before the usable start is never selected. The
    regular fallback grid starts at the visual start.
    """
    lo = max(0.0, analysis.visual_start_sec)
    hi = min(analysis.duration_sec, analysis.visual_end_sec) - duration_sec
    if hi < lo - 1e-6:
        return []  # no range fits inside the visual bounds

    starts: set[float] = set()
    # 1) strong scene boundaries inside the usable window
    for b in analysis.scene_boundaries_sec:
        if lo - 1e-6 <= b <= hi + 1e-6:
            starts.add(round(b, 3))
    # 2) sustained motion/activity rises inside the usable window
    env = analysis.motion_envelope
    for i in range(1, len(env)):
        if env[i] > env[i - 1] + 1e-4 and env[i] > 0.02:
            t = round(i * analysis.sample_interval_sec, 3)
            if lo - 1e-6 <= t <= hi + 1e-6:
                starts.add(t)
    # 3) regular fallback grid
    t = lo
    while t <= hi + 1e-6:
        starts.add(round(t, 3))
        t += config.grid_step_sec
    return sorted(starts)


def generate_candidates(analysis: ClipAnalysis, duration_sec: float, *,
                        config: SelectionConfig | None = None,
                        audio=None) -> tuple[ClipRegion, ...]:
    """T004 contract: pure, ranked candidate regions (ADR-0004 §1, P1 #5).

    Separates observations → candidates → decision: this returns the ranked
    eligible `ClipRegion` candidates with **real component semantics**
    (visual/audio/stability/confidence — P1 review #6); the decision
    (`SelectedClipRange`) is chosen from this ranking by `select_clip_range`,
    whose `candidate_index` references the position here (stable for a future
    "choose another moment"). `audio` (P001a) feeds the musical-interest
    component when `SelectionConfig.audio_weight > 0`. The weighted total is
    recomputed by the decision layer via `_score_range` (P1 review #6).
    """
    analysis.validate()  # P1 review #6: reject non-finite/implausible payloads
    if not math.isfinite(duration_sec) or duration_sec <= 0:
        raise ValidationError("duration_sec must be a finite, positive number")
    if duration_sec > analysis.duration_sec + 1e-6:
        raise ValidationError(
            f"source too short: {analysis.duration_sec:.2f}s < requested {duration_sec:.2f}s"
        )
    config = config or SelectionConfig()

    ranked = []
    for start in _candidate_starts(analysis, config, duration_sec):
        visual, sharp_expo, scene, stability, audio_score, conf, reasons = \
            _score_range(analysis, config, start, duration_sec, audio)
        total = _weighted_total(visual, sharp_expo, scene, stability,
                                audio_score, config.audio_weight)
        ranked.append((total, conf, -start, start, reasons,
                       visual, audio_score, scene, stability))
    ranked.sort(key=lambda c: (c[0], c[1], c[2]), reverse=True)

    regions: list[ClipRegion] = []
    for (total, conf, _, start, reasons, visual, audio_score,
         scene, stability) in ranked:
        if any(r.startswith("excluded") for r in reasons):
            continue  # P1 #2 (PR #4): hard exclusions make a candidate ineligible
        regions.append(ClipRegion(
            start_sec=round(start, 3),
            end_sec=round(start + duration_sec, 3),
            visual_score=round(visual, 4),
            audio_score=round(audio_score, 4),
            stability_score=round(stability, 4),
            confidence=round(conf, 4),
            reasons=reasons,
        ))
    return tuple(regions)


def _earliest_usable(analysis: ClipAnalysis, duration_sec: float) -> float:
    """Fallback start (ADR-0004 §8).

    Earliest start inside the visual bounds when one fits; otherwise **0.0**
    (never a range that starts before the usable content and ends after it —
    P1 review #6). Callers add a distinct reason explaining which case.
    """
    lo = max(0.0, analysis.visual_start_sec)
    hi = min(analysis.duration_sec, analysis.visual_end_sec) - duration_sec
    if hi >= lo - 1e-6:
        return lo
    return 0.0


def select_clip_range(analysis: ClipAnalysis, duration_sec: float, *,
                      clip_index: int = 0,
                      config: SelectionConfig | None = None,
                      strict: bool = False,
                      candidate_index: int = 0,
                      audio=None) -> SelectedClipRange:
    """Choose the best eligible range of exactly `duration_sec` (ADR-0004 §4/§5).

    Decision layer over `generate_candidates` (P1 #5): picks the top ranked
    eligible region (`candidate_index` = position in the ranking) and reports
    the **weighted total** as `score` (P1 review #6). `candidate_index > 0`
    (P001a) selects the N-th ranked highlight — the "otro momento" contract;
    `audio` feeds the musical-interest component when the config opts in.
    Never shortens the
    requested duration (raises when the source cannot fit it). With no
    eligible candidate or low confidence, falls back per ADR-0004 §8 with a
    distinct reason; `strict` raises instead (P1 #2 PR #4: a hard exclusion can
    never be accepted silently).
    """
    analysis.validate()
    if not math.isfinite(duration_sec) or duration_sec <= 0:
        raise ValidationError("duration_sec must be a finite, positive number")
    if duration_sec > analysis.duration_sec + 1e-6:
        raise ValidationError(
            f"source too short: {analysis.duration_sec:.2f}s < requested {duration_sec:.2f}s"
        )
    if clip_index < 0:
        raise ValidationError("clip_index must be >= 0")
    config = config or SelectionConfig()

    regions = generate_candidates(analysis, duration_sec, config=config,
                                  audio=audio)
    if regions:
        # P001a: `candidate_index` picks the N-th highlight ("otro momento");
        # beyond the available candidates we fall back to the BEST one with an
        # explicit reason instead of clamping to a worse highlight.
        requested = max(int(candidate_index), 0)
        if requested >= len(regions):
            index = 0
            beyond = (f"candidate #{requested} beyond ranking, using best",)
        else:
            index = requested
            beyond = ()
        region = regions[index]
        if region.confidence >= LOW_CONFIDENCE_RATIO:
            visual, sharp_expo, scene, stability, audio_score, conf, _ = \
                _score_range(analysis, config, region.start_sec, duration_sec,
                             audio)
            reasons = region.reasons + beyond
            if index > 0 and not beyond:
                reasons = reasons + (f"candidate #{index} (otro momento)",)
            return SelectedClipRange(
                clip_index=clip_index,
                start_sec=region.start_sec,
                duration_sec=duration_sec,
                automatic=True,
                candidate_index=index,
                score=round(_weighted_total(visual, sharp_expo, scene,
                                            stability, audio_score,
                                            config.audio_weight), 4),
                reasons=reasons,
            )

    # Fallback per ADR-0004 §8: earliest usable inside bounds, or 0.0 when no
    # complete visual range exists (P1 review #6 — distinct reason).
    start = _earliest_usable(analysis, duration_sec)
    visual, sharp_expo, scene, stability, audio_score, conf, reasons = \
        _score_range(analysis, config, start, duration_sec, audio)
    if start == 0.0 and analysis.visual_start_sec > 1e-6:
        fb = "fallback: no complete visual range within bounds, start at 0.0"
    else:
        fb = "fallback: no eligible candidate, earliest usable range"
    reasons = reasons + (fb,)
    if strict:
        raise ValidationError(f"no eligible range found for {duration_sec:.2f}s (strict mode)")
    return SelectedClipRange(
        clip_index=clip_index,
        start_sec=round(start, 3),
        duration_sec=duration_sec,
        automatic=True,
        candidate_index=0,
        score=round(_weighted_total(visual, sharp_expo, scene, stability,
                                    audio_score, config.audio_weight), 4),
        reasons=reasons,
    )


def select_all_ranges(project, analyses: Sequence[ClipAnalysis], *,
                      audio_analyses: Sequence | None = None,
                      candidate_indices: Sequence[int] | None = None,
                      config: SelectionConfig | None = None,
                      strict: bool = False) -> tuple:
    """Per-source ADR-0004 ranges for the whole project (P001a).

    Honoring each clip's `selection_mode`: **fixed** clips mirror
    `start_offset_sec`/`duration_sec` exactly; **auto** clips run the
    deterministic scorer, with `candidate_indices[i]` selecting the N-th
    highlight ("otro momento") and `audio_analyses[i]` feeding the P001a
    musical-interest component. Returns one `SelectedClipRange` per source.
    """
    from .models import SelectedClipRange  # lazy: avoids import chains

    config = config or SelectionConfig()
    indices = tuple(candidate_indices or ())
    ranges: list = []
    for i, clip in enumerate(project.sources):
        if i >= len(analyses) or analyses[i] is None:
            continue                        # unprobeable/undecodable source
        audio = None
        if audio_analyses is not None and i < len(audio_analyses):
            audio = audio_analyses[i]
        if clip.selection_mode == "fixed":
            start = clip.start_offset_sec
            if start < 0 or start + clip.duration_sec \
                    > analyses[i].duration_sec + 1e-6:
                if strict:
                    raise ValidationError(
                        f"fixed range for clip {i} does not fit the source")
                continue
            ranges.append(SelectedClipRange(
                clip_index=i, start_sec=start,
                duration_sec=clip.duration_sec, automatic=False,
                score=0.0,
                reasons=("fixed offset (selection_mode=fixed)",)))
            continue
        idx = indices[i] if i < len(indices) else 0
        ranges.append(select_clip_range(
            analyses[i], clip.duration_sec, clip_index=i,
            config=config, audio=audio, candidate_index=idx, strict=strict))
    return tuple(ranges)


def select_clip_range_for_config(analysis: ClipAnalysis, clip: ClipConfig, *,
                                 clip_index: int = 0,
                                 strict: bool = False) -> SelectedClipRange:
    """`selection_mode`-aware selection (T005, ADR-0004 §2/§4).

    - **fixed** always wins: the range mirrors `start_offset_sec` /
      `duration_sec` exactly (`automatic=False`) — the offset float is copied
      **unmodified** (no quantization here; P1 review #5); raises if it does
      not fit or the inputs are not finite.
    - **auto** delegates to the deterministic scorer; when the scorer falls
      back (low confidence) and a manual offset is set and fits, the manual
      offset is used as the fallback (ADR-0004 §2: "in auto it is the
      fallback"). The decision stays **automatic=True** — `automatic=False` is
      reserved for a honored fixed offset (P1 review #5); the fallback origin
      is expressed in `reasons`.
    """
    for name, value in (("start_offset_sec", clip.start_offset_sec),
                        ("duration_sec", clip.duration_sec)):
        if not math.isfinite(value):
            raise ValidationError(f"ClipConfig.{name} must be finite")
    if not math.isfinite(analysis.duration_sec):
        raise ValidationError("ClipAnalysis.duration_sec must be finite")
    if clip_index < 0:
        raise ValidationError("clip_index must be >= 0")

    duration = clip.duration_sec
    if clip.selection_mode == "fixed":
        start = clip.start_offset_sec  # exact copy — no quantization here (P1)
        if start < 0 or start + duration > analysis.duration_sec + 1e-6:
            raise ValidationError(
                f"fixed range [{start:.3f}, {start + duration:.3f}) does not fit "
                f"source duration {analysis.duration_sec:.3f}s"
            )
        result = SelectedClipRange(
            clip_index=clip_index,
            start_sec=start,
            duration_sec=duration,
            automatic=False,
            score=0.0,
            reasons=("fixed offset (selection_mode=fixed)",),
        )
        result.validate()
        return result

    rng = select_clip_range(analysis, duration, clip_index=clip_index, strict=strict)
    offset = clip.start_offset_sec
    if (any("fallback" in r for r in rng.reasons)
            and 0.0 <= offset
            and offset + duration <= analysis.duration_sec + 1e-6):
        rng = SelectedClipRange(
            clip_index=clip_index,
            start_sec=offset,
            duration_sec=duration,
            automatic=True,  # auto-mode decision stays automatic (P1 review #5)
            score=rng.score,
            reasons=rng.reasons + ("manual offset fallback (auto + low confidence)",),
        )
    rng.validate()
    return rng
