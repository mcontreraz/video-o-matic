# video-o-matic — Discovery & Architecture Document

- **Date**: 2026-07-25
- **Reference project**: chroma-tv (ADR-0001)
- **Status**: MVP implemented; Phase J accepted, pending implementation
- **GUI decision**: ADR-0002 — PySide6 (Qt) desktop GUI (2026-08-21, amended
  2026-08-25); required target is a two-column editor (left Controls/Videos tabs,
  right persistent preview/transport/timeline) with a streaming decoder, not one
  FFmpeg launch per frame. T046 (2026-08-25) implements the streaming preview:
  `preview.PersistentFrameDecoder` (one ffmpeg pipe per source, software-only,
  LRU of 2 for transitions) served through `Director.preview_frame`, with
  preview audio from the active source on the wall-clock playhead; T049
  (2026-08-25) implements the two-column Controls/Videos + persistent preview
  workspace layout. Web UI and Tkinter remain rejected.
- **Audio decision**: ADR-0003 — sample-accurate, high-fidelity automix with
  deterministic analysis/planning and Pedalboard/Rubber Band DSP (2026-08-21)
- **Clip-selection decision**: ADR-0004 — automatically choose usable source
  regions without adding mandatory controls (2026-08-21)
- **Tempo-sync decision**: ADR-0005 — explicit BPM ratio, sample-accurate phase
  lock and beat-to-beat drift correction (2026-08-21)
- **Overlay decision**: ADR-0006 — WYSIWYG floating PNG and text overlays with
  normalized placement, direct selection/drag (PNG resize), and preview == render
  (2026-08-21, amended 2026-08-25). T047/T048 (2026-08-25) implement interactive
  editing of both PNGs (add/list/remove, drag + resize handle) and text (free
  drag via `text_anchor`/`text_x`/`text_y`, legacy `text_position` presets
  migrated to the equivalent free placement) directly on the preview, with
  GUI-only selection chrome; preview == render holds for both asset types.
- **Clip duration**: ADR-0007's 5s shot cap is superseded in the editor (T051,
  2026-08-26): clips default to the FULL source duration and each clip has a
  per-clip duration control; the `shot_duration` helper keeps the historical
  ADR-0007 policy for unprobeable fallbacks.
- **Render cadence/performance**: T058 (2026-08-26) removes the CPU-heavy
  optical-flow “Smooth motion (60 fps)” mode. Export preserves the uniform
  source cadence from T056 and the persistent final-render decoder requests
  the platform hwaccel (VideoToolbox on macOS), retrying in software if
  initialization fails before the first frame. Interactive preview remains
  software-decoded for predictable scrub and teardown.
- **Compressed-audio priming**: T059 (2026-08-26) rebases decoded segments
  before padding and clamps the final master to its exact 48 kHz sample clock.
  Opus/AAC priming or discard padding therefore cannot shorten the WAV by a
  millisecond and falsely fail transactional publication.
- **Render retry/BPM visibility**: T062 (2026-08-26) treats `QThread.finished`
  as the render-worker lifecycle boundary, so cancellation can be followed by
  another render without a race. Per-source cached analysis now reaches the
  Videos list as BPM plus confidence instead of being discarded after
  automatic highlight selection.
- **BPM fallback transition**: T061 (2026-08-26) separates phase qualification
  from the user's transition choice. Failed/out-of-policy beatmatch performs no
  retiming and is never labelled synchronized, but render still honors the kind
  and duration selected in Controls; only `cut` produces a dry cut.
- **Auto Cue**: T063 (2026-08-26) places automatic source cue-in/cue-out at the
  detected audible bounds. Half of the configured transition is reserved on
  each adjacent source, so the master subtracts `transition × (N−1)` and both
  songs are genuinely active across the whole crossfade. Fixed ranges bypass
  Auto Cue and remain sample-exact user instructions.
- **BPM derivation**: T064 (2026-08-26) calculates tempo from the median real
  inter-beat interval (`60 / seconds_per_beat`) instead of displaying the
  backend hypothesis verbatim. Half/double-time candidates are folded into
  90–180 BPM and the beat grid is expanded/decimated consistently. Analysis
  schema `e-5` invalidates cached half-tempo values.
- **Default mix length**: T065 (2026-08-27) initializes new GUI projects with a
  20-second crossfade, the tested perceptible Auto Cue mix length. Persisted
  projects retain their configured value and the GUI still clamps it for short
  sources.
