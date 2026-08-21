# Implementation Plan: Motor de render automático

**Branch**: `001-auto-mix-engine` | **Date**: 2026-08-21 | **Spec**: [spec.md](spec.md)

## Summary

Construir el motor en **8 fases incrementales (A–H)** — ver `tasks.md`, una tarea por
turno, cada una con tests, siguiendo los stubs ya existentes en `videoomatic/`. El
Director (`renderer.py`) es la única pieza que orquesta: trim → compose → overlay →
mix → encode → publicar, y **comparte la composición** entre `preview_frame(t)` y el
render (ADR-0001 Pattern A, SC-E03). Todo el hardware pasa por `hardware.py`
(ADR-0001 multi-plataforma); ningún codec macOS-only hardcodeado.

**El audio se rige por ADR-0003 y ADR-0005** (analysis / mix_planner / audio separados,
`TransitionPlan` + `TempoMatchPlan` persistidos, ratio target/source, phase lock,
reloj de muestras, loudness EBU R128, gate de licencia)
en **dos tramos**: tramo 1 = core distributable (T018–T027); tramo 2 = Pedalboard/
Rubber Band opcional y GPL-gated (T028).

**La ingesta se rige por ADR-0004**: análisis sparse + selección determinista de un
rango útil por clip, persistido como `SelectedClipRange`; fixed offset sigue siendo
override. La inteligencia permanece oculta en el flujo simple.

**Los overlays se rigen por ADR-0006** (WYSIWYG): N imágenes PNG flotantes con rect
normalizado, opacidad, timing y z-order, compuestas en el Director compartido
(preview == render estructural, SC-E25/E26).

**Mapeo con discovery**: A→ingesta/selección, B→P2 trimmer, C→P3 composer,
D→P4 overlays, E→P5 análisis+planning, F→P5 mix, G→P6 encoder, H→P7–P9 integración.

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
├── analysis.py     # protocolo analizador + librosa (AudioAnalysis, KeyEstimate)
├── mix_planner.py  # TransitionPlan + TempoMatchPlan puros (ADR-0003/ADR-0005)
├── audio.py        # mix float32 + DSP (tramo 1 atempo/librosa; tramo 2 pedalboard)
├── encoder.py      # pipe FFmpeg + FrameWriter + publicación
├── renderer.py     # Director.render + preview_frame + multi-format post-pass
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
mayor es selección+planning+DSP → se cubre con media sintética, clicks y `ffprobe`.
