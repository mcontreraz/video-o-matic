# Tasks: Motor de render automático

**Input**: `spec.md`, `data-model.md`, `research.md`, `plan.md`

**Regla de ejecución**: una tarea por turno (SDD incremental). Cada tarea deja la
suite verde. Las tareas marcadas `[P]` son prerequisito de las siguientes de su fase.

## Phase A — Trim (spec E1, FR-E01/E02/E03)

- [ ] T001 [P] `trimmer.extract_segment(source, start, duration, *, fps=30)` como
  **generador de frames BGR streaming** con hwaccel de `hardware.py` (API cerrada —
  sin `out_path`; hallazgo #3)
- [ ] T002 [P] Exactitud `[start, start+duration]` con normalización a 30 fps (VFR
  incluido) y validación de que el clip quepa (reusa `probe()`; ValueError si no)
- [ ] T003 Tests `test_trimmer.py` con fuentes `lavfi` (testsrc): duración ±1 frame,
  hwaccel usado, error si el clip no cabe (SC-E01)

## Phase B — Compose (spec E2, FR-E04/E05/E17)

- [ ] T004 [P] Implementar blends numpy en `composer.py`: `crossfade` (superposición)
  y `fade_to_black` (fades) + fades globales de entrada/salida del master;
  **timeline secuencial con ventana centrada en el corte** `[C−td/2, C+td/2]`
  (hallazgo #1: total = Σ duraciones, sin reducción)
- [ ] T005 Implementar `wipe` (barrido) con `wipe_direction`; `models.py` +
  `persistence.py`: `fade_in_sec`/`fade_out_sec`/`wipe_direction` (defaults tolerantes);
  slide queda diferido (registro intacto, lanza NotImplementedError)
- [ ] T006 [P] `Director.resolve_segment(t)` → clip activo + blend progress (respeta
  `Plan` con snaps de BPM) y usarlo en `preview_frame`
- [ ] T007 Tests `test_composer.py`: math de blends (p=0/0.5/1), ventanas centradas,
  fades globales (SC-E14), dirección de wipe, límites (SC-E02/E03/E04)

## Phase C — Overlays (spec E3, FR-E06)

- [ ] T008 [P] `overlays.render_text_layer` (PIL → numpy RGBA → alpha composite)
- [ ] T009 Logo PNG alfa (scale + posición) y timing `text_duration_sec`
- [ ] T010 Tests `test_overlays.py`: píxeles de texto/logo, transparencia, ventana de
  tiempo (SC E3 scenarios)

## Phase D — Análisis de audio + sync (spec E7, FR-E13/E14/E15/E16)

- [ ] T011 [P] `analysis.py`: `analyze_audio()` → `AudioAnalysis` (bpm/beats/downbeats/
  onsets/waveform/key) con librosa ≥ 0.10 (`chroma_cqt`); aubio solo fallback BPM
- [ ] T012 [P] Key detection: `_estimate_key(chroma)` con perfiles **Krumhansl-
  Schmuckler** (librosa no expone `estimate_key` — hallazgo #2); testable con escalas
- [ ] T013 CLI `analyze --json` expone waveform/onsets/key; `Director.plan` scoring
  **beats + picos tie-break**: cortes SIEMPRE en el grid; onsets desempatan dentro de
  ±½ beat (hallazgo #5, SC-E13)
- [ ] T014 `models.py` + `persistence.py`: `sync_clip_audio_to_bpm`/`harmonize_to_key`;
  `time_stretch()` vía ffmpeg `atempo` (audio) + `setpts` (video) con el mismo ratio —
  duración efectiva = original/ratio, el Plan la usa (hallazgo #4, FR-E14, SC-E11)
- [ ] T015 `pitch_shift()` vía librosa preservando tempo → armonización a la key
  (FR-E15, SC-E12)
- [ ] T016 Tests `test_analysis.py` con tonos sintéticos: waveform/onsets/key,
  atempo preserva pitch y A/V usan el mismo ratio, pitch-shift preserva tempo
  (SC-E11/E12)

## Phase E — Mix de audio (spec E4, FR-E07)

- [ ] T017 [P] `audio.build_mix_command()` → filter graph FFmpeg (adelay/volume/amix/
  loudnorm a -1 dBFS) + `mix_master_audio()` que escribe `master.wav` en el
  TempWorkspace (una pasada — hallazgo #7: WAV intermedio como único contrato)
- [ ] T018 Ducking por VO, BGM a volumen reducido, clips mudos; entradas de clips ya
  transformadas (sync/armonización) si aplica
- [ ] T019 Tests `test_audio.py` con tonos sine: pico -1 dBFS ±0.5, ducking medible,
  duración total (SC-E05)

## Phase F — Encode (spec E5, FR-E08)

- [ ] T020 [P] `encoder.encode_frames`: pipe rawvideo → codec/hwaccel de `hardware.py`
  + audio AAC (mux desde `master.wav`) + `FrameWriter` (write/close/cancel/publish)
- [ ] T021 Fallback hw→software (retry libx264) y preflight wiring
- [ ] T022 Tests `test_encoder.py`: render corto + `ffprobe` (codec según cadena,
  audio AAC), 0 `.tmp` (SC-E06/E07)

## Phase G — Director + integración (spec E5/E6/E7, FR-E09..E12)

- [ ] T023 [P] `Director.render(writer, cancel_event, progress)`: frame loop vía
  `preview_frame`, RenderResult, cancelación + limpieza de workspace
- [ ] T024 Multi-formato: render master 16:9 una vez + post-pass 9:16
  (center-crop 607×1080 → scale 1080×1920) con `publish_all` (**backup/rollback**,
  hallazgo #6) en el TempWorkspace
- [ ] T025 Wiring CLI `render`/`batch` (reemplaza el exit 2 pendiente)
- [ ] T026 Tests `test_integration.py`: end-to-end sintético (2-3 clips lavfi + tono,
  uno con sync_clip_audio_to_bpm y harmonize_to_key) → ambos MP4, `ffprobe` OK,
  preview==render, cancel limpio, rollback verificado (SC-E06..E14)
- [ ] T027 Acceptance run según `quickstart.md` + actualizar docs (README/discovery)

## Dependencies & Execution Order

A → B → C avanzan en paralelo tras sus `[P]`. **D** (análisis) puede ir antes de E:
E consume el audio de clips ya transformado por D. F depende solo del contrato
FrameWriter. **G** integra todo y va al final. Cada tarea mantiene la suite verde
(los stubs existentes lanzan `NotImplementedError` — se reemplazan sin romper tests).

## Parallel Opportunities

- Dentro de cada fase, las tareas que tocan el mismo archivo son secuenciales.
- B, C y D tocan archivos distintos → paralelizables en el plan; en ejecución
  incremental se hacen en orden.

## Implementation Strategy

De abajo hacia arriba (trim → composición → overlays → análisis → mix → encode) y
cerrar con el Director; cada fase entrega un módulo con tests sin tocar los demás.
La integración (G) valida SC-E03 (preview==render), SC-E10 (snaps en beats) y
SC-E11/E12/E13 (sync, armonización, picos).
