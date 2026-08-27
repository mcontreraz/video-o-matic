# Implementation Plan: Motor de render automático

**Branch**: `001-auto-mix-engine` | **Date**: 2026-08-21 | **Spec**: [spec.md](spec.md)

## Summary

Construir el producto en **9 fases incrementales (A–I)** — ver `tasks.md`, una tarea por
turno, cada una con tests, siguiendo los stubs ya existentes en `videoomatic/`. El
Director (`renderer.py`) es la única pieza que orquesta: trim → compose → overlay →
mix → encode → publicar, y **comparte la composición** entre `preview_frame(t)` y el
render (ADR-0001 Pattern A, SC-E03). Todo el hardware pasa por `hardware.py`
(ADR-0001 multi-plataforma); ningún codec macOS-only hardcodeado.

**ADR-0008 reemplaza el audio de ADR-0007**: el primer producto usable mezcla las
N pistas musicales embebidas en los videos. No existe una BGM separada. El MVP
incluye beatmatch constante, phase lock medido y retiming A/V vinculado, además de
VO y salida 16:9 predeterminada. El perfil 9:16 permanece disponible solo cuando se
solicita explícitamente (T053). Solo tareas `[MVP]` en `tasks.md` bloquean el release.

**El audio se rige por ADR-0003/0005/0008**, manteniendo analysis / mix_planner /
audio separados. El MVP analiza cada pista, persiste `TempoMatchPlan`, ejecuta ratio
constante + phase lock y mantiene A/V ligado. Key, pitch, EQ y tempo variable
permanecen post-MVP.

**La ingesta se rige por ADR-0004**: análisis sparse + selección determinista de un
rango útil por clip, persistido como `SelectedClipRange`; fixed offset sigue siendo
override. La inteligencia permanece oculta en el flujo simple.

**Los overlays se rigen por ADR-0006** (WYSIWYG): N imágenes PNG flotantes con rect
normalizado, opacidad, timing y z-order, compuestas en el Director compartido
(preview == render estructural, SC-E25/E26).

**El upgrade post-MVP J se rige por ADR-0009 (aceptado, no implementado)**: corrige primero la
normalización del canvas de preview y luego introduce un modelo temporal multicapa,
transiciones/solapamientos por frontera y video-overlay con chroma para CTA. El
timeline es una vista/controlador del Project+Plan, nunca una segunda fuente de
verdad. Zoom y Fit son transformaciones visuales; no hay time stretching.

**El upgrade independiente K (T074) protege intros vocales/a cappella en Auto Cue**:
solo elimina silencio de borde confirmado con default conservador `-55 dBFS`/
`0.5 s`, conserva audio pre-beat y mantiene el rango completo ante incertidumbre.
Requiere invalidación del cache de análisis, pero no nuevos controles GUI.

**Mapeo con discovery**: A→ingesta/selección, B→P2 trimmer, C→P3 composer,
D→P4 overlays, E→P5 análisis+planning, F→P5 mix, G→P6 encoder, H→P7 engine,
I→P8–P9 GUI/product acceptance, J→timeline multicapa/CTA post-MVP,
K→Auto Cue vocal-safe independiente.

## Technical Context

- **Language/Version**: Python 3.11+ (se testea con 3.14)
- **Dependencies core**: FFmpeg/ffprobe (PATH), numpy; `cv2`/`PIL`/`pydub` importadas
  lazy (regla AGENTS.md); audio vía filter graph FFmpeg
- **Testing**: `unittest` + fuentes sintéticas `ffmpeg lavfi` (testsrc, sine); `ffprobe`
  como oráculo de verificación
- **Target**: macOS (M1 Pro) primero; Windows/Linux por `hardware.py` (sin código
  específico de plataforma fuera de ese módulo)
- **Constraints**: memoria acotada (streaming), publicación atómica del conjunto de perfiles solicitado,
  cancelación con limpieza, determinismo (SC-E04)
- **GUI upgrade**: QGraphicsView/QGraphicsScene o abstracción equivalente para items,
  handles, selección, scroll y zoom bajo cursor; mutaciones mediante comandos puros
- **Chroma CTA**: numpy/Pillow u OpenCV lazy para máscara; FFmpeg persistente para
  decode, sin encoder macOS-only ni proceso por frame
- **Auto Cue vocal-safe**: `analysis.audible_bounds` mantiene detección streaming
  FFmpeg, política versionada y fallback conservador; beat tracking no decide el
  primer contenido audible

## Constitution Check

- Layered Engine: PASS — trimmer/composer/overlays/audio/encoder son módulos puros;
  Director orquesta; el CLI/GUI son consumidores.
- Deterministic Rendering: PASS — sin aleatoriedad; secuencia ya determinista.
- Hardware Adaptive: PASS — codec/hwaccel siempre desde `hardware.py`.
- Transactional Media Outputs: PASS — publicación atómica de todos los perfiles
  solicitados; por default es únicamente 16:9.
- Tests as Release Gates: PASS — cada fase con tests; verificación final con `ffprobe`.
- Shared Timeline Truth: PASS condicionado — `TransitionCue` y spans se persisten en
  Project y Director deriva el Plan; la escena Qt no guarda estado de render propio.

Post-design check: PASS. No se requieren excepciones constitucionales.

## Project Structure (adiciones sobre el scaffold)

```text
videoomatic/
├── clip_analysis.py # sampling sparse + ClipAnalysis/SelectedClipRange (ADR-0004)
├── trimmer.py      # extract_segment → generador de frames BGR (hwaccel)
├── composer.py     # blends numpy + resolver clip activo por t
├── overlays.py     # texto PIL + N imágenes WYSIWYG (rect normalizado, ADR-0006)
├── analysis.py     # análisis cacheado por cada pista fuente
├── mix_planner.py  # SelectedClipRange + TempoMatchPlan/phase lock persistidos
├── audio.py        # N-track mix float32 + VO; ratio constante en MVP
├── encoder.py      # pipe FFmpeg + FrameWriter + publicación
├── renderer.py     # Director.render + preview_frame + multi-format post-pass
├── gui.py          # launcher import-safe de la GUI PySide6
├── timeline.py     # contratos/operaciones temporales puras (upgrade J)
├── compositor.py   # capas activas + geometría compartida preview/render
├── timeline_widget.py # escena Qt: lanes/items/handles/zoom; sin lógica de render
├── master_preview.py  # stage WYSIWYG + chrome de selección
├── media_workers.py   # análisis, frames y render fuera del hilo Qt
tests/
├── test_clip_analysis.py
├── test_trimmer.py
├── test_composer.py
├── test_overlays.py
├── test_analysis.py
├── test_planner.py
├── test_audio.py
├── test_encoder.py
└── test_integration.py   # end-to-end con fuentes sintéticas + ffprobe
```

## Complexity Tracking

El Director sigue siendo el orquestador, pero el estado temporal se divide en tres
capas: contratos persistidos (`models`), operaciones/planificación puras (`timeline`)
y representación Qt (`timeline_widget`). `compositor` resuelve capas activas y
geometría para que master preview/render no dupliquen reglas.

Riesgos del upgrade J: migrar el texto singleton sin cambiar píxeles, evitar una
segunda timeline dentro de Qt, sostener el decoder acotado cuando coinciden dos clips
y un CTA, y mantener un solo reloj para overlap visual/audio. Se cierran en orden:
bug de canvas → contratos → modularización → compositor → interacción → cues →
preview de audio → chroma.
