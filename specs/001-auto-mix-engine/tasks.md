# Tasks: Motor de render automático

**Input**: `spec.md`, `data-model.md`, `research.md`, `plan.md`

**Regla de ejecución**: una tarea por turno (SDD incremental). Cada tarea deja la
suite verde. Las tareas marcadas `[P]` son prerequisito de las siguientes de su fase.

## Phase A — Trim (spec E1, FR-E01/E02/E03)

- [ ] T001 [P] Implementar decode pipe FFmpeg con hwaccel de `hardware.py` en `trimmer.py`
  (`frames(source, start, duration, fps) -> Iterator[np.ndarray]` BGR streaming)
- [ ] T002 [P] `extract_segment` como generador exacto `[start, start+duration]` con
  normalización a 30 fps (VFR incluido) y validación de que el clip quepa
  (reusa `probe()`)
- [ ] T003 Tests `test_trimmer.py` con fuentes `lavfi` (testsrc): duración ±1 frame,
  hwaccel usado, error si el clip no cabe (SC-E01)

## Phase B — Compose (spec E2, FR-E04/E05)

- [ ] T004 [P] Implementar blends numpy en `composer.py`: `crossfade`, `fade_to_black`
- [ ] T005 Implementar `wipe` y `slide` (geometry + alpha)
- [ ] T006 [P] `Director.resolve_segment(t)` → clip activo + blend progress (respeta
  `Plan` con snaps de BPM) y usarlo en `preview_frame`
- [ ] T007 Tests `test_composer.py`: math de blends (p=0/0.5/1), ventanas de transición,
  límites (SC-E02/E03/E04)

## Phase C — Overlays (spec E3, FR-E06)

- [ ] T008 [P] `overlays.render_text_layer` (PIL → numpy RGBA → alpha composite)
- [ ] T009 Logo PNG alfa (scale + posición) y timing `text_duration_sec`
- [ ] T010 Tests `test_overlays.py`: píxeles de texto/logo, transparencia, ventana de
  tiempo (SC E3 scenarios)

## Phase D — Audio (spec E4, FR-E07)

- [ ] T011 [P] `audio.build_mix_command()` → filter graph FFmpeg (adelay/volume/amix/
  loudnorm a -1 dBFS) + `mix_master_audio()` (una pasada)
- [ ] T012 Ducking por VO, BGM a volumen reducido, clips mudos
- [ ] T013 Tests `test_audio.py` con tonos sine: pico -1 dBFS ±0.5, ducking medible,
  duración total (SC-E05)

## Phase E — Encode (spec E5, FR-E08)

- [ ] T014 [P] `encoder.encode_frames`: pipe rawvideo → codec/hwaccel de `hardware.py`
  + audio AAC + `FrameWriter` (write/close/cancel/publish atómico)
- [ ] T015 Fallback hw→software (retry libx264) y preflight wiring
- [ ] T016 Tests `test_encoder.py`: render corto + `ffprobe` (codec según cadena,
  audio AAC), 0 `.tmp` (SC-E06/E07)

## Phase F — Director + integración (spec E5/E6, FR-E09..E12)

- [ ] T017 [P] `Director.render(writer, cancel_event, progress)`: frame loop vía
  `preview_frame`, RenderResult, cancelación + limpieza de workspace
- [ ] T018 Multi-formato: render master 16:9 una vez + post-pass 9:16
  (center-crop 607×1080 → scale 1080×1920) con publicación atómica multi-archivo
- [ ] T019 Wiring CLI `render`/`batch` (reemplaza el exit 2 pendiente)
- [ ] T020 Tests `test_integration.py`: end-to-end sintético (2-3 clips lavfi + tono)
  → ambos MP4, `ffprobe` OK, preview==render, cancel limpio (SC-E06..E10)
- [ ] T021 Acceptance run según `quickstart.md` + actualizar docs (README/discovery)

## Dependencies & Execution Order

A → B → C pueden avanzar en paralelo tras T001/T002/T004/T006 (D y E dependen solo
del contrato FrameWriter). F es el único que integra todo y va al final. Cada tarea
mantiene la suite verde (los stubs existentes lanzan `NotImplementedError` — se
reemplazan sin romper tests previos).

## Parallel Opportunities

- T001/T002 (A), T004/T005 (B), T008/T009 (C) son secuenciales dentro de su fase
  por tocar el mismo archivo.
- Las fases B, C y D tocan archivos distintos → paralelizables en el plan; en
  ejecución incremental se hacen en orden.

## Implementation Strategy

Construir de abajo hacia arriba (trimmer → composición → overlays → audio →
encode) y cerrar con el Director; cada fase entrega un módulo con tests y sin tocar
los demás. La integración (F) valida SC-E03 (preview==render) y SC-E10 (snaps en
beats).
