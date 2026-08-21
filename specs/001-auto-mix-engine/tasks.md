# Tasks: Motor de render automático

**Input**: `spec.md`, `data-model.md`, `research.md`, `plan.md`, ADR-0003,
ADR-0004, ADR-0005, ADR-0006

**Regla de ejecución**: una tarea por turno (SDD incremental). Cada tarea deja la
suite verde. Las tareas marcadas `[P]` son prerequisito de las siguientes de su fase.
Las tareas se renumeraron antes de iniciar implementación para insertar ADR-0004
(Phase A) y ADR-0006 (Phase D). **El audio se rige por ADR-0003/ADR-0005**: tramo 1
core T018–T027; tramo 2 opcional T028 (Pedalboard/Rubber Band, license-gated).

## Phase A — Ingesta + selección automática (ADR-0004, FR-E23..E26)

- [ ] T001 [P] Contratos frozen `ClipRegion`, `ClipAnalysis`, `SelectedClipRange` y
  `ClipConfig.selection_mode` (`auto|fixed`) + schema migration: proyectos v1 sin el
  campo cargan `fixed`; proyectos nuevos usan `auto`; persistence + tests
- [ ] T002 [P] `clip_analysis.py`: métricas puras de luminancia/negro, highlights,
  motion/frame-diff, blur/Laplacian, escena y actividad de audio; imports numpy/cv2
  lazy + tests con arrays sintéticos
- [ ] T003 Sampling sparse FFmpeg (≤320 px, intervalo 250 ms + refinamiento de bordes),
  memoria acotada, warnings de decode y cache atómico por fingerprint/schema/backend
- [ ] T004 Generación/ranking determinista de candidatos que caben completos:
  scoring versionado, tie-break score→confidence→tiempo, fallback earliest-usable→0,
  sin acortar `duration_sec`
- [ ] T005 API pura `select_clip_range(analysis, config)`: fixed siempre gana; auto
  devuelve `SelectedClipRange` con score/reasons; “otro momento” elige el siguiente
  candidato y persiste su índice, sin aleatoriedad
- [ ] T006 Tests `test_clip_analysis.py` con media sintética: black lead-in, freeze,
  blur, motion, sin audio, cache corrupto y fallback; selección automática evita el
  inicio muerto y manual fixed conserva exactamente el offset (SC-E20..E24)

## Phase B — Trim (spec E1, FR-E01/E02/E03)

