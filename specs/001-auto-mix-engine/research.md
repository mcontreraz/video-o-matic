# Research — Motor de render

## Análisis de audio: librosa como capa única (vs aubio / essentia)

**Decisión**: `analysis.py` usa **librosa ≥ 0.10.1** como capa única: `beat_track`
(BPM/beats), `onset_detect` (picos), `estimate_key` (tonalidad) y waveform desde
`librosa.load`. `aubio` queda solo como fallback de BPM (no cubre key/chroma).

**Rationale**: una dependencia cubre las 5 necesidades (BPM, beats, picos, waveform,
key) con una API coherente; aubio es más rápido pero incompleto; essentia agrega peso
sin ganancia real para este alcance.

**Alternativas**: aubio solo (falta key), essentia (más lento de instalar, APIs duras),
librosa+pydub (redundante).

## Time-stretch preservando key: ffmpeg `atempo` vs librosa `time_stretch`

**Decisión**: el sync de audio de clips al BPM de la música (`sync_clip_audio_to_bpm`)
usa **ffmpeg `atempo`** (time-stretch con pitch intacto, ratio 0.5–2.0 por instancia;
se encadena para ratios mayores).

**Rationale**: ffmpeg ya está en la cadena (sin dependencia nueva), es sample-accurate
y preserva la tonalidad — exactamente "aumentar tempo con key". El ratio se calcula
como `target_bpm / source_bpm` (source_bpm detectado si no se pasa).

**Alternativas**: `librosa.effects.time_stretch` (phase vocoder en CPU, calidad ok pero
costo y fuera de la cadena ffmpeg).

## Pitch-shift preservando tempo: librosa `pitch_shift` (armonización)

**Decisión**: `harmonize_to_key` usa **`librosa.effects.pitch_shift`** con `n_steps`
en semitonos entre la key detectada y la key objetivo de la música (círculo de
quintas para elegir la más cercana).

**Rationale**: semitone-accurate y preserva el tempo; es pre-procesamiento del audio
del clip (una vez por clip), no por frame.

**Alternativas**: ffmpeg `asetrate + aresample` (cambio de pitch crudo, resamplea y
cambia duración), librubberband (depende del build de ffmpeg).

## Cortes beats + picos combinados

**Decisión**: `Director.plan` snap-ea a beats (como hoy) y, con `onsets_sec`
disponibles, re-ubica el corte al pico más cercano dentro de tolerancia (½ beat o
±0.15 s) — el corte cae en un beat o en un pico (SC-E13).

**Rationale**: los cortes en transients suenan naturales y "pegados" a la música;
mantener el beat grid como ancla evita cortes arbitrarios.

## Transiciones de video: superposición, fades, barrido

**Decisión**: en el Director (numpy), 4 transiciones + fades globales:

- **superposición (crossfade)**: blend alfa — `outgoing*(1-p) + incoming*p`, p∈[0,1].
- **fades (fade-to-black)**: dip — outgoing funde a negro (p∈[0,0.5]), luego incoming
  aparece desde negro (p∈[0.5,1]).
- **barrido (wipe)**: reveal direccional — la frontera avanza según `wipe_direction`
  (`left-right` default) con borde **smoothstep** (evita dientes de sierra).
- **fades globales**: `fade_in_sec`/`fade_out_sec` del project aplican sobre el master
  completo (desde negro en t=0, a negro en el final).
- **slide diferido**: registrado en `TRANSITION_KINDS` por compatibilidad de carga,
  sin implementar en esta iteración (no es parte de las "básicas").

**Rationale**: ADR-0001 Pattern A — numpy dentro del Director mantiene preview==render
(SC-E03). Todas comparten la firma `blend(outgoing, incoming, p)`.

**Alternativas**: `xfade`/`gegl` de FFmpeg post-proceso (rompe SC-E03); slide con
geometry (futuro).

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
