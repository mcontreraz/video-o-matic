# Research — Motor de render

## Modelo de timeline: secuencial con ventana centrada en el corte (hallazgo #1)

**Decisión**: el timeline es **secuencial** — el clip i+1 inicia cuando termina el i
(total = Σ duraciones, sin reducción por solape). La transición en el corte C se
blendea en la ventana `[C − td/2, C + td/2]` (p=0→outgoing, p=1→incoming).

**Rationale**: mantiene los snaps de BPM en posiciones acumuladas predecibles
(SC-E10), cada clip conserva su duración configurada, y la duración total es
determinista. La alternativa (solape real: clip i+1 inicia en `C − td`) reduce el
total y desplaza todos los cortes posteriores, complicando el beat grid.

**Alternativas**: solape con reducción de duración (rechazada); ventana `[C, C+td]`
(asimétrica, rechazada por asimetría visual).

## Detección de key: Krumhansl-Schmuckler sobre chroma (hallazgo #2)

**Decisión**: librosa **no expone `estimate_key`** en su API documentada (verificado);
la key se implementa en `analysis._estimate_key(chroma)` sobre
`librosa.feature.chroma_cqt` con perfiles Krumhansl-Schmuckler (mayor/menor) —
correlación de Pearson sobre los 12 bins y elección del máximo. Sin dependencia
nueva; testable con escalas sintéticas.

**Rationale**: patrón estándar de la comunidad (vgi-audio, coda) sobre features de
librosa; evita una dependencia extra solo para key.

**Alternativas**: `librosa.estimate_key` (no existe en la API — corregido), essentia
`key` (dependencia pesada), heurísticas de energía por bin (menos precisas).

## Sync A/V: estirar audio Y video con el mismo ratio (hallazgo #4)

**Decisión**: `sync_clip_audio_to_bpm` estira el audio (`atempo`) **y** el video
(`setpts=PTS/ratio`) del clip con el mismo ratio `target_bpm / source_bpm`; la
duración efectiva del clip pasa a `duration_sec / ratio` y el `Plan` la usa.

**Rationale**: atempo cambia la duración del audio; estirar solo audio desincronizaría
A/V (hallazgo #4). Estirar ambos mantiene el sync y el clip "juega" a la velocidad del
tempo objetivo (ratio 0.5–2.0 por instancia; encadenar para ratios mayores).

**Alternativas**: solo audio (desync), loop/pad del audio al largo original (artificios
de ritmo), recorte del video al nuevo largo (pierde contenido).

## Cortes beats + picos: tie-break, nunca fuera del grid (hallazgo #5)

**Decisión**: los cortes caen **siempre en el beat grid** (SC-E10). Los onsets son un
**desempate** entre beats candidatos dentro de ±½ beat del snap — el beat con onset
gana; si no hay onset cercano, se usa el beat más cercano.

**Rationale**: elimina la ambigüedad de FR-E16 ("beat prefiriendo picos" vs "moverlo
al onset"); la regla central (cortes en beats) nunca se rompe (SC-E13 = refinamiento
de SC-E10, no contradicción).

## Mix de audio: una pasada que escribe el WAV maestro en el workspace (hallazgo #7)

**Decisión**: el filter graph (`adelay`/`volume`/`amix`/`loudnorm`) corre **una vez**
y escribe `master.wav` en el `TempWorkspace`; el encoder lo muxea desde ese archivo.
Nada de mezcla "en vivo" al pipe: los contratos de `audio.py`, `encoder.py` y
`data-model.md` quedan consistentes (WAV intermedio como único contrato).

**Rationale**: mux desde archivo es robusto y sample-accurate; elimina la
contradicción documental (research decía "sin WAV temporal" mientras el código
esperaba uno).

## Publicación transaccional: commit con backup/rollback (hallazgo #6)

**Decisión**: `TempWorkspace.publish_all()` hace commit multi-archivo con
**backup/rollback**: `.bak` de destinos existentes → `os.replace` de todos → ante
cualquier fallo, restaurar `.baks` y borrar publicados → `.bak` se eliminan solo al
éxito total. (Dos `os.replace` consecutivos no son atómicos.)

**Rationale**: SC-E07 (el usuario nunca ve un set parcial ni pierde salidas previas);
espeja el patrón de chroma-tv (backup + restauración).

**Alternativas**: publicación por directorio (carpeta por render, cambia el contrato
de nombres), manifest de consistencia (más estado que mantener).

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
se encadena para ratios mayores) **junto con `setpts` en el video** (mismo ratio —
ver "Sync A/V" arriba).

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

**Decisión**: el render escribe ambos formatos en el workspace temporal y publica con
**commit + backup/rollback** (`publish_all`, ver decisión "Publicación transaccional"):
solo si ambos formatos tuvieron éxito; si uno falla, ninguno se publica y los previos
se restauran desde `.bak`.

**Rationale**: SC-E07; el usuario nunca ve un set parcial de formatos.

## Cancelación y progreso

**Decisión**: `threading.Event` de cancelación chequeado por frame + callback
`RenderEvent` con progreso 0–100 (basado en frames). El writer recibe la cancelación
y aborta el pipe FFmpeg.

**Rationale**: patrón chroma-tv (worker + cola); el GUI encolará los eventos
(ADR-0002).
