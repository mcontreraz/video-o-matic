# video-o-matic

Automatic BPM-synced music-video mix compiler. Given N input videos and a music
track, it detects the BPM, extracts a configurable duration from each clip,
sequences them with transitions aligned to the beat grid, applies text/logo
overlays, mixes voice-over, and exports in two formats: **16:9 (YouTube)** and
**9:16 (TikTok/Shorts)**.

Architecture: see [`doc/discovery.md`](doc/discovery.md) and the ADRs —
[`ADR-0001`](doc/ADR-0001-core-architecture.md) (chroma-tv patterns: Director
shared by preview/render, atomic persistence, VideoToolbox encoding, BPM core)
and [`ADR-0002`](doc/ADR-0002-gui-pyside6.md) (PySide6 desktop GUI).

Engine work follows SDD (Spec-Driven Development): see
[`specs/001-auto-mix-engine/`](specs/001-auto-mix-engine/) (spec, plan, tasks).

## Status

Scaffold (Phase 1 implemented, pipeline pending):

| Module | Phase | Status |
|---|---|---|
| `models.py` / `persistence.py` | 1 | ✅ implemented |
| `formats.py` / `geometry.py` / `bpm.py` | 1 / 2b | ✅ implemented |
| `hardware.py` (multi-platform discovery) | 1 | ✅ implemented |
| `trimmer.py` (probe) | 2 | 🟡 probe done, extraction pending |
| `composer.py` / `overlays.py` / `audio.py` / `encoder.py` | 3–6 | ⏳ stubs |
| `renderer.py` (Director) | 7 | 🟡 `plan()` done, render pending |
| `cli.py` | 8 | ✅ validate / analyze / plan; render pending |
| `gui.py` (PySide6) | 2 (GUI) | 🟡 scaffold: theme + beat-grid timeline |

## Install

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# ffmpeg + ffprobe must be on PATH (VideoToolbox optional on macOS)
```

## CLI

```bash
python -m videoomatic doctor                       # hardware / render capabilities
python -m videoomatic validate project.json      # semantics + ffprobe sources
python -m videoomatic analyze music.mp3          # BPM / beat grid
python -m videoomatic plan project.json --audio music.mp3   # cut timeline (BPM snap)
python -m videoomatic render project.json        # pending Phase 7
python -m videoomatic gui                        # PySide6 desktop (Phase 2)
```

## Platforms

Multi-platform (ADR-0001): `hardware.py` detects the host at runtime and picks
the best FFmpeg path from what FFmpeg actually exposes, with a software
fallback on every platform:

- **macOS**: `videotoolbox` decode + `h264_videotoolbox`/`hevc_videotoolbox` encode
- **Windows**: `d3d11va` hwaccel; `h264_nvenc` → `h264_amf` → `h264_qsv` → `libx264`
- **Linux**: `vaapi` hwaccel; `h264_nvenc` → `h264_vaapi` → `libx264`

Run `python -m videoomatic doctor` to see what your machine offers.

## Example project

```json
{
  "name": "mi_mix",
  "sources": [
    {"source_path": "video/scene1.mp4", "duration_sec": 5.0},
    {"source_path": "video/scene2.mp4", "duration_sec": 5.0}
  ],
  "transition": {"kind": "crossfade", "duration_sec": 0.5},
  "overlays": {"text": "MY MIX", "text_position": "bottom-center"},
  "voice_over": {"outro_path": "audio/suscribete.wav", "duck_source_db": -12},
  "background_music": "music/track.mp3",
  "sync_to_bpm": true,
  "output_dir": "output"
}
```

## Tests

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q videoomatic tests
```
