# video-o-matic Agent Guide

Start with [`doc/discovery.md`](doc/discovery.md), in particular:

- chroma-tv ADR-0001 patterns we carry forward (Director shared by preview and
  render, atomic persistence, VideoToolbox encoding, worker + bounded queue)
- ADR-0002: GUI is **PySide6** (Qt); Tkinter and web UI are recorded as rejected
- Implementation phases (1–9) in section 10

## Product facts

- **No chroma/corner-pinning on the musical source clips.** video-o-matic is an
  *automatic* music-video mix compiler: N clips + transitions + **automatic
  BPM/beat detection** (librosa/aubio) + overlays + voice-over. ADR-0009 accepts a
  narrow future exception: muted play-once green-screen `VideoOverlay` assets for
  CTA overlays (Phase J, T073; not implemented yet). It does not enable background
  replacement, tracking or corner-pinning on the main videos.
- The beat grid is the core: cuts snap to detected beats when
  `Project.sync_to_bpm` is set; the GUI draws the beat ruler from `BeatInfo`.

## Working rules

- Pipeline modules must stay import-safe without heavy deps: `numpy`, `cv2`,
  `librosa`, `PySide6` are imported lazily inside functions, never at module
  top level (except stubs that need them).
- Data contracts are frozen dataclasses in `models.py`; validate semantically
  at use time (file existence belongs to the CLI validate step).
- Write JSON atomically (temp → fsync → rename); publish media transactionally.
- Preview and final render must use the same `Director` (renderer.py).
- No `moviepy`, no `PyAV` (see doc section 6).
- **Multi-platform**: never hardcode a macOS-only encoder. Route codec/hwaccel
  through `hardware.py` (`detect()` / `resolve_codec()`) with a software
  fallback; `parallel_workers` derives from the core count.
- **PR flow (desde T002)**: cada tarea vive en su rama `feat/t00X` → PR a `main`
  → revisión antes de integrar. Nunca pushear directo a `main` salvo cambios de
  proceso/meta (p.ej. este archivo). Marcar la tarea `[x]` en `tasks.md` dentro
  de la misma rama.
- Update `doc/discovery.md` when an architectural behavior changes.

<!-- SPECKIT START -->
The active feature plan is `specs/001-auto-mix-engine/plan.md` and its executable
task list is `specs/001-auto-mix-engine/tasks.md`. Execute one task per turn
(SDD incremental); each task leaves the suite green.
<!-- SPECKIT END -->

## Validation

Run before handing off changes:

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q videoomatic tests
```

For multimedia changes, render a short source and inspect it with `ffprobe`.
For GUI changes, verify the app launches with `python -m videoomatic gui`
(PySide6 must be installed).
