# Research — Motor de render

## Decodificación: pipe rawvideo de FFmpeg vs cv2.VideoCapture

**Decisión**: decodificar fuentes con un subproceso FFmpeg (`-hwaccel` de
`hardware.py`) que escribe frames rawvideo por stdout; el trimmer los consume como
numpy (BGR) de forma *streaming*.

**Rationale**: consistente con chroma-tv Pattern C y con `hardware.py` (hwaccel
videotoolbox/d3d11va/vaapi con fallback); OpenCV no tiene backend de hw decode
portable y `cv2.VideoCapture` no expone hwaccel de forma fiable multi-plataforma.

**Alternativas**: cv2.VideoCapture (simple, sin hw), PyAV (rechazado en ADR-0001).

## Almacenamiento intermedio del trim: frames en vivo vs temp MP4

**Decisión**: `extract_segment` devuelve un **generador de frames** (sin archivo
intermedio) en el flujo normal; la variante `out_path` escribe un temp MP4 solo
cuando un consumidor lo pide (ej. preview de segmento).

**Rationale**: memoria acotada (SC-E09) y cero I/O intermedio; el composer consume
el generador directamente.

**Alternativas**: temp MP4 por clip (más I/O y disco, útil solo para reuso).

## Transiciones: numpy en el Director vs xfade de FFmpeg post-proceso

**Decisión**: blends implementados en numpy dentro de `Director.preview_frame`
(crossfade/fade-to-black/wipe/slide con alpha/geometry).

**Rationale**: ADR-0001 Pattern A — preview y render comparten la misma
composición; xfade post-proceso rompería la paridad preview=render.

**Alternativas**: filtro `xfade` en el encode (rompe SC-E03).

## Mix de audio: filter graph de FFmpeg en una pasada vs pydub

**Decisión**: el mix maestro se construye con un solo `filter_complex` de FFmpeg
(`adelay`, `volume` para ducking, `amix` sin normalizar, `loudnorm` a -1 dBFS),
sample-accurate y sin WAV temporal en el flujo normal.

**Rationale**: pydub delega en FFmpeg de todas formas (round-trips extra);
`amix`/`adelay` dan delays exactos a nivel de muestra; menos archivos temporales
(SC-E07). pydub queda como utilidad de pre-procesamiento de VO.

**Alternativas**: pydub + temp WAV (doc original; más I/O, delays menos exactos).

## Multi-formato: master único + post-pass vs re-render por formato

**Decisión**: se renderiza **una vez** el master 16:9 (1920×1080) con el Director y,
como post-pass de FFmpeg, la salida 9:16 se obtiene con center-crop
(656,0,607,1080) + scale a 1080×1920 (doc, STEP 7 opción B).

**Rationale**: mitad del costo de composición; el crop es determinista (SC-E08).

**Alternativas**: segunda pasada completa del Director por formato (más costo, más
flexibilidad futura de reframing inteligente).

## Publicación atómica multi-archivo

**Decisión**: el render escribe ambos formatos en el workspace temporal y publica
(tmp → fsync → rename) **solo si ambos tuvieron éxito**; si uno falla, ninguno se
publica y el workspace se limpia.

**Rationale**: SC-E07; el usuario nunca ve un set parcial de formatos.

## Cancelación y progreso

**Decisión**: `threading.Event` de cancelación chequeado por frame + callback
`RenderEvent` con progreso 0–100 (basado en frames). El writer recibe la cancelación
y aborta el pipe FFmpeg.

**Rationale**: patrón chroma-tv (worker + cola); el GUI encolará los eventos
(ADR-0002).
