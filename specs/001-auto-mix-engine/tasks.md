# Tasks: Motor de render automático

**Input**: `spec.md`, `data-model.md`, `research.md`, `plan.md`, ADR-0003,
ADR-0004, ADR-0005, ADR-0006, ADR-0007 (superseded audio scope), ADR-0008

**Regla de ejecución**: una tarea por turno (SDD incremental). Cada tarea deja la
suite verde. Las tareas marcadas `[P]` son prerequisito de las siguientes de su fase.
Solo las tareas `[MVP]` bloquean el primer release; `[POST-MVP]` es roadmap y no se
intercala antes de T044. T037 cierra el engine gate; T044 cierra el product gate.
Las tareas se renumeraron antes de iniciar implementación para insertar ADR-0004
(Phase A) y ADR-0006 (Phase D). ADR-0003/ADR-0005 preservan el diseño escalable;
ADR-0008 reemplaza ese límite: N pistas, ratio/phase lock constante y retiming A/V
son MVP; no existe BGM separada.

## Phase A — Ingesta + selección automática (ADR-0004, FR-E23..E26)

- [x] T001 [MVP] [P] Contratos frozen `ClipRegion`, `ClipAnalysis`, `SelectedClipRange` y
  `ClipConfig.selection_mode` (`auto|fixed`) + schema migration: proyectos v1 sin el
  campo cargan `fixed`; proyectos nuevos usan `auto`; persistence + tests
- [x] T002 [MVP] [P] `clip_analysis.py`: métricas puras de luminancia/negro,
  motion/frame-diff, freeze y blur/Laplacian; imports numpy/cv2
  lazy + tests con arrays sintéticos
- [x] T003 [MVP] Sampling sparse FFmpeg (≤320 px, intervalo 250 ms + refinamiento de bordes),
  memoria acotada, warnings de decode y cache atómico por fingerprint/schema/backend
- [x] T004 [MVP] Generación/ranking determinista de candidatos que caben completos:
  scoring versionado, tie-break score→confidence→tiempo, fallback earliest-usable→0,
  sin acortar `duration_sec`
- [x] T005 [MVP] API pura `select_clip_range(analysis, config)`: fixed siempre gana;
  auto devuelve un `SelectedClipRange` con score/reasons, sin aleatoriedad
- [x] T006 [MVP] Tests `test_clip_analysis.py` con media sintética: black lead-in, freeze,
  blur, motion, sin audio, cache corrupto y fallback; selección automática evita el
  inicio muerto y manual fixed conserva exactamente el offset (SC-E20..E24)

## Phase B — Trim (spec E1, FR-E01/E02/E03)

