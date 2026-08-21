# video-o-matic — Discovery & Architecture Document

- **Date**: 2026-07-25
- **Reference project**: chroma-tv (ADR-0001)
- **Status**: Plan accepted, pending implementation
- **GUI decision**: ADR-0002 — PySide6 (Qt) desktop GUI (2026-08-21); web UI and Tkinter recorded as rejected

---

## 1. What is video-o-matic?

An automatic video mix compiler. Given N input video files, it extracts a configurable
duration from each, sequences them with transitions, applies text and logo overlays,
mixes intro/outro voice-over, and exports in two formats: 16:9 for YouTube and 9:16
for TikTok/Shorts.

**Focused on music videos**: automatic BPM/beat detection (`bpm.py`, STEP 0) drives
the cut grid — generated cuts snap to detected beats when `sync_to_bpm` is set, and
the GUI draws the beat ruler from the same `BeatInfo`.

### User story

> Tengo 5 videos de 30 segundos cada uno. Quiero tomar los primeros 5 segundos de
> cada uno, unirlos con transiciones suaves, ponerles mi logo, un título al inicio
> y una voz en off al final diciendo "suscríbete". Quiero exportarlo como video de
> YouTube (horizontal) y como Short de TikTok (vertical). Todo automático, sin abrir
> un editor de video.

---

## 2. Reference: chroma-tv ADR-0001

The architecture inherits proven patterns from chroma-tv, a desktop corner-pinning
video editor (OpenCV + Tkinter + FFmpeg). Key architectural decisions we carry forward:

| Pattern | chroma-tv | video-o-matic |
|---|---|---|
| Frame pipeline | Raw OpenCV → FFmpeg pipe | Same |
| Hardware encode | VideoToolbox on macOS | Same |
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
│   ├── composer.py           # Frame-by-frame clip sequencing + transitions
│   ├── overlays.py           # Per-frame text/logo rendering (PIL → numpy → cv2)
│   ├── audio.py              # Voice-over mixing, ducking, normalization
│   ├── bpm.py                # BPM/beat detection (librosa/aubio) → beat grid
│   ├── encoder.py            # FFmpeg pipe with VideoToolbox + software fallback
│   ├── formats.py            # Export profile definitions (YouTube, TikTok)
│   ├── renderer.py           # Director: orchestrates full pipeline
│   ├── cli.py                # argparse CLI entry point
│   ├── gui.py                # (Phase 2) PySide6 GUI (ADR-0002)
│   └── gui_theme.py          # QSS theme from the prototype's Material 3 tokens
├── config/
│   ├── app_settings.json     # Editor preferences
│   └── export_profiles.json  # Format definitions
├── doc/
│   └── discovery.md          # This document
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
              ┌───────┴───────┐
              ▼               ▼
        output_full.mp4  output_short.mp4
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
    background_music: str | None       # optional BGM path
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
    logo_path: str | None                   # path to alpha PNG
    logo_position: str = "top-right"
    logo_scale: float = 1.0
```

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
    downbeats_sec: tuple[float, ...] # bar starts (heuristic: every 4th beat)

    def snap(self, t: float) -> float:
        """Round t (seconds) to the nearest detected beat."""
```

---

## 5. Pipeline (step by step)

