# ADR-0002: PySide6 (Qt) desktop GUI

- **Status**: Accepted
- **Date**: 2026-08-21 (amended from the web-UI draft)
- **Supersedes**: the Tkinter GUI assumptions in the discovery document
  (sections 2, 3, 6 and constraint C5) and the earlier web-UI
  (React + FastAPI + pywebview) draft of this ADR
- **Related**: ADR-0001 (core architecture)

## Context

video-o-matic is an **automatic, BPM-synced music-video mixer**: the timeline is
a review/configure surface for generated cuts, not a manual NLE. Key constraints:

- The pipeline is Python (OpenCV + FFmpeg + librosa/aubio) and must remain the
  single owner of all heavy work; the CLI is the MVP entry point (ADR-0001).
- The build is agentic, so team familiarity with a toolkit is not a deciding factor.
- A polished web prototype exists (Tailwind / Material 3, VEGAS-style timeline);
  it serves as the design reference (layout, colors, track types), not as the
  implementation to port.
- chroma-tv (ADR-0001) is the architecture reference: Director shared by preview
  and render, daemon worker + two-frame queue, atomic persistence, transactional
  publication, VideoToolbox encoding.

## Decision

- **GUI toolkit**: PySide6 (Qt) — a single-language Python desktop app.
- **Preview**: frames flow in-process from the shared `Director` →
  `QImage` → `QPixmap` (ADR-0001 Pattern A), consumed from a bounded `queue(2)`
  by a `QTimer` on the UI thread (Pattern D adapted).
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

## Considered and rejected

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

## Consequences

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

## Revisit when

- A browser-only deployment (no Python on the machine) becomes a requirement →
  reconsider the rejected web path.
- The product pivots to heavy manual multitrack editing → Qt scales without
  rework.