- **Vocal-safe Auto Cue**: T074 (2026-08-27) replaces the fixed `-45 dB`/`0.3 s`
  edge-silence policy with a conservative `-55 dBFS`/`0.5 s` default
  (`analysis.SILENCE_NOISE_DB` / `SILENCE_MIN_DUR_SEC`). A soft a-cappella intro
  at `-50 dBFS` is preserved (the cue anchors to the first audible sample, never
  snaps to the first detected beat, so pre-beat vocal material is never trimmed),
  interior pauses are kept, `fixed` ranges stay exact, and a (near-)silent clip
  falls back to its full range. The analysis schema bumped to `e-6`, invalidating
  previously cached bounds.
  - **Range-aware silence (PR #40 review P1)**: the full silence span set is now
    stored (`AudioAnalysis.silence_intervals`) and `audible_bounds_in_range(...)`
    trims silence *inside the selected sub-range*, not only at file edges, so an
    interior fragment whose cue-in lands in silence is cleaned. A failed ffprobe
    or absent BPM backend degrades to a full-range low-confidence analysis
    (P3 / FR-E39) instead of raising. Schema bumped to `e-7`.
- **Timeline navigation**: T060 (2026-08-26) keeps the automatic plan read-only
  but makes its purpose explicit: V shows clip order/duration, A shows source
  audio, ruler marks show beats, and the playhead line controls preview seek.
  Its horizontal scrollbar is always visible, accepts wheel/trackpad input on
  either axis, and follows playback so long sequences remain reachable.
- **ADR-0009 temporal contract (T067)**: `timeline.py` defines stable-id
  `TimelineSpan` + typed `TextTimelineItem`/`ImageTimelineItem`/`VideoTimelineItem`
  and per-boundary `TransitionCue` (`auto|manual`, kind, overlap). `Project.timeline`
  is the optional editable-intent layer; `timeline_from_project`/`overlay_config_from_timeline`
  migrate the legacy `OverlayConfig`/`TransitionConfig` without changing the rendered
  frame (pixel-parity test). `TransitionConfig` stays the AutoMix default; a `manual`
  cue wins on its boundary. No GUI/chroma wiring yet (T068–T073).
- **T068 (REFACTOR)**: `gui_impl.py` (2197 lines) split into `gui_shared.py` (Qt-free
  constants + pure helpers), `timeline_widget.py` (TimelineWidget + TimelineScrollArea),
  `master_preview.py` (MasterPreview), `media_workers.py` (MediaWorker/SelectionWorker/
  RenderWorker).   `MainWindow` stays in `gui_impl.py` as controller and re-exports the
  moved names — mechanical move only, 578 tests green (PR #43, merged).
- **T069 (COMPOSITOR)**: `videoomatic/compositor.py` is the shared multilayer
  path `Director.preview_frame` and the render loop use (ADR-0001 Pattern A).
  `Layer` (frozen) models each overlay with time activation, z-order and payload;
  `build_layers(project)` migrates the `OverlayConfig` text + image set into
  layers; `compose_overlays` drives the same `overlays` pixel primitives in
  z-order. Shared geometry (`overlays.image_rect` / `overlays.text_rect`, surfaced
  via `overlay_geometries`) is the single source for both render and the
  `MasterPreview` chrome/hit-test, so the selection box hugs the rendered overlay
  (FR-E29 / SC-E29). `overlays.render_overlay_frame` now delegates to the
  compositor. 578 tests green.
- **Review follow-ups (post-merge fixes for T067/T069)**: addressed the P1/P2
  findings from the PR reviews. (T067) `transition_for_boundary` now honors a
  `manual` cue over an `auto` cue on the same boundary, and `Timeline.validate`
  enforces a single cue per boundary (deterministic resolution); `VideoTimelineItem`
  carries the full FR-E37 contract — normalized rect `x/y/width` (width in
  `(0,1]`), `opacity`, `source_start_sec` — with validation + (de)serialization;
  `overlay_config_from_timeline` no longer masks `start_sec/end_sec == 0.0` as
  `None`; persistence is strict for *present* timelines — a present but mistyped
  (`[]`, `"broken"`, `42`) or corrupt timeline surfaces (an empty `{}` is a valid
  empty timeline), while only true absence (`None`) tolerates to legacy `None`.
  (T069) `compose_overlays` orders **all** active layers by one global `z_order`
  across text/image/(future) video, and copies the input frame so the caller is
  never mutated. New tests cover every finding; suite 598 green.
- **Phase J delivered (T070–T073, ADR-0009)**: the multilayer timeline is the
  product's editable model — video/transition/overlay lanes on the shared Plan
  clock with selection, body drag (duration preserved) and edge handles (FR-E32),
  viewport-only zoom under cursor (Cmd/Ctrl+wheel), plain-wheel scroll and Fit
  (FR-E30); the Timeline is materialized for legacy projects without changing
  their rendered output (`ImageTimelineItem.unbounded` keeps always-on images).
  Per-boundary `TransitionCue`s (kind + overlap, auto/manual) replace the global
  centered window for Phase J plans: the incoming clip's content starts `overlap`
  seconds before the junction, the window `[start[i+1], end[i]]` plays real
  content on both sides, and the plan total discounts each window exactly once
  (FR-E34) — visual composition, the audio crossfade and the preview audition
  share that single window; manual cues survive AutoMix recalculation
  byte-for-byte (SC-E32); overlaps that do not fit both clips are rejected at
  validation and capped at min(duration) − 1 frame by the GUI (ADR-0009 §3).
  The preview transport auditions overlaps with a bounded 2-player queue at
  equal-power gains coherent with the cue (T072); qualified-tempo boundaries are
  labeled render-only. Muted play-once chroma CTAs (T073) key on hue+saturation
  (luma-independent — limited-range greens key away), spill suppression on the
  key channel, bounded persistent decode (LRU 3: transition + active CTA) and
  WYSIWYG chrome/move/resize from the shared `overlay_geometries`. Legacy
  projects without a Timeline keep the historical sequential plan byte-for-byte;
  time stretching and chroma on musical sources remain out of scope.
- **MVP scope**: ADR-0008 — N source-video tracks are automatically beatmatched and
  phase-locked; the separate BGM concept is removed (2026-08-23). ADR-0007's
  single-BGM audio scope is superseded.

### Documents

- [ADR-0001 — Core architecture](ADR-0001-core-architecture.md) (chroma-tv patterns without the chroma domain)
- [ADR-0002 — PySide6 (Qt) desktop GUI](ADR-0002-gui-pyside6.md) (Tkinter and web
  UI rejected; two-column Controls/Videos + preview workspace and persistent
  streaming preview required)
- [ADR-0003 — High-fidelity audio automix](ADR-0003-high-fidelity-audio-automix.md)
  (Mixxx-inspired analysis/planning, sample clock, Pedalboard/Rubber Band DSP,
  loudness and license gate)
- [ADR-0004 — Automatic usable clip regions](ADR-0004-automatic-usable-clip-regions.md)
  (sparse clip analysis, deterministic range selection and simple UX)
- [ADR-0005 — BPM ratio and phase lock](ADR-0005-bpm-phase-lock-and-tempo-ratio.md)
  (target/source ratio, downbeat anchors, variable-tempo mapping and safe fallback)
- [ADR-0006 — WYSIWYG floating PNG overlays](ADR-0006-wysiwyg-floating-overlays.md)
  (ImageOverlay list plus freely positioned text, interactive add/select/drag/
  resize, normalized placement, and structural preview == render)
- [ADR-0007 — MVP scope freeze](ADR-0007-mvp-scope-freeze.md)
  (historical single-BGM scope; superseded for audio/product contract)
- [ADR-0008 — N-track musical automix MVP](ADR-0008-n-track-automix-mvp.md)
  (source tracks are the music; constant-tempo phase lock and linked A/V are MVP)
- [ADR-0009 — Multilayer timeline and chroma overlays](ADR-0009-multilayer-timeline-and-chroma-overlays.md)
  (accepted Phase J, pending: temporal layers, per-boundary overlap and CTA chroma)

---

## 1. What is video-o-matic?

An automatic video mix compiler. Given N input video files, it extracts a configurable
duration from each, sequences them with transitions, applies text and logo overlays,
mixes intro/outro voice-over, and exports one 16:9 master by default. A 9:16
TikTok/Shorts profile remains available when requested explicitly (T053).

**Focused on music videos**: automatic BPM/beat detection (`bpm.py`, STEP 0) drives
the cut grid — generated cuts snap to detected beats when `sync_to_bpm` is set, and
the GUI draws the beat ruler from the same `BeatInfo`.

### User story

> Tengo 5 videos de 30 segundos cada uno. Quiero que el sistema elija automáticamente
> un buen fragmento de cada uno, los una con transiciones suaves, ponga mi logo y título
> y una voz en off al final diciendo "suscríbete". Quiero exportarlo como video de
> YouTube (horizontal) y, si lo solicito, como Short de TikTok (vertical). Todo
> automático, sin abrir un editor de video.

---

## 2. Reference: chroma-tv ADR-0001

The architecture inherits proven patterns from chroma-tv, a desktop corner-pinning
video editor (OpenCV + Tkinter + FFmpeg). Key architectural decisions we carry forward
(our adaptation is recorded in [ADR-0001](doc/ADR-0001-core-architecture.md)):

| Pattern | chroma-tv | video-o-matic |
|---|---|---|
| Frame pipeline | Raw OpenCV → FFmpeg pipe | Same |
| Hardware decode+encode | VideoToolbox (M1 video engine) | Same — hwaccel decode + h264/hevc encode (ADR-0001) |
| Director pattern | `MasterDirector` shared by preview + render | `Director` shared by preview + render |
| Persistence | Versioned atomic JSON | Same |
| UI/worker separation | Daemon workers, two-frame queue | Same (when GUI is added) |
| Atomic publication | Temp → move on success | Same |
| Upscaling | INTER_LANCZOS4 / INTER_CUBIC | Same |

### What we do NOT carry

- Corner-pinning and chroma-key detection (chroma-tv's core domain)
- Tkinter GUI (superseded by ADR-0002: PySide6/Qt desktop GUI; CLI remains the MVP entry point)
- Batch profile assignment (video-o-matic has a different batch model)

---

## 3. Architecture

```
video-o-matic/
├── videoomatic/
│   ├── __init__.py           # Package, version
│   ├── models.py             # Immutable dataclasses
│   ├── persistence.py        # Versioned atomic JSON project files
│   ├── geometry.py           # Aspect ratio math, crops, letterbox/pillarbox
│   ├── trimmer.py            # Extract N-second segments from source videos
│   ├── clip_analysis.py      # Sparse clip metrics + usable range selection (ADR-0004)
│   ├── composer.py           # Frame-by-frame clip sequencing + transitions
│   ├── overlays.py           # Per-frame text + floating PNG overlays, WYSIWYG (ADR-0006)
│   ├── audio.py              # N-track master float32 48k + VO, -14 LUFS, -1 dBTP
│   ├── bpm.py                # BPM/beat detection (librosa/aubio) → BeatInfo (compat)
│   ├── analysis.py           # Per-track BPM/beats/confidence/waveform/loudness (FR-E13)
│   ├── mix_planner.py        # SelectedClipRange + ratio/phase-locked transitions (FR-E16/E21)
│   ├── hardware.py           # Multi-platform hw discovery (ADR-0001)
│   ├── encoder.py            # rawvideo pipe → host codec + AAC, atomic publish, hw fallback (FR-E08)
│   ├── formats.py            # Export profile definitions (YouTube, TikTok)
│   ├── renderer.py           # Director: orchestrates full pipeline
│   ├── cli.py                # argparse CLI entry point
│   ├── gui.py                # import-safe GUI launcher (Phase I-1, ADR-0002)
│   ├── gui_impl.py           # Qt shell: project editor + plan/beat timeline
│   └── gui_theme.py          # QSS theme from the prototype's Material 3 tokens
├── config/
│   ├── app_settings.json     # Editor preferences
│   └── export_profiles.json  # Format definitions
├── doc/
│   ├── discovery.md                    # This document
│   ├── ADR-0001-core-architecture.md   # Core architecture decision
│   └── ADR-0002-gui-pyside6.md         # GUI decision (PySide6)
├── specs/
│   └── 001-auto-mix-engine/            # Engine SDD (spec, plan, tasks)
├── tests/
├── requirements.txt
└── README.md
```

### Module responsibility map

```
                    ┌──────────┐
                    │   CLI    │  argparse entry point
                    └────┬─────┘
                         │ loads Project JSON
                         ▼
              ┌──────────────────┐
              │    Director      │  orchestrates full pipeline
              │  (renderer.py)   │  shared by preview + final render
              └───────┬──────────┘
                      │
     ┌────────────────┼────────────────┐
     ▼                ▼                 ▼
┌─────────┐   ┌────────────┐   ┌──────────────┐
│ Trimmer │   │  Composer  │   │   Overlays   │
│         │   │            │   │              │
│ extract │   │ sequence   │   │ text + logo  │
│ clips   │   │ clips +    │   │ per frame    │
│         │   │ transitions│   │              │
└────┬────┘   └─────┬──────┘   └──────┬───────┘
     │              │                  │
     ▼              ▼                  ▼
┌──────────────────────────────────────────────┐
│                  Encoder                      │
│    FFmpeg pipe → VideoToolbox H.264 + AAC    │
└──────────────────────────────────────────────┘
                      │
              ├──▶ output_full.mp4          (default 16:9)
              └──▶ output_short.mp4         (optional explicit profile)
         (1920x1080)      (1080x1920)
```

---

## 4. Data Models

### Project

```python
@dataclass(frozen=True)
class Project:
    name: str                          # project name (used for output filenames)
    sources: list[ClipConfig]          # one per input video
    transition: TransitionConfig       # transition type + duration
    overlays: OverlayConfig            # text + logo config
    voice_over: VoiceOverConfig        # intro/outro audio
    # background_music is legacy and removed by the ADR-0008 schema migration
    output_dir: str                    # where to write results
    sync_to_bpm: bool = False          # snap generated cuts to the detected BPM grid
    version: int = 1                   # schema version
```

### ClipConfig

```python
@dataclass(frozen=True)
class ClipConfig:
    source_path: str             # path to video file
    duration_sec: float          # how many seconds to extract
    start_offset_sec: float = 0  # seconds from start (0 = beginning)
    mute_source: bool = False    # keep or discard source audio for this clip
```

### OverlayConfig

```python
@dataclass(frozen=True)
class OverlayConfig:
    text: str | None                        # text to render (supports \n)
    text_position: str = "bottom-center"    # anchor
    text_font_size: int = 48
    text_color: str = "#FFFFFF"
    text_duration_sec: float | None = None  # None = entire video
    logo_path: str | None                   # legacy single logo (migrates → images[0])
    logo_position: str = "top-right"
    logo_scale: float = 1.0
    images: tuple[ImageOverlay, ...] = ()   # floating overlays (ADR-0006)

@dataclass(frozen=True)
class ImageOverlay:                          # ADR-0006 WYSIWYG
    path: str                               # alpha PNG
    x: float = 0.0                          # normalized 0..1, top-left origin
    y: float = 0.0
    width: float = 0.2                      # height = width × PNG aspect
    opacity: float = 1.0
    start_sec: float | None = None          # None = entire video
    end_sec: float | None = None
    z_order: int = 0                        # higher on top
    legacy_anchor: str | None = None        # migrated logos only; resolved at render
```

Legacy `logo_*` loads → `images[0]` (rect = anchor + `LOGO_WIDTH_NORM × scale`,
with `legacy_anchor` resolved against actual PNG/frame aspect at render). Saving writes
`images` and mirrors `logo_*` from `images[0]` for old readers.

### VoiceOverConfig

```python
@dataclass(frozen=True)
class VoiceOverConfig:
    intro_path: str | None       # path to intro WAV/MP3
    outro_path: str | None       # path to outro WAV/MP3
    duck_source_db: float = -12  # how much to reduce source audio during VO
    fade_in_ms: int = 200
    fade_out_ms: int = 200
```

### ExportProfile

```python
@dataclass(frozen=True)
class ExportProfile:
    name: str                    # "youtube", "tiktok"
    width: int
    height: int
    fps: int = 30
    codec: str = "h264_videotoolbox"
    bitrate: str = "12M"
    audio_codec: str = "aac"
    audio_bitrate: str = "192k"
    reframing: str = "center-crop"  # center-crop | pillarbox | letterbox
```

### BeatInfo

```python
@dataclass(frozen=True)
class BeatInfo:
    bpm: float                       # detected tempo
    beats_sec: tuple[float, ...]     # every beat, in seconds
    downbeats_sec: tuple[float, ...] # detected bar starts; heuristic data has confidence 0

    def snap(self, t: float) -> float:
        """Round t (seconds) to the nearest detected beat."""
```

`BeatInfo` is the **compatibility view** of the BPM layer; full per-track
analysis lives in `AudioAnalysis` (analysis.py, Phase E).

### AudioAnalysis / TransitionPlan (Phase E, FR-E13/E16)

```python
@dataclass(frozen=True)
class AudioAnalysis:
    duration_sec: float
    sample_rate: int
    bpm: float | None = None
    tempo_confidence: float = 0.0      # beat-grid regularity, 0..1
    beats_sec: tuple[float, ...] = ()  # real beat timestamps (not constant tempo)
    downbeats_sec / onsets_sec / phrase_boundaries_sec: ()  # post-MVP
    waveform: tuple[float, ...] = ()   # |amplitude| envelope, 512 pts, [0,1]
    key: KeyEstimate = KeyEstimate()   # post-MVP
    integrated_lufs / true_peak_dbtp: float | None   # EBU R128 via ffmpeg ebur128
    audible_start_sec / audible_end_sec: float       # via ffmpeg silencedetect
    backend: str                      # "librosa" | "aubio"
    backend_version: str
    source_fingerprint / analysis_version: str      # FR-E19 cache identity

@dataclass(frozen=True)
class TransitionPlan: ...  # per-transition gains + required MVP TempoMatchPlan
```

- `analysis.analyze_audio(path, cache_dir=...)` — deterministic, cached by
  fingerprint + schema/backend version (FR-E19); low confidence is real, never
  fabricated. Default BPM prior 90–160 avoids half/double-tempo lock.
- `mix_planner.plan_mix(project, analyses_by_source, ranges)` — effective durations
  from `SelectedClipRange`; each incoming track is matched to the outgoing/master
  clock only when confidence, ratio and measured phase satisfy ADR-0005/0008.
  Otherwise it records an honest clean-cut/short-fade fallback.
  Rubber Band is required for a phase-locked overlap; other hosts persist a
  clean fallback. Beat grids are converted from source-local to master time.
  `mix_planner.snap_timeline` is the **single** snapping implementation shared
  with `Director.plan` (Phase C) — total always = Σ content durations.
- `MixPlan` is persisted (preview/render determinism, FR-E19).

---

## 5. Pipeline (step by step)

```
INPUT: N videos + project config JSON

  ┌─ STEP 0: Analyze BPM (music-video focus)
  │  • Detect beat timestamps, local BPM and confidence (librosa, fallback aubio)
  │  • Detect honest downbeats; beats[::4] is compatibility-only, confidence 0
  │  • Build TempoMatchPlan: playback_rate = target_bpm/source_bpm
  │  • Analyze every musical source; never substitute one global BGM
  │  • Anchor incoming/outgoing beats at 48 kHz; constant-tempo phase lock is MVP
  │  • When sync_to_bpm: snap cuts and validate phase error <= 10 ms
  │  • Timeline origin stays at 0; snapped holds keep source/media duration separate
  │  • Reject beats that would collapse later cuts or their transition windows
  │
  ├─ STEP 1: Validate
  │  • Check all source files exist + are readable
  │  • Probe codec, resolution, fps via ffprobe
  │  • Validate voice-over files exist
  │  • Warn on mismatched resolutions or variable framerates
  │
  ├─ STEP 2: Trim
  │  • For each ClipConfig, extract [start_offset, start_offset+duration]
  │  • Decode sources with -hwaccel videotoolbox (M1 hardware decode)
  │  • Honor Display Matrix rotation and emit upright visual frame dimensions
  │  • Write trimmed segments to temp directory as raw frames or temp MP4
  │  • Normalize to target fps (30) if source differs
  │
  ├─ STEP 3: Compose
  │  • Director iterates clips in order
  │  • For each frame position t, determine which clip(s) are active
  │  • During transition window: blend frames from outgoing + incoming clip
  │  • Supported transitions: cut, crossfade, fade-to-black, wipe, slide
  │  • Retiming uses the same persisted mapping for linked audio and video
  │
  ├─ STEP 4: Overlay
  │  • For each composed frame, render text overlay (PIL → numpy RGBA)
  │  • Alpha-composite text + logo onto frame
  │  • Overlay timing: text may appear only during first/last N seconds
  │
  ├─ STEP 5: Audio mix
  │  • Decode each selected source track once to float32/48 kHz
  │  • Apply persisted tempo ratio + phase anchor to the incoming linked segment
  │  • Equal-power crossfade only for phase-qualified musical overlaps
  │  • Apply ducking: reduce source audio by duck_source_db during VO segments
  │  • Apply honest clean fallback when ratio/confidence/backend is unsafe
  │  • Normalize to -14 LUFS integrated and limit to -1 dBTP
  │  • Write mixed audio to temp WAV
  │
  ├─ STEP 6: Encode
  │  • Open FFmpeg subprocess with raw frame pipe on stdin
  │  • Frames: BGR numpy array → FFmpeg rawvideo pipe
  │  • Audio: mixed WAV → FFmpeg audio input
  │  • macOS: h264_videotoolbox with -prio_speed 0 -allow_sw 1
  │  • Fallback: libx264 CRF 18 if VideoToolbox unavailable
  │  • Publish atomically: write to .tmp, fsync, rename
  │
  └─ STEP 7: Multi-format
     • Run pipeline once for full (16:9) → output_full_<name>.mp4
     • Run pipeline again for short (9:16) with different crop strategy
     • Or: render at highest resolution and crop with ffmpeg post-pass
```

### Frame composition detail

```
Timeline example: 5 clips × 5s = 25s + intro VO overlap

sec 0.0 ─────────────────────────────────────────────── 25.0

 [INTRO VO: "Welcome to my mix!" ────]
 [clip1 ████████████████████]
          [crossfade 0.5s]
          [clip2 ████████████████████]
                    [crossfade 0.5s]
                    [clip3 ████████████████████]
                              [crossfade 0.5s]
                              [clip4 ████████████████████]
                                        [crossfade 0.5s]
                                        [clip5 ████████████████████]
                                                      [OUTRO VO: "Subscribe!" ──]

 [TEXT OVERLAY: "MY MIX" ─────────────────────────────────────]
 [LOGO: top-right ▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒]
```

---

## 6. Technology Stack

| Layer | Technology | Why |
|---|---|---|
| Language | Python 3.11+ | Same ecosystem as chroma-tv |
| Frame processing | OpenCV (`cv2`) | Direct numpy frame access, no abstraction overhead |
| Image rendering | Pillow (`PIL`) | Text rendering, logo compositing |
| Audio | `pydub` + `ffmpeg` | Audio mixing, ducking, normalization |
| Encoding/decoding | FFmpeg (subprocess pipe) | VideoToolbox HW decode+encode on Apple Silicon (ADR-0001) |
| Hardware discovery | stdlib + ffmpeg probes (`hardware.py`) | Per-platform codec/hwaccel selection (videotoolbox/nvenc/amf/qsv/vaapi), software fallback (ADR-0001) |
| CLI | `argparse` | Stdlib, no extra deps |
| GUI (I-1) | PySide6 (Qt), QSS theme, project editor + plan/beat timeline | Frame preview + render worker en I-2 (Phase H); ADR-0002 |
| Testing | `pytest` | Standard |
| Config | JSON | Versioned, atomic writes (mirrors chroma-tv persistence) |

### Explicitly NOT used

- **moviepy** — adds abstraction overhead; raw OpenCV + FFmpeg gives full control
- **PyAV** — avoids C library version conflicts; subprocess FFmpeg is more portable
- **Electron / web UI** — rejected in ADR-0002: the bridge layer (HTTP/MJPEG/WebAudio) adds latency and fragile AV sync
- **Tkinter** — rejected in ADR-0002: no AV-synced preview engine and hand-rolled timeline interactions

---

## 7. Export profiles (16:9 default; multi-format explicit)

| Format | Resolution | Aspect | Crop strategy | Use case |
|---|---|---|---|---|
| Full | 1920×1080 | 16:9 | Source scaled to fit, letterbox/pillarbox if needed | YouTube |
| Short | 1080×1920 | 9:16 | Center-crop from 16:9 master | TikTok, Reels, Shorts |

### Reframing logic

For the 9:16 export, source clips (often 16:9) must be cropped heavily.
The MVP strategy:

1. Render at 16:9 (1920×1080) as the canonical master
2. For 9:16: center-crop to 607×1080, then scale up to 1080×1920
3. Warn user that side content will be lost

Future enhancement: smart subject-tracking reframing (auto-crop to keep
faces/action centered).

---

## 8. Constraints

| # | Constraint | Source |
|---|---|---|
| C1 | OpenCV + FFmpeg only — no moviepy | chroma-tv ADR, raw frame-pipe pattern |
| C2 | VideoToolbox HW decode + encode on macOS (Apple Silicon), libx264 fallback | ADR-0001 |
| C3 | Atomic file writes: temp → fsync → rename | chroma-tv ADR |
| C4 | Director shared by preview and final render | chroma-tv ADR |
| C5 | CLI-first for MVP; GUI is PySide6 (Qt) desktop | ADR-0002 |
| C6 | Voice-over: user-supplied WAV/MP3; TTS deferred to v2 | Explicit scope decision |
| C7 | Source videos: any resolution, any codec | User spec |
| C8 | Two output formats from one project config | User spec |
| C9 | Export filenames from project name | User spec; differs from chroma-tv's source-stem pattern |
| C10 | Multi-platform: macOS / Windows / Linux with per-platform acceleration, software fallback | ADR-0001 (hardware.py) |

---

## 9. Risks & Unknowns

| Risk | Severity | Mitigation |
|---|---|---|
| Variable framerate sources | Medium | ffprobe pre-pass; normalize to 30fps in trimmer |
| Non-standard codecs | Medium | Decode via FFmpeg to raw frames before OpenCV processing |
| CPU-bound decode of N sources | Medium | `-hwaccel videotoolbox` on Apple Silicon (ADR-0001) |
| Platform encoder differences | Low | `hardware.py` selects from FFmpeg's real encoder list; `doctor` command; software fallback always available |
| 9:16 crop loses content | Medium | Warn user; show crop preview (Phase 2); smart reframing (future) |
| Memory pressure with many clips | Low | Stream frames through Director, never buffer full output |
| FFmpeg pipe backpressure | Low | Threaded writer with bounded queue (chroma-tv pattern) |
| Voice-over timing overlaps | Low | Clear config: VO files dictate their own duration; user provides trimmed audio |
| Audio/video sync drift | Medium | Render audio separately, multiplex in FFmpeg with timestamps |

---

## 10. Implementation Phases

```
Phase 1 ─── models.py + persistence.py ─── data contracts, JSON project files
Phase 2 ─── trimmer.py ─────────────────── clip extraction
Phase 2b ── bpm.py ─────────────────────── BPM/beat detection → BeatInfo (compat view)
Phase 3 ─── composer.py ────────────────── clip sequencing + transitions
Phase 4 ─── overlays.py ────────────────── text + floating PNG overlays, WYSIWYG (ADR-0006)
Phase 4b ── analysis.py + mix_planner.py ─ per-source grids + N-track tempo planning
Phase 5 ─── audio.py ───────────────────── N-track float32 48k + VO, -14 LUFS, -1 dBTP
Phase 6 ─── encoder.py + formats.py ────── rawvideo → codec + AAC, publish atómico, fallback software
Phase 7 ─── renderer.py (Director) ─────── orchestrate full pipeline
Phase 8 ─── cli.py ─────────────────────── argparse entry point
Phase 9 ─── Integration test ───────────── end-to-end with sample videos
Phase J ─── ADR-0009 (T070–T073) ───────── multilayer timeline, per-boundary
            overlaps, overlap audition, chroma CTA video overlays
Phase K ─── Auto Cue vocal-safe (T074) ── conservative edge-silence policy
```

Each phase is independently testable. Phases 2–6 can be built in parallel once
Phase 1 is complete.

---

## 11. CLI Usage (target)

```bash
# From a project file
python -m videoomatic render project.json

# Inline parameters
python -m videoomatic render \
  --sources vid1.mp4 vid2.mp4 vid3.mp4 \
  --duration 5 \
  --transition crossfade --transition-dur 0.5 \
  --overlay-text "MY MIX" \
  --overlay-logo logo.png \
  --intro-vo intro.wav --outro-vo outro.wav \
  --bgm music.mp3 \
  --output-dir ./output \
  --formats youtube tiktok

# Batch mode
python -m videoomatic batch projects/*.json

# Validate only
python -m videoomatic validate project.json
```

---

## 12. chroma-tv vs. video-o-matic: Side-by-side

| | chroma-tv | video-o-matic |
|---|---|---|
| **Domain** | Corner-pin videos into a photo | Sequence clips into a mix |
| **Input** | 1 background photo + 1-12 video sources | N video files |
| **Core operation** | Perspective projection + chroma masking | Clip sequencing + transitions |
| **Audio** | Source audio pass-through | N-track musical automix + optional VO |
| **Output** | 1 MP4 per source video | 1 MP4 16:9 default; extra profiles explicit |
| **UI** | Tkinter GUI | PySide6 desktop GUI (ADR-0002) |
| **Calibration** | Green-screen detection + manual quads | N/A |
| **Effects** | Ken Burns, transitions, marquee | Transitions, text/logo overlays |
| **Batch** | Batch queue with profile assignment | Batch project processing |

---

## 13. Appendix: chroma-tv patterns adapted for video-o-matic

### Pattern A: Director class

chroma-tv's `MasterDirector` is a frame iterator that reads from source video,
applies effects, and yields frames. video-o-matic's `Director` does the same
but across multiple source clips sequenced in time:

```python
class Director:
    def __init__(self, project: Project, profile: ExportProfile): ...
    def render(self, writer: FrameWriter, cancel_event: threading.Event) -> RenderResult: ...
    def preview_frame(self, time_sec: float) -> np.ndarray: ...
```

### Pattern B: Atomic persistence

```python
# chroma-tv: config_vertices.json + app_settings.json
# video-o-matic: projects/<name>.json + app_settings.json

def atomic_write(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.fsync(f.fileno())
    os.replace(tmp, path)  # atomic on POSIX
```

### Pattern C: FFmpeg encoder pipe

```python
# Identical to chroma-tv's approach:
# - Preflight VideoToolbox availability
# - Open FFmpeg subprocess with stdin pipe
# - Write raw BGR frames as ffmpeg rawvideo
# - Resolve the requested codec through hardware.py and retry with the
#   matching software family (libx264/libx265) on failure
# - Encode yuv420p with even dimensions for broad playback compatibility
# - Treat generated video as the authoritative clock: pad short master audio
#   and trim long master audio to the rendered frame duration
# - Publish only after FFmpeg exits successfully, fsyncs, and closes
```

### Pattern D: Two-frame preview queue

```python
# PySide6 GUI (ADR-0002): a QThread worker composes frames from the shared
# Director into a bounded queue(2); the UI thread consumes the latest frame
# and drops stale ones via a QTimer (mirrors chroma-tv gui_canvas.py).
# QMediaPlayer provides the synced audio track alongside the frame stream.
```

---

## 14. ADR-0002: PySide6 (Qt) desktop GUI

- **Status**: Accepted — full decision recorded in
  [`doc/ADR-0002-gui-pyside6.md`](doc/ADR-0002-gui-pyside6.md)
- **Supersedes**: the Tkinter GUI assumptions in sections 2, 3, 6 and constraint
  C5, and the earlier web-UI (React + FastAPI + pywebview) draft

**Summary**: PySide6 (Qt) desktop GUI — in-process preview (shared `Director` →
`QImage` → `QPixmap`), real AV-synced playback via `QMediaPlayer`, `QGraphicsView`
timeline with the beat grid, QSS theme from the prototype's Material 3 tokens.

**Rejected**:
- **Tkinter** — no audio playback engine, hand-rolled timeline interactions,
  prototype style out of reach.
- **Web UI (React + FastAPI + pywebview)** — bridge layer adds ~100–300 ms
  latency, fragile audio sync, two codebases, heaviest packaging.

The web prototype survives as the design reference (layout, colors, track
types), not as the implementation to port.