```
INPUT: N videos + project config JSON

  ┌─ STEP 0: Analyze BPM (music-video focus)
  │  • Detect BPM + beat times from the audio (librosa, fallback aubio)
  │  • Build BeatInfo: beats + downbeats in seconds
  │  • When sync_to_bpm: snap generated cut times to the beat grid
  │
  ├─ STEP 1: Validate
  │  • Check all source files exist + are readable
  │  • Probe codec, resolution, fps via ffprobe
  │  • Validate voice-over files exist
  │  • Warn on mismatched resolutions or variable framerates
  │
  ├─ STEP 2: Trim
  │  • For each ClipConfig, extract [start_offset, start_offset+duration]
  │  • Write trimmed segments to temp directory as raw frames or temp MP4
  │  • Normalize to target fps (30) if source differs
  │
  ├─ STEP 3: Compose
  │  • Director iterates clips in order
  │  • For each frame position t, determine which clip(s) are active
  │  • During transition window: blend frames from outgoing + incoming clip
  │  • Supported transitions: cut, crossfade, fade-to-black, wipe, slide
  │  • Build master audio track: source audio from each clip, concatenated
  │
  ├─ STEP 4: Overlay
  │  • For each composed frame, render text overlay (PIL → numpy RGBA)
  │  • Alpha-composite text + logo onto frame
  │  • Overlay timing: text may appear only during first/last N seconds
  │
  ├─ STEP 5: Audio mix
  │  • Load intro VO, outro VO, and source audio
  │  • Apply ducking: reduce source audio by duck_source_db during VO segments
  │  • Mix in background music if provided (at reduced volume)
  │  • Normalize final mix to -1 dBFS peak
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
| Encoding | FFmpeg (subprocess pipe) | Proven in chroma-tv; VideoToolbox HW on macOS |
| CLI | `argparse` | Stdlib, no extra deps |
| GUI (Phase 2) | PySide6 (Qt), QSS theme, QGraphicsView timeline | In-process preview + real AV sync; ADR-0002 |
| Testing | `pytest` | Standard |
| Config | JSON | Versioned, atomic writes (mirrors chroma-tv persistence) |

### Explicitly NOT used

- **moviepy** — adds abstraction overhead; raw OpenCV + FFmpeg gives full control
- **PyAV** — avoids C library version conflicts; subprocess FFmpeg is more portable
- **Electron / web UI** — rejected in ADR-0002: the bridge layer (HTTP/MJPEG/WebAudio) adds latency and fragile AV sync
- **Tkinter** — rejected in ADR-0002: no AV-synced preview engine and hand-rolled timeline interactions

---

## 7. Multi-format Export Strategy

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
| C2 | VideoToolbox HW encode on macOS, libx264 fallback | chroma-tv ADR |
| C3 | Atomic file writes: temp → fsync → rename | chroma-tv ADR |
| C4 | Director shared by preview and final render | chroma-tv ADR |
| C5 | CLI-first for MVP; GUI is PySide6 (Qt) desktop | ADR-0002 |
| C6 | Voice-over: user-supplied WAV/MP3; TTS deferred to v2 | Explicit scope decision |
| C7 | Source videos: any resolution, any codec | User spec |
| C8 | Two output formats from one project config | User spec |
| C9 | Export filenames from project name | User spec; differs from chroma-tv's source-stem pattern |

---

## 9. Risks & Unknowns

| Risk | Severity | Mitigation |
|---|---|---|
| Variable framerate sources | Medium | ffprobe pre-pass; normalize to 30fps in trimmer |
| Non-standard codecs | Medium | Decode via FFmpeg to raw frames before OpenCV processing |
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
Phase 2b ── bpm.py ─────────────────────── BPM/beat detection (feeds composer + GUI)
Phase 3 ─── composer.py ────────────────── clip sequencing + transitions
Phase 4 ─── overlays.py ────────────────── text + logo rendering
Phase 5 ─── audio.py ───────────────────── voice-over mixing + ducking
Phase 6 ─── encoder.py + formats.py ────── FFmpeg encoding + export profiles
Phase 7 ─── renderer.py (Director) ─────── orchestrate full pipeline
Phase 8 ─── cli.py ─────────────────────── argparse entry point
Phase 9 ─── Integration test ───────────── end-to-end with sample videos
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
| **Audio** | Source audio pass-through | Multi-track mix (VO + source + BGM) |
| **Output** | 1 MP4 per source video | 2 MP4s (full + short) per project |
| **UI** | Tkinter GUI | CLI first; PySide6 desktop GUI in Phase 2 (ADR-0002) |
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
# - On failure, retry with libx264 software encoder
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

- **Status**: Accepted
- **Date**: 2026-08-21 (amended from the web-UI draft)
- **Supersedes**: the Tkinter GUI assumptions in sections 2, 3, 6 and constraint C5,
  and the earlier web-UI (React + FastAPI + pywebview) draft of this ADR

### Context

video-o-matic is an **automatic, BPM-synced music-video mixer**: the timeline is a
review/configure surface for generated cuts, not a manual NLE. Key constraints:

- The pipeline is Python (OpenCV + FFmpeg + librosa/aubio) and must remain the
  single owner of all heavy work; the CLI is the MVP entry point.
- The build is agentic, so team familiarity with a toolkit is not a deciding factor.
- A polished web prototype exists (Tailwind / Material 3, VEGAS-style timeline);
  it serves as the design reference (layout, colors, track types), not as the
  implementation to port.
- chroma-tv (ADR-0001) is the architecture reference: Director shared by preview
  and render, daemon worker + two-frame queue, atomic persistence, transactional
  publication, VideoToolbox encoding.

### Decision

- **GUI toolkit**: PySide6 (Qt) — a single-language Python desktop app.
- **Preview**: frames flow in-process from the shared `Director` →
  `QImage` → `QPixmap` (Pattern A), consumed from a bounded `queue(2)` by a
  `QTimer` on the UI thread (Pattern D adapted).
- **Audio**: `QMediaPlayer` + `QAudioOutput` give real AV-synced preview with
  seek — the core UX for hearing cuts land on beats.
- **Timeline**: `QGraphicsView` scene with graphics items (clips, transitions,
  envelopes, playhead); the beat grid is drawn from beat times produced by the
  BPM detector (librosa/aubio), with snap-to-beat for generated cuts.
- **Styling**: a `gui_theme.py` QSS theme mapping the prototype's Material 3
  tokens (surface `#10131a`, primary/secondary/tertiary accents, 4px density).
