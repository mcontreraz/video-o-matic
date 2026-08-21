# Implementation Plan: Motor de render automático

**Branch**: `001-auto-mix-engine` | **Date**: 2026-08-21 | **Spec**: [spec.md](spec.md)

## Summary

Construir el producto en **9 fases incrementales (A–I)** — ver `tasks.md`, una tarea por
turno, cada una con tests, siguiendo los stubs ya existentes en `videoomatic/`. El
Director (`renderer.py`) es la única pieza que orquesta: trim → compose → overlay →
mix → encode → publicar, y **comparte la composición** entre `preview_frame(t)` y el
render (ADR-0001 Pattern A, SC-E03). Todo el hardware pasa por `hardware.py`
(ADR-0001 multi-plataforma); ningún codec macOS-only hardcodeado.

**ADR-0007 congela el release gate**: el primer producto usable admite una sola BGM,
usa sus beats para cortes visuales, silencia audio incidental de los videos, mezcla
VO y renderiza ambos formatos. No estira media ni intenta mezclar canciones fuente.
Solo tareas `[MVP]` en `tasks.md` bloquean el release.

**El audio escala según ADR-0003 y ADR-0005**, manteniendo analysis / mix_planner /
audio separados y contratos compatibles. Para el MVP solo se implementan análisis
básico de una BGM y loudness EBU R128. `TempoMatchPlan`, phase lock, key, pitch,
retiming A/V, `atempo` y Pedalboard/Rubber Band permanecen post-MVP.

**La ingesta se rige por ADR-0004**: análisis sparse + selección determinista de un
rango útil por clip, persistido como `SelectedClipRange`; fixed offset sigue siendo
override. La inteligencia permanece oculta en el flujo simple.

**Los overlays se rigen por ADR-0006** (WYSIWYG): N imágenes PNG flotantes con rect
normalizado, opacidad, timing y z-order, compuestas en el Director compartido
(preview == render estructural, SC-E25/E26).

**Mapeo con discovery**: A→ingesta/selección, B→P2 trimmer, C→P3 composer,
D→P4 overlays, E→P5 análisis+planning, F→P5 mix, G→P6 encoder, H→P7 engine,
I→P8–P9 GUI/product acceptance.

## Technical Context

- **Language/Version**: Python 3.11+ (se testea con 3.14)
- **Dependencies core**: FFmpeg/ffprobe (PATH), numpy; `cv2`/`PIL`/`pydub` importadas
  lazy (regla AGENTS.md); audio vía filter graph FFmpeg
- **Testing**: `unittest` + fuentes sintéticas `ffmpeg lavfi` (testsrc, sine); `ffprobe`
  como oráculo de verificación
- **Target**: macOS (M1 Pro) primero; Windows/Linux por `hardware.py` (sin código
  específico de plataforma fuera de ese módulo)
- **Constraints**: memoria acotada (streaming), publicación atómica multi-formato,
  cancelación con limpieza, determinismo (SC-E04)

## Constitution Check

- Layered Engine: PASS — trimmer/composer/overlays/audio/encoder son módulos puros;
  Director orquesta; el CLI/GUI son consumidores.
- Deterministic Rendering: PASS — sin aleatoriedad; secuencia ya determinista.
- Hardware Adaptive: PASS — codec/hwaccel siempre desde `hardware.py`.
- Transactional Media Outputs: PASS — publicación atómica solo si ambos formatos OK.
- Tests as Release Gates: PASS — cada fase con tests; verificación final con `ffprobe`.

Post-design check: PASS. No se requieren excepciones constitucionales.

## Project Structure (adiciones sobre el scaffold)

```text
videoomatic/
├── clip_analysis.py # sampling sparse + ClipAnalysis/SelectedClipRange (ADR-0004)
├── trimmer.py      # extract_segment → generador de frames BGR (hwaccel)
├── composer.py     # blends numpy + resolver clip activo por t
├── overlays.py     # texto PIL + N imágenes WYSIWYG (rect normalizado, ADR-0006)
├── analysis.py     # una BGM en MVP; campos avanzados quedan default-safe
├── mix_planner.py  # SelectedClipRange + snap visual; TempoMatchPlan post-MVP
├── audio.py        # mix float32 BGM/VO o fuente intacta; stretch post-MVP
├── encoder.py      # pipe FFmpeg + FrameWriter + publicación
├── renderer.py     # Director.render + preview_frame + multi-format post-pass
├── gui.py          # shell mínima PySide6 sobre Director; sin timeline/controles DJ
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

El Director es la única pieza con acoplamiento real; el resto
son funciones puras con contractos simples (FrameWriter, generadores). El riesgo
mayor del MVP es cerrar el camino vertical selección→render. Se cubre con media
sintética, clicks de una BGM y `ffprobe`; la investigación DSP no retrasa ese gate.