- [ ] T007 [P] `trimmer.extract_segment(source, start, duration, *, fps=30)` como
  **generador de frames BGR streaming** con hwaccel de `hardware.py` (API cerrada —
  sin `out_path`; hallazgo #3)
- [ ] T008 [P] Exactitud `[start,start+duration]` con normalización a 30 fps (VFR
  incluido) y validación de que el clip quepa (reusa `probe()`; ValueError si no)
- [ ] T009 Tests `test_trimmer.py` con fuentes `lavfi`: duración ±1 frame, hwaccel
  usado y error si el clip no cabe (SC-E01)

## Phase C — Compose (spec E2, FR-E04/E05/E17)

- [ ] T010 [P] Blends numpy: `crossfade`, `fade_to_black` + fades globales; timeline
  secuencial y ventana `[C−td/2,C+td/2]` (total = Σ duraciones)
- [ ] T011 `wipe` + `wipe_direction`; persistence de `fade_in_sec`/`fade_out_sec`/
  `wipe_direction`; slide diferido con `NotImplementedError`
- [ ] T012 [P] `Director.resolve_segment(t)` → clip activo + blend progress, respeta
  Plan y se usa en `preview_frame`
- [ ] T013 Tests `test_composer.py`: blends p=0/0.5/1, ventanas, fades globales,
  dirección de wipe y límites (SC-E02/E03/E04/E14)

## Phase D — Overlays WYSIWYG (spec E3, FR-E06/E27; ADR-0006)

- [ ] T014 [P] `overlays.render_text_layer` (PIL → numpy RGBA → alpha composite)
- [ ] T015 [P] Contrato `ImageOverlay` + `OverlayConfig.images` + persistence
  tolerante + migración legacy `logo_*` → `images[0]` (rect derivado del anchor +
  scale; reescritura al guardar) + tests (ADR-0006; SC-E26)
- [ ] T016 `render_image_overlays()`: rect normalizado → rect en píxeles, resize con
  aspect del PNG (nunca distorsiona), `opacity`, ventana start/end, z-order
  (ADR-0006; SC-E25)
- [ ] T017 Tests `test_overlays.py`: píxeles/transparencia/opacity, rect en 16:9 y
  9:16, z-order, ventana de tiempo, migración legacy con salida idéntica y paridad
  preview==render del overlay (SC-E25/E26)

## Phase E — Análisis + planning (spec E7, ADR-0003/0005; FR-E13/E19/E21/E22)

- [ ] T018 [P] Contratos frozen `KeyEstimate`, `AudioAnalysis`, `BeatAnchor`,
  `TempoSegment`, `TempoMatchPlan`, `TransitionPlan` + persistence tolerante + tests
- [ ] T019 [P] `analysis.py`: protocolo + librosa (beat map real, tempo local/variable,
  confianza beat/downbeat, onsets, phrase, chroma, waveform, audible bounds);
  `beats[::4]` confianza downbeat cero; `_estimate_key` key-profile, nunca
  `librosa.estimate_key`
- [ ] T020 Probe EBU R128 → `integrated_lufs`/`true_peak_dbtp`
- [ ] T021 Cache de análisis por fingerprint + schema/backend version (FR-E19)
- [ ] T022 [P] `mix_planner.py`: integra `SelectedClipRange`; scoring frase→downbeat→
  fase→key→loudness→costo; ratio target/source, anchors 48 kHz, mapa beat-a-beat,
  caps 6%/2 semitonos y fallback; persiste `TransitionPlan` + `TempoMatchPlan`
- [ ] T023 CLI `analyze --json` completo; `doctor` reporta backends + license mode
- [ ] T024 Tests `test_analysis.py`/`test_planner.py`: clicks/tonos/escalas, ratios
  124↔128, cada beat ≤10 ms, tempo variable sin deriva, heuristic downbeat=0, key,
  determinismo/cache y SelectedClipRange persistido (SC-E15/E17..E24)

## Phase F — Mix + DSP (spec E4, ADR-0003/0005; FR-E14/E15/E18/E20)

- [ ] T025 [P] `audio.py` float32 48 kHz: decode una vez, equal-power, EQ de graves,
  gain LUFS, ceiling -1 dBTP, `master.wav` PCM, AAC una vez en mux
- [ ] T026 Tramo 1: adapter `atempo` + `librosa.pitch_shift`, caps, VO/BGM; fixture de
  clicks MUST medir cada beat después de `atempo`. Si excede 10 ms, el backend se
  declara incapaz para ese plan: solo se permite trim de latencia fija comprobada,
  nunca corrección que oculte drift; strict falla y normal usa corte/fade
- [ ] T027 [P] Linked A/V mapping: invertir `TempoMatchPlan` por segmentos, sample
  clock 48 kHz vs frame clock, redondeo persistido para preview==render
- [ ] T028 **Tramo 2 opcional GPL-gated**: Pedalboard/Rubber Band combinado + fallback
  observable. Test contractual MUST medir duración y spacing de clicks con 1.032258
  para demostrar que el adapter implementa el `playback_rate` canónico aun si la API
  usa una convención inversa; variable tempo, strict/best-effort y failure modes
- [ ] T029 Tests `test_audio.py`: true peak/LUFS, ducking, A/V sync, 0 encodes lossy,
  phase lock real por backend y EQ complementaria de graves

## Phase G — Encode (spec E5, FR-E08)

- [ ] T030 [P] `encoder.encode_frames`: rawvideo → codec/hwaccel + AAC desde
  `master.wav` + `FrameWriter`
- [ ] T031 Fallback hw→software (libx264) y preflight
- [ ] T032 Tests `test_encoder.py`: render corto + ffprobe, audio AAC, 0 `.tmp`

## Phase H — Director + integración (spec E5/E6/E7, FR-E09..E12)

- [ ] T033 [P] `Director.render`: frame loop vía `preview_frame`, RenderResult,
  cancelación, progreso y limpieza
- [ ] T034 Multi-formato master 16:9 + post-pass 9:16; `publish_all` con
  backup/rollback en TempWorkspace
- [ ] T035 Wiring CLI `render`/`batch` (reemplaza exit 2)
- [ ] T036 Tests end-to-end: selección automática evita black/freeze; fixed override;
  overlays WYSIWYG idénticos en preview y master (SC-E25/E26); 2–3 clips + tonos,
  sync/harmonize, ambos MP4, ffprobe, mismo SelectedClipRange/TransitionPlan/
  TempoMatchPlan en preview y render, cancel/rollback. Caso obligatorio: BGM musical
  es target y audio incidental de un clip NO se convierte en ancla
- [ ] T037 Acceptance según quickstart + actualizar README/discovery

## Dependencies & Execution Order

A y B pueden comenzar tras sus `[P]`; C/D son independientes (D no depende de A/B/C).
**E** consume los contratos/resultados de A y precede a F. G depende del contrato
FrameWriter. H integra todo al final. T028 puede quedar fuera del MVP core, pero
cualquier plan que requiera tempo variable o que no cumpla fase con `atempo` debe
degradar explícitamente; nunca se declara sincronizado sin satisfacer SC-E19.

## Parallel Opportunities

- Dentro de cada fase, tareas que tocan el mismo archivo son secuenciales.
- T002 (métricas), T007 (trim), T010 (blends) y T014/T016 (overlays) tocan módulos
  distintos.
- T019 (librosa) y T020 (R128) son independientes.

## Implementation Strategy

Construir de abajo hacia arriba: selección útil → trim → composición → overlays
WYSIWYG → análisis/planning → DSP → encode → Director. La integración valida que la
inteligencia permanece invisible: ingesta de videos, automix, preview y render, sin
controles DJ ni edición obligatoria.