- [x] T007 [MVP] [P] `trimmer.extract_segment(source, start, duration, *, fps=30)` como
  **generador de frames BGR streaming** con hwaccel de `hardware.py` (API cerrada —
  sin `out_path`; hallazgo #3)
- [x] T008 [MVP] [P] Exactitud `[start,start+duration]` con normalización a 30 fps (VFR
  incluido) y validación de que el clip quepa (reusa `probe()`; ValueError si no)
- [x] T009 [MVP] Tests `test_trimmer.py` con fuentes `lavfi`: duración ±1 frame, hwaccel
  usado y error si el clip no cabe (SC-E01)

## Phase C — Compose (spec E2, FR-E04/E05/E17)

- [x] T010 [MVP] [P] Blends numpy: `crossfade` + fades globales; timeline
  secuencial y ventana `[C−td/2,C+td/2]` (total = Σ duraciones); `models.py`/
  `persistence.py`: `fade_in_sec`/`fade_out_sec` (defaults 0, tolerantes)
- [x] T011 [POST-MVP → P002] `fade_to_black`, `wipe` + `wipe_direction`; persistence de
  `wipe_direction`; slide diferido con `NotImplementedError`
- [x] T012 [MVP] [P] `Director.resolve_segment(t)` → clip activo + blend progress, respeta
  Plan y se usa en `preview_frame`
- [x] T013 [MVP] Tests `test_composer.py`: cut/crossfade p=0/0.5/1, ventanas,
  fades globales y límites (SC-E02/E03/E04/E14)

## Phase D — Overlays WYSIWYG (spec E3, FR-E06/E27; ADR-0006)

- [x] T014 [MVP] [P] `overlays.render_text_layer` (PIL → numpy RGBA → alpha composite)
- [x] T015 [MVP] [P] Contrato `ImageOverlay` + `OverlayConfig.images` + persistence
  tolerante + migración legacy `logo_*` → `images[0]` (rect derivado del anchor +
  scale; reescritura al guardar) + tests (ADR-0006; SC-E26)
- [x] T016 [MVP] `render_image_overlays()`: rect normalizado → rect en píxeles, resize con
  aspect del PNG (nunca distorsiona), `opacity`, ventana start/end, z-order
  (ADR-0006; SC-E25)
- [x] T017 [MVP] Tests `test_overlays.py`: píxeles/transparencia/opacity, rect en 16:9 y
  9:16, z-order, ventana de tiempo, migración legacy con salida idéntica y paridad
  preview==render del overlay (SC-E25/E26). Cobertura pura lista; la paridad real
  queda pendiente del wiring de `Director` en T033/T035.

## Phase E — análisis N-track + planning musical (spec E7/E8, ADR-0008)

- [x] T018 [MVP] [P] Contratos frozen mínimos `AudioAnalysis` y `TransitionPlan`,
  con campos avanzados opcionales/default-safe; persistence tolerante + tests
- [x] T019 [MVP] [P] `analysis.py`: análisis reutilizable de una fuente (BPM promedio,
  beats reales, confianza, waveform y audible bounds); imports pesados lazy
- [x] T020 [MVP] Probe EBU R128 → `integrated_lufs`/`true_peak_dbtp`
- [x] T021 [MVP] Cache de análisis por fingerprint + schema/backend version (FR-E19)
- [x] T022 [MVP] [P] `mix_planner.py`: base de `SelectedClipRange` + beat snap y
  fallback temporal determinista; persiste el plan
- [x] T023 [MVP] CLI `analyze --json`; `doctor` reporta backend disponible
- [x] T024 [MVP] Tests `test_analysis.py`/`test_planner.py`: clicks conocidos,
  confianza baja, determinismo/cache, snap dentro de un frame y SelectedClipRange
  persistido (SC-E10/E17/E20..E24)
- [x] T024a [MVP] [P] ADR-0008 schema/coordinator: eliminar BGM de Project/CLI/GUI,
  migración explícita de proyectos legacy y `AudioAnalysis` cacheado para cada
  source; validar al menos dos pistas con audio decodificable
- [x] T024b [MVP] [P] Planner N-track: `TempoMatchPlan` constante por transición,
  ratio exacto target/source, anchors 48 kHz, outgoing/master target, cap 6% y
  fallback honesto; persistencia + tests 124↔128 (nunca recíproco)

## Phase F — N-track mix + phase lock (spec E4/E8, ADR-0008)

- [x] T025 [SUPERSEDED por T025a] Base float32 48 kHz, VO/ducking, LUFS, ceiling
  -1 dBTP, `master.wav` PCM y AAC una vez; su política single-BGM queda desactivada
- [x] T025a [MVP] [P] Reemplazar routing BGM por N selected source tracks: decode
  único, transitions equal-power y todas las pistas presentes en el master
- [x] T026 [MVP] [P] Adapter constant-tempo + trim/delay del phase anchor; medir
  TODOS los beats del overlap <=10 ms, fallback limpio y fixtures 124↔128
- [x] T027 [MVP] [P] Linked A/V: aplicar el mismo `TempoMatchPlan` a audio/video,
  sample clock 48 kHz vs frame clock y redondeo persistido (<=1 frame)
- [ ] T028 [POST-MVP → P005] Pedalboard/Rubber Band GPL-gated, convenio de ratio,
  tempo variable, strict/best-effort y failure modes
- [x] T029 [SUPERSEDED por T029a] Tests del mixer base single-BGM
- [x] T029a [MVP] Tests N-track: pistas presentes, equal-power, phase <=10 ms,
  fallback, A/V <=1 frame, true peak/LUFS, ducking y 0 encodes lossy

## Phase G — Encode (spec E5, FR-E08)

- [x] T030 [MVP] [P] `encoder.encode_frames`: rawvideo → codec/hwaccel + AAC desde
  `master.wav` + `FrameWriter`
- [x] T031 [MVP] Fallback hw→software (libx264) y preflight
- [x] T032 [MVP] Tests `test_encoder.py`: render corto + ffprobe, audio AAC, 0 `.tmp`

## Phase I-1 — GUI shell de producto (ADR-0002/0008, FR-E28) — arranca ANTES de Phase H

Replanificación (pedida por el owner): la UI se adelanta. Esta primera mitad usa
solo lo ya mergeado (models + persistence + `Director.plan` + trimmer + composer +
overlays): shell de edición + preview del PLAN (secuencia/cortes/beats) +
**master preview de frames** (fotograma en el playhead, WYSIWYG 16:9, por la misma
ruta Director que usará el render).

- [x] T038 [MVP] [P] PySide6 shell import-safe: lista agregar/reordenar/eliminar
  videos, transición + texto overlay y carga/guardado
  atómico del project (models+persistence ya en main)
- [x] T038a [MVP] ADR-0008 GUI: retirar selector/estado BGM, presentar cada video
  como pista musical con estado de análisis y migrar/rechazar proyectos BGM legacy
- [x] T039 [MVP] Timeline del plan real: consume `Director.plan()` (cortes,
  duraciones, snaps, beat grid con `BeatInfo`) y pinta beat-ruler + lanes sobre
  datos reales — preview de SECUENCIA (reemplaza los `_SAMPLE_*` del scaffold)
- [x] T040 [MVP] **Master frame preview**: fotograma en el playhead decodificado
  por `trimmer` desde el clip activo (`Director.resolve_segment` + `composer.compose`
  + `render_overlay_frame` — la misma ruta WYSIWYG del render) en el MediaWorker
  (QThread) → QImage 16:9; playhead navegable (click en el timeline), estado
  inválido sin clips y descarte de resultados obsoletos por generación
- [x] T041 [MVP] Smoke launch `python -m videoomatic gui` (offscreen) + tests de
  wiring de la shell (import-safe, carga/guardado, reorden/delete, master preview)

## Phase H — Director + integración (spec E5/E6/E7, FR-E09..E12)

- [x] T033 [MVP] [P] `Director.render`: frame loop vía `preview_frame`, RenderResult,
  cancelación, progreso y limpieza
- [x] T034 [MVP] Multi-formato master 16:9 + post-pass 9:16; `publish_all` con
  backup/rollback en TempWorkspace
- [x] T035 [MVP] Wiring CLI `render` (reemplaza exit 2); batch queda post-MVP
- [x] T036 [MVP] Tests end-to-end: selección automática evita black/freeze; fixed override;
  overlays WYSIWYG idénticos en preview y master (SC-E25/E26); 2–3 clips + tonos,
  tracks 124↔128 phase-locked, ambos MP4, ffprobe, mismo SelectedClipRange y
  TransitionPlan en preview/render, cancel/rollback. Todas las pistas fuente deben
  oírse; no existe ruta BGM que las silencie
- [x] T037 [MVP] Engine acceptance según quickstart + actualizar README/discovery

## Phase I-2 — Preview full + render desde la GUI (post-Phase H)

- [x] T042 [MVP] Preview full vía `preview_frame` (mismo Director, SC-E25): scrub
  del playhead con blending/overlays completos + acción primaria “Automix &
  Render” (necesita T033); overlays por rect normalizado (drag post-MVP,
  P006/GUI) — el master preview de T040 queda como base WYSIWYG
- [x] T043 [MVP] RenderWorker con progreso/cancelación responsiva, estado de error y
  acción abrir carpeta de salida; cola acotada según ADR-0001/0002 (necesita T033)
- [x] T044 [MVP] Tests de wiring end-to-end de la GUI + product acceptance
  ingesta→preview→render (SC-E27; T053: salida única 16:9)
- [x] T045 Preview transport: Play/Pause/Stop sobre el plan real (T040/T042) —
  playhead animado por wall-clock (QTimer ≈30 Hz), frames decodificados
  off-thread a lo sumo uno en vuelo (generation guard), pause congela el frame,
  stop rebobina a 0:00, fin de plan pausa automático, Espacio alterna play/pause
  (sin robar tecleo en campos de texto)
- [x] T046 Preview continuo (enmienda ADR-0002): decoder FFmpeg persistente
  (`preview.PersistentFrameDecoder`, un pipe por fuente, software-only, seek con
  `-ss` en saltos, LRU de 2 pipes para transiciones) servido a
  `Director.preview_frame(decoder=...)` — composición idéntica al render
  (FR-E11); scrub/pause/stop usan la ruta por-frame exacta; audio de preview del
  source activo vía QMediaPlayer sobre el mismo reloj wall-clock (degradado a
  video-only sin Qt Multimedia); 1 lanzamiento de ffmpeg por fuente por
  reproducción, nunca por frame
- [x] T047 Overlays PNG interactivos (enmienda ADR-0006): lista de imágenes en el
  editor (añadir/remover con diálogo de archivo, z_order = orden de lista),
  selección directa en el preview (hit-test topmost por z_order), arrastre para
  mover y handle inferior-derecho para redimensionar (aspect-kept) escribiendo
  rects normalizados x/y/width; chrome de selección GUI-only (nunca en
  `preview_frame` ni en export); roundtrip de persistencia; el drag de texto
  libre queda como tarea de migración de contrato separada (ADR-0006 §3)
- [x] T048 Texto WYSIWYG (ADR-0006 §3, migración de contrato + drag): modelo
  `text_anchor`/`text_x`/`text_y` (colocación libre normalizada; `text_position`
  legacy migra a free con el margen del master 1920×1080 embebido → output
  idéntico en el render), `render_text_layer` con ruta free + `text_bbox`
  compartido (el chrome abraza el texto renderizado), persistencia canónica
  (save escribe free, load migra presets), GUI sin combo de posición — el texto
  se selecciona y arrastra en el preview igual que los PNG (las imágenes ganan
  en hit-test porque se renderizan encima)
- [x] T057 Smooth motion (interpolación a 60fps): checkbox "Smooth motion (60 fps)"
  en Controls (default ON). Para fuentes < 60fps el pipe del render aplica
  `minterpolate` (mi_mode=mci, motion-compensated) → frames intermedios reales
  → 24fps se ve genuinamente fluido a 60fps (0.4× real-time aprox; OFF vuelve a
  cadencia uniforme rápida). El preview sigue a la fps nativa (interactivo)
- [x] T058 Retirar Smooth motion y acelerar render en Mac: se elimina el control
  y `minterpolate`; el output conserva la cadencia nativa uniforme de T056. El
  decoder persistente del render usa el hwaccel detectado (`videotoolbox` en
  macOS) con fallback a software si falla antes del primer frame; el preview
  interactivo permanece software-only para cierre y scrub predecibles
- [x] T059 Duración exacta del audio maestro con priming Opus/AAC: los segmentos
  se rebasan antes de `apad` y el mix final se pad/trim-ea sobre el reloj de
  48 kHz. Un MP4/Opus que decodifica 48 muestras corto ya produce exactamente
  96.000 muestras para 2 s y no aborta el render por `1.999 != 2.000`
- [x] T062 Reintento post-cancel + BPM por canción en Videos: el botón de render
  se habilita solo después de `QThread.finished` y el worker se libera antes de
  crear el siguiente; el SelectionWorker devuelve BPM/confianza de cada fuente
  y la lista muestra estado analizando/no detectado o `92.3 BPM (96%)`
- [x] T061 Preservar transición de Controls en fallback BPM: la calificación
  decide retiming/phase-lock, no la transición. Un ratio fuera del 6% conserva
  kind + duración y usa crossfade equal-power; solo `cut` queda seco y el plan
  sigue informando honestamente que no hubo sincronización
- [x] T063 Auto Cue + automix integrado: los clips `auto` usan los límites
  audibles detectados para ubicar cue-in/cue-out y reservan media transición a
  cada lado del corte. El master resta el solapamiento real, mezcla ambas
  canciones durante toda la transición de Controls y elimina pausas de
  intros/outros silenciosos; los rangos `fixed` permanecen exactos
- [x] T064 Fórmula BPM y corrección half/double-time: el BPM se deriva como
  `60 / mediana(intervalos entre beats)` y se normaliza al rango musical
  90–180. Una detección 69,84 pasa a 139,68 BPM y la rejilla se expande para
  que cortes/beatmatch usen beats reales intermedios; caché e-5 invalida los
  valores antiguos calculados directamente por el backend
- [x] T065 Crossfade inicial de 20 s: los proyectos nuevos de la GUI parten con
  `crossfade` y 20 segundos, duración validada por el usuario como mezcla
  perceptible. Proyectos cargados conservan su valor persistido y fuentes más
  cortas siguen limitando automáticamente el control al máximo válido
- [x] T060 Timeline comprensible y desplazable: la barra horizontal siempre
  visible, rueda/trackpad sobre cualquier eje desplaza la secuencia, el viewport
  sigue el playhead y el encabezado explica V (clips), A (audio), beats y línea
  de posición. Sigue siendo navegación/visualización del plan automático, no
  edición manual
- [x] T056 Cadencia = fps de la fuente (fluidez absoluta): el pulldown 24->30 deja
  rachas irregulares de 33/66ms que se perciben como micro-freezes. Ahora plan,
  preview y render usan la fps de la fuente cuando es consistente
  (effective_fps): 24fps -> output 24fps con cadencia uniforme. El timer de
  playback sigue la fps del plan; el probe reporta la fps; RenderWorker acepta
  fuente única (antes ADR-0008 exigía >=2 y un video solo fallaba)
- [x] T055 Cadencia de frames fluida (preview y render): el decoder persistente
  normaliza a la fps objetivo (`-vf fps=N`, FR-E01) — sin eso, una fuente 24fps
  alimentando la timeline de 30fps reproducía en cámara lenta con tironeos y
  golpeaba EOF al final. Además: hold del último frame cuando el request queda
  en/atrás del pipe (el clip saliente de una transición se clampa a su último
  frame decodificable) — nunca lee más allá del EOF ni cae al fallback por-frame.
  Verificado: render de fuente 24fps → MP4 30fps con el conteo completo de frames
- [x] T054 Abrir carpeta de salida: el botón "Open output folder" resuelve la ruta a
  ABSOLUTA (el out dir por default era relativo al CWD → QUrl.fromLocalFile no
  abría nada en macOS); crea la carpeta si falta y avisa si no puede abrirla
- [x] T053 Salida única 16:9 (pedido del usuario: "no quiero tiktok, solo un video
  en formato 16:9"): el render por default genera UN solo MP4 1920×1080; se quita
  el perfil tiktok 9:16 del default (config/CLI/GUI); el perfil sigue disponible
  solo vía lista explícita de profiles
- [x] T051 Video completo por default + duración por clip: al agregar un video el
  clip usa la DURACIÓN COMPLETA de la fuente (cambio de producto sobre el tope de
  5s de ADR-0007 — pedido del usuario "toma el video completo"); nuevo control
  "Clip duration (s)" en el tab Videos para ajustar la longitud de cada clip
  (fuentes no probeables siguen con el default de 5s)
- [x] T050 Preview fluido: pipeline de preview a media resolución
  (`PREVIEW_SCALE=0.5` — decode y compose a ~540p con `font_scale` para texto,
  WYSIWYG intacto porque el widget muestra el frame compuesto; el render sigue
  a resolución completa), selección automática movida a su propio `SelectionWorker`
  (nunca bloquea la entrega de frames), y lane de prioridad en el MediaWorker
  (el bloqueo del loop vive en la cola de frames — un frame job se toma al
  instante; el análisis/probe se drena solo cuando no hay frames). Medido: de
  ~4fps con cortes a ~27-30fps entregados
- [x] T049 Layout de dos columnas (enmienda ADR-0002): splitter horizontal —
  izquierda con tabs **Controls** (nombre, sync BPM, transición, texto,
  imágenes PNG, fades, render/progreso/cancelar/abrir) y **Videos** (lista +
  add/remove/reorder); derecha con el **master preview persistente + transporte
  + timeline juntos** (el preview no se mueve al cambiar de tab); el shell
  apilado vertical anterior queda reemplazado

## Phase J — Timeline multicapa, overlap editable y CTA chroma (post-MVP)

Cada tarea se ejecuta en su propia iteración SDD y deja toda la suite verde. T066 es
un bug bloqueante observado en el producto; T067–T073 permanecen sin implementar.

- [x] T066 [BUG] [FR-E29/SC-E28] Normalizar el canvas del master preview antes de cualquier blend:
  fuentes con resolución/orientación distintas deben llegar con el mismo shape en
  reproducción persistente y scrub exacto. Añadir validación contextual en composer,
  fixtures 16:9↔9:16, prueba dentro del crossfade y paridad con el canvas de render
  - Hecho en `renderer.Director.preview_frame`: los dos fotogramas que entran a un
    blend se normalizan al canvas del master (perfil × preview_scale, contain/pillarbox
    vía `_reframe`) antes de `composer.compose`; si aún divergen se lanza `ValueError`
    con los shapes y clips (contexto accionable, no el broadcast de numpy). Cubre
    preview persistente, scrub exacto y render (su decoder ya entregaba el canvas).
    Tests nuevos en `tests/test_render.py::TestMixedShapeCanvas`; suite completa en verde.
- [x] T067 [CONTRACT] [FR-E31/E33/E37] Implementar el contrato de ADR-0009: modelo temporal persistible con IDs estables,
  `TimelineSpan`, texto/imagen/video-overlay tipados y `TransitionCue` por frontera
  (`auto|manual`, kind, overlap). Migrar el texto/images legacy sin cambiar salida;
  `TransitionConfig` permanece como default. Sin GUI ni chroma todavía
  - Hecho en `timeline.py`: `TimelineSpan`/`TextTimelineItem`/`ImageTimelineItem`/
    `VideoTimelineItem`/`TransitionCue`/`Timeline` (frozen, validables) + `to_dict`/
    `from_dict`. `timeline_from_project` deriva el `Timeline` (cues `auto`) y
    `overlay_config_from_timeline` lo reconstruye sin cambiar la salida (test de
    paridad píxel a píxel en `tests/test_timeline.py`); `transition_for_boundary`
    resuelve (kind, overlap) con override `manual`. `Project.timeline` opcional +
    round-trip tolerante en `persistence`. Suite completa en verde (578 tests).
- [x] T068 [REFACTOR] [FR-E36] Separar el monolito `gui_impl.py` en timeline widget, master
  preview, media workers y controlador/comandos de edición. Movimiento mecánico y
  tests de wiring equivalentes; ninguna capacidad o píxel debe cambiar
- [ ] T069 [COMPOSITOR] [FR-E38/SC-E29] Compositor multicapa extensible compartido por Director:
  activación por tiempo, z-order, geometría/hit regions y texto/imágenes migrados.
  MasterPreview consume la geometría común; pruebas full-res píxel a píxel y paridad
  geométrica del preview escalado
- [ ] T070 [GUI] [FR-E30/E32/E35/SC-E29/E30] Timeline multicapa editable: lanes para clips/transiciones/overlays,
  selección y handles, drag de cuerpo para mover overlays, handles para ventana,
  playhead común y actualización inmediata del master preview. Escala temporal
  dinámica con Cmd+rueda (macOS), Ctrl+rueda (Windows/Linux), scroll normal, +/− y
  Fit; zoom no modifica Project ni implementa time stretching
- [ ] T071 [PLAN] [FR-E33/E34/SC-E31/E32] Transiciones y solapamientos por unión: pintar/select `TransitionCue`,
  inspector de tipo/segundos y handles de overlap; cues manuales sobreviven a
  AutoMix, cues auto heredan el `TransitionConfig` efectivo (20 s solo en proyectos
  nuevos de GUI). Unificar duración total y ventanas del compositor/audio sin doble
  deducción, con validación de que el overlap cabe en ambos clips
- [ ] T072 [PREVIEW AUDIO] [E12.6/SC-E34] Audición del overlap en transporte: dos fuentes activas y
  ganancias coherentes con el cue durante crossfade, cola acotada y teardown seguro.
  El DSP/retiming no reproducible en tiempo real se etiqueta render-only; nunca se
  declara una paridad de audio inexistente
- [ ] T073 [CHROMA] [FR-E37/SC-E33/E34] `VideoOverlay` CTA muted/play-once: decoder persistente acotado,
  key color, tolerancia, softness y spill suppression; agregar/mover/redimensionar y
  trim temporal desde timeline/master preview. Render corto sintético + ffprobe,
  memoria/FFmpeg acotados y actualización documental al completar la entrega

## Phase K — Auto Cue vocal-safe (post-MVP, independiente)

- [x] T074 [AUTO CUE] [E14/FR-E39/SC-E35] Hacer conservadora la detección de
  silencio de borde: constantes nombradas con default `-55 dBFS` y `0.5 s`, sin
  snap obligatorio al primer beat ni recorte de material vocal pre-beat. Mantener
  pausas interiores, rangos `fixed` y fallback de rango completo ante silencio/fallo;
  invalidar el schema de cache. Agregar fixtures FFmpeg para silencio real + intro
  suave/a cappella a `-50 dBFS` + beats tardíos, caso desde t=0, silencio total y
  regresión del overlap T063. Actualizar `doc/discovery.md` al completar y validar con
  suite completa + `compileall`
  - Hecho en `analysis.audible_bounds`: constantes `SILENCE_NOISE_DB=-55.0` /
    `SILENCE_MIN_DUR_SEC=0.5` (overridables); `ANALYSIS_VERSION` sube a `e-6`
    para invalidar caches. `mix_planner.plan_mix` ancla el auto cue a
    `audible_start_sec` (primera muestra audible), nunca al primer beat. Tests en
    `tests/test_analysis.py::TestAudibleBoundsConservative` (silencio real, intro
    `-50 dBFS`, silencio total→rango completo, desde t=0, pausa interior) y
    `tests/test_planner.py::test_auto_cue_never_snaps_to_late_beat` (regresión T063 /
    SC-E35). `doc/discovery.md` actualizado. Suite completa en verde (553 tests).

## Dependencies & Execution Order

A y B pueden comenzar tras sus `[P]`; C/D son independientes (D no depende de A/B/C).
**E** consume los contratos/resultados de A y precede a F. G depende del contrato
FrameWriter. **I-1 (T038–T041) puede ejecutarse antes de H** — el master preview
(T040) decodifica por `trimmer` + `resolve_segment` + `composer` + overlays (todo
mergeado), por la misma ruta WYSIWYG que usará el render; **I-2 (T042–T044, preview
full + render worker) requiere T033 (Phase H)**. T024a–T027 sí bloquean el MVP;
T028 y T011 no son dependencias del MVP.
Un flag diferido debe rechazarse con error claro, nunca degradarse silenciosamente ni
declararse aplicado.

Phase J es estrictamente secuencial: T066 → T067 → T068 → T069 → T070 → T071 →
T072 → T073. El chroma no se implementa sobre el compositor actual hardcodeado y la
escena Qt nunca precede al contrato temporal. Cada PR marca solo su propia tarea.

T074 puede comenzar desde T066/main y **no depende de T067–T073**. No agrega un
control de sensibilidad a la GUI: esta tarea cambia la política automática y su cache.

## Backlog post-MVP (no bloquea T037 ni T044)

- [ ] P001 Scoring audio/escenas, múltiples highlights y UX “otro momento”
- [x] P001a Scoring de audio + highlights múltiples (capa pura): `SelectionConfig.audio_weight`
  (onset density + bonus de frase), `audio_score` real en `ClipRegion`,
  `select_clip_range(candidate_index=…)` → “otro momento” (más allá del ranking →
  vuelve al mejor con razón), `select_all_ranges` (fixed/auto + candidate_indices
  + audio), `Director.plan(ranges=…)` para timeline WYSIWYG con el render
- [x] P001b UX “otro momento” en el GUI: worker de selección (sample_clip visual
  cacheado + analyze_audio + select_all_ranges con audio_weight=0.35, off-thread),
  ranges en el plan del preview (`Director.plan(ranges=…)`) y en los frame jobs,
  RenderWorker recibe ranges para `plan_mix`, botón **Otro momento** (tab Videos)
  que avanza el candidate_index de cada clip; degradación limpia si una fuente no
  es muestreable
- [x] P002 Fade-to-black y wipe; slide continúa diferido por FR-E05
- [x] P003 Key Krumhansl-Schmuckler, onsets y frases best-effort; la grilla
  `beats[::4]` es solo heurística legacy de compás y no califica como downbeat
- [x] P003a Key-profile estimator (Krumhansl-Schmuckler) + onsets/frases
  best-effort — extraído del viejo T019, asignado a P003
- [ ] P003b Detector de downbeats con confianza explícita; retirar la heurística
  `beats[::4]` de cualquier contrato que pueda interpretarla como detección real
- [ ] P004 Mejoras de backend/quality sobre el beatmatch constante ya obligatorio
- [ ] P005 Tempo variable con `TempoMatchPlan` y Pedalboard/Rubber Band license-gated
- [ ] P006 Retiming A/V variable-tempo, pitch/harmonía y EQ complementaria DJ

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
