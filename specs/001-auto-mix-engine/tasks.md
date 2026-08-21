# Tasks: Motor de render automático

**Input**: `spec.md`, `data-model.md`, `research.md`, `plan.md`, ADR-0003

**Regla de ejecución**: una tarea por turno (SDD incremental). Cada tarea deja la
suite verde. Las tareas marcadas `[P]` son prerequisito de las siguientes de su fase.
**El audio se rige por ADR-0003**: el tramo 1 (core, T011–T020) es distributable;
el tramo 2 (T021, Pedalboard/Rubber Band) es opcional y license-gated.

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

## Phase D — Análisis + planning (spec E7, ADR-0003 pasos 2–5; FR-E13/E19)

- [ ] T011 [P] Contratos frozen en `models.py`: `KeyEstimate`, `AudioAnalysis`,
  `TransitionPlan` (tuples) + `persistence` tolerante + tests (ADR-0003 paso 2)
- [ ] T012 [P] `analysis.py`: protocolo de analizador + backend librosa (beat map
  real, downbeats, onsets, phrase, chroma, waveform downsampled, audible start/end)
  + `_estimate_key` key-profile correlation → `KeyEstimate(tonic/mode/confidence)`
  (nunca `librosa.estimate_key`) (ADR-0003 paso 3)
- [ ] T013 Probe EBU R128 (`ffmpeg ebur128`/`loudnorm`) → `integrated_lufs` /
  `true_peak_dbtp` (ADR-0003 paso 3)
- [ ] T014 Cache de análisis: fingerprint del contenido + schema version + backend
  version, lectura atómica (FR-E19; ADR-0003 paso 3)
- [ ] T015 [P] `mix_planner.py`: scoring puro y determinista (audible regions → frase
  8/16/32 barras → downbeat → fase → key compatible → loudness → costo DSP), caps
  6% tempo / 2 semitonos, fallback a corte limpio/fade con confianza baja; produce
  `TransitionPlan` persistido (ADR-0003 pasos 5)
- [ ] T016 CLI `analyze --json` expone `AudioAnalysis` completo; `doctor` reporta
  backends disponibles + license mode (ADR-0003 pasos 4)
- [ ] T017 Tests `test_analysis.py` + `test_planner.py`: sintéticos (clicks/tonos/
  escalas), fase ≤10 ms con confianza alta (SC-E15), key, determinismo y cache
  versionado (SC-E17)

## Phase E — Mix + DSP (spec E4, FR-E14/E15/E18/E20; ADR-0003 pasos 6–8)

- [ ] T018 [P] `audio.py` float32 a 48 kHz: decode una vez por fuente, crossfade
  equal-power, EQ de graves complementaria, ganancia desde LUFS, ceiling -1 dBTP,
  `master.wav` PCM en workspace, AAC una vez en mux (FR-E18; ADR-0003 paso 7)
- [ ] T019 Tramo 1: `time_stretch` via `atempo` (tempo) y `librosa.pitch_shift`
  interino (pitch); caps 6% / 2 semitonos; VO ducking y BGM integrados al mix
  (FR-E14/E15; ADR-0003 pasos 6)
- [ ] T020 [P] Linked A/V mapping en el Director: reloj de muestras (48 kHz) vs
  frames (FPS perfil), redondeo registrado en el plan para preview==render
  (SC-E11; ADR-0003 paso 8)
- [ ] T021 **Tramo 2 (opcional, GPL-gated)**: transformación combinada Pedalboard/
  Rubber Band + cadena de fallback observable (Pedalboard → ffmpeg `rubberband` →
  `atempo` → none+warn) + strict/best-effort + failure-mode tests (FR-E20;
  ADR-0003 pasos 6; verificar kwargs de `pedalboard.time_stretch` en implementación)
- [ ] T022 Tests `test_audio.py`: true peak ≤ -1 dBTP, LUFS ±0.5 (SC-E16), ducking,
  A/V sync (SC-E11), 0 encodes lossy intermedios

## Phase F — Encode (spec E5, FR-E08)

- [ ] T023 [P] `encoder.encode_frames`: pipe rawvideo → codec/hwaccel de `hardware.py`
  + audio AAC (mux desde `master.wav`) + `FrameWriter` (write/close/cancel/publish)
- [ ] T024 Fallback hw→software (retry libx264) y preflight wiring
- [ ] T025 Tests `test_encoder.py`: render corto + `ffprobe` (codec según cadena,
  audio AAC), 0 `.tmp` (SC-E06/E07)

## Phase G — Director + integración (spec E5/E6/E7, FR-E09..E12)

- [ ] T026 [P] `Director.render(writer, cancel_event, progress)`: frame loop vía
  `preview_frame`, RenderResult, cancelación + limpieza de workspace
- [ ] T027 Multi-formato: render master 16:9 una vez + post-pass 9:16
  (center-crop 607×1080 → scale 1080×1920) con `publish_all` (**backup/rollback**,
  hallazgo #6) en el TempWorkspace
- [ ] T028 Wiring CLI `render`/`batch` (reemplaza el exit 2 pendiente)
- [ ] T029 Tests `test_integration.py`: end-to-end sintético (2-3 clips lavfi + tonos,
  uno con sync_clip_audio_to_bpm y harmonize_to_key) → ambos MP4, `ffprobe` OK,
  `TransitionPlan` persistido compartido por preview==render, cancel limpio, rollback
  verificado (SC-E06..E17)
- [ ] T030 Acceptance run según `quickstart.md` + actualizar docs (README/discovery)

## Dependencies & Execution Order

A → B → C avanzan en paralelo tras sus `[P]`. **D** (análisis+planning) precede a
**E** (mix consume `AudioAnalysis` y `TransitionPlan`). F depende solo del contrato
FrameWriter. **G** integra todo y va al final. **T021 (tramo 2)** puede quedar fuera
del MVP core sin bloquear nada (el tramo 1 satisface FR-E14/E15 con degradación
explícita). Cada tarea mantiene la suite verde.

## Parallel Opportunities

- Dentro de cada fase, las tareas que tocan el mismo archivo son secuenciales.
- B, C y D tocan archivos distintos → paralelizables en el plan; en ejecución
  incremental se hacen en orden.
- T012 (backend librosa) y T013 (probe R128) son independientes entre sí.

## Implementation Strategy

De abajo hacia arriba (trim → composición → overlays → análisis+planning → mix →
encode) y cerrar con el Director; cada fase entrega un módulo con tests sin tocar los
demás. La integración (G) valida SC-E03 (preview==render), SC-E10/E13 (snaps en
beats/tie-break), SC-E15/E16/E17 (ADR-0003: fases, loudness, determinismo).