- **Worker model**: QThread + signals/slots replaces Tk's `root.after` polling.
- The CLI (`cli.py`) remains the MVP entry point; GUI and CLI share the same
  pipeline modules.

### Considered and rejected

1. **Tkinter** — rejected. Three gaps that matter for this product:
   - No audio playback engine: synced video+audio preview must be hand-built
     (thread + ffplay/simpleaudio), fragile for a music tool.
   - Timeline interactions (clip drag/resize, envelopes, snap-to-beat, zoom,
     synced track-header scroll) would be hand-rolled canvas event code with
     more edge cases; `QGraphicsView` provides them natively.
   - The prototype's Material 3 style is out of reach; `customtkinter` only
     approximates the look and leaves the audio/timeline gaps intact.
   - Wins (small footprint, stdlib) do not offset the above for this product.
2. **Web UI (React + FastAPI + pywebview)** — the earlier draft of this ADR,
   rejected. It requires a full bridge layer (HTTP/SSE/MJPEG/WebAudio) with
   ~100–300 ms preview latency, fragile audio sync, two codebases, and the
   most complex packaging of all candidates. The prototype survives as the
   design reference; the implementation is native Qt instead.

### Consequences

- One language, one codebase; in-process preview with real AV sync via Qt
  multimedia; no bridge layer.
- Packaged app is larger than a Tkinter build (~100–200 MB with PyInstaller) —
  accepted.
- The web prototype is not ported literally; it guides layout, colors and track
  types (V1 video / V2 overlays / A1 audio) and the timeline visual language.
- chroma-tv patterns port directly (Director, worker + bounded queue, atomic
  persistence, transactional publication); only the widget layer changes.
- BPM detection feeds both the CLI (cut validation) and the GUI (beat grid,
  snap-to-beat).

### Revisit when

- A browser-only deployment (no Python on the machine) becomes a requirement →
  reconsider the rejected web path.
- The product pivots to heavy manual multitrack editing → Qt scales without
  rework.
