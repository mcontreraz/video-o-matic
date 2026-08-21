# ADR-0001: Core architecture — chroma-tv patterns without the chroma domain

- **Status**: Accepted
- **Date**: 2026-07-25 (with the discovery document)
- **Last amended**: 2026-08-21 (BPM core as pipeline STEP 0)
- **Reference**: chroma-tv ADR-0001 (`chroma-tv/docs/ADR-0001-architecture.md`)

## Context

video-o-matic is an **automatic, BPM-synced music-video mix compiler**: given N
input videos and a music track, it detects the BPM, extracts a configurable
duration from each clip, sequences them with transitions aligned to the beat
grid, applies text/logo overlays, mixes voice-over, and exports in 16:9
(YouTube) and 9:16 (TikTok/Shorts). The MVP is **CLI-first**; a GUI lands in
Phase 2 (see ADR-0002).

The architecture inherits proven patterns from chroma-tv, a desktop
corner-pinning video editor (OpenCV + Tkinter + FFmpeg) whose ADR-0001 records
a raw-frame-pipe pipeline, hardware encoding, a shared Director, atomic
persistence and transactional publication.

## Decision

- **Language**: Python 3.11+, single `videoomatic/` package.
- **Frame pipeline**: raw OpenCV → FFmpeg subprocess pipe. **No moviepy, no
  PyAV** — the raw pipe gives full control with no abstraction overhead.
- **Director pattern**: one `Director` shared by preview and final render, so
  preview and output can never diverge.
- **Persistence**: versioned atomic JSON — write `.tmp`, `fsync`, `os.replace`
  (temp → rename). Media outputs publish transactionally the same way.
- **Encoding**: FFmpeg pipe → `h264_videotoolbox` on macOS (quality priority
  `-prio_speed 0`, software fallback `-allow_sw 1`, ~12 Mbps at 1080p30),
  retrying through `libx264` CRF 18 when VideoToolbox is unavailable.

### Multi-platform acceleration (amended 2026-08-21)

video-o-matic is **multi-platform**: macOS (Apple Silicon + Intel), Windows and
Linux. A single discovery module (`hardware.py`) detects the host at runtime
and picks the best FFmpeg path from **what FFmpeg actually exposes** (encoder
and hwaccel lists), never from hardcoded GPU assumptions:

- **macOS**: `videotoolbox` hwaccel decode + `h264_videotoolbox` /
  `hevc_videotoolbox` encode.
- **Windows**: `d3d11va` hwaccel; `h264_nvenc` (NVIDIA) → `h264_amf` (AMD) →
  `h264_qsv` (Intel) → `libx264` (+ HEVC equivalents).
- **Linux**: `vaapi` hwaccel; `h264_nvenc` → `h264_vaapi` → `libx264`
  (+ HEVC equivalents).
- Every chain ends in a software encoder, so renders work on any machine;
  `hardware.resolve_codec()` maps a macOS-specific preference in a profile to
  the best available equivalent on other platforms.
- `parallel_workers = min(cores, 8)` drives segment pre-processing and batch
  jobs on every platform.
- `python -m videoomatic doctor` prints the detected capabilities.

### Apple Silicon acceleration (amended 2026-08-21)

The target machine is a MacBook Pro M1 Pro (8–10-core CPU, unified memory,
dedicated H.264/HEVC hardware codecs). The pipeline exploits it as follows:

- **Hardware decode**: sources decode with `-hwaccel videotoolbox`
  (`h264_videotoolbox` / `hevc_videotoolbox` decoders). Decoding N sources is
  the usual pipeline bottleneck; the M1's video engine offloads it from the CPU.
- **Hardware encode**: final render uses `h264_videotoolbox` (`-prio_speed 0`,
  `-allow_sw 1`); an optional `hevc_videotoolbox` export profile gives smaller
  files at the same quality.
- **Avoid CPU round-trips**: `-hwaccel_output_format videotoolbox` keeps frames
  in hardware surfaces through scale/format conversion where filters support
  it; the M1's unified memory makes surface copies cheap anyway.
- **Multi-core composition**: the performance cores run parallel segment
  pre-processing (decode/trim per source via multiprocessing) and parallel
  batch jobs (bounded by core count); per-frame blending stays vectorized
  numpy (Accelerate-backed).
- **Composition stays CPU**: the blend/overlay math is simple and
  Accelerate-backed numpy is already fast on the M1. Metal GPU compute is
  deferred until a real need (e.g. smart subject-tracking reframing)
  justifies it — do not overpromise GPU composition.
- **Upscaling**: `INTER_LANCZOS4` / `INTER_CUBIC` for camera views and crops.
- **Worker model**: daemon worker + bounded two-frame queue (drops stale
  frames instead of blocking the UI) — chroma-tv Pattern D.
- **CLI-first**: `python -m videoomatic validate|analyze|plan|render|batch`.
- **Multi-format export**: render once at 16:9 as the canonical master; the
  9:16 export center-crops to 607×1080 and scales to 1080×1920 (warn the user
  that side content is lost).
- **BPM core (amended 2026-08-21)**: automatic BPM/beat detection
  (`bpm.py`, librosa preferred, aubio fallback) is pipeline STEP 0; when
  `Project.sync_to_bpm` is set, generated cut times snap to the detected beat
  grid. The same `BeatInfo` drives the GUI beat ruler.
- **Multi-platform (amended 2026-08-21)**: host discovery via `hardware.py`
  selects the per-platform FFmpeg codec/hwaccel chain with a software
  fallback; `parallel_workers` derives from the core count (see the
  "Multi-platform acceleration" section below).

## What we do NOT carry from chroma-tv

- Corner-pinning and chroma-key detection (chroma-tv's core domain; video-o-matic
  has no green screens).
- Tkinter GUI — superseded by ADR-0002 (PySide6).
- Batch profile assignment (video-o-matic has a different batch model: one
  project per mix, N sources per project).

## Consequences

### Positive

- One language, one codebase; every heavy pattern is already proven in
  chroma-tv and portable.
- Preview and render share one composition implementation.
- Interrupted writes or failed renders can never corrupt stored projects or
  previously published media.
- BPM-synced cuts are deterministic and testable (Director.plan + BeatInfo.snap).

### Trade-offs

- Frame composition stays CPU-bound (numpy/Accelerate); source **decode** and
  final **encode** are offloaded to the M1's dedicated video engine.
- The 9:16 export loses side content by design.
- Non-standard codecs and variable framerates require an ffprobe pre-pass and
  normalization to 30 fps in the trimmer.

## Revisit when

- A requirement forces moviepy/PyAV (e.g. exotic filters) or GPU composition.
- Output resolution/aspect ratio must become user-configurable at render time.
- Browser-only deployment becomes a requirement (see ADR-0002 "Revisit when").
- Smart subject-tracking reframing becomes a product requirement → revisit the
  Metal/GPU-composition deferral (M1 Neural Engine / Metal Performance Shaders).
