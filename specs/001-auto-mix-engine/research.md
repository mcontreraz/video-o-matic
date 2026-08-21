# Research — Motor de render

## Corte de alcance para el MVP (ADR-0007)

El release inicial usa una sola BGM como ancla, sus beats únicamente para cortes
visuales y audio fuente silenciado cuando existe BGM. Sin BGM conserva audio fuente
sin transformarlo. Las decisiones de key, tempo/phase lock, retiming A/V y backends
DSP documentadas abajo siguen siendo investigación y contratos **post-MVP**; no son
dependencias del acceptance run T037.

## Adopción futura de ADR-0003 (post-MVP, tramos 1/2)

**Decisión**: el audio se rige por
[ADR-0003](../../doc/ADR-0003-high-fidelity-audio-automix.md) y
[ADR-0005](../../doc/ADR-0005-bpm-phase-lock-and-tempo-ratio.md).
Ejecución en dos tramos:

- **Tramo 1 (roadmap distributable)**: protocolo de análisis + backend librosa (con
  key-profile correlation y confianza) + probe EBU R128 (ffmpeg `ebur128`/`loudnorm`)
  + `mix_planner.py` puro/determinista (scoring frase/downbeat/key/loudness, caps
  6% tempo / 2 semitonos) + mix float32 (equal-power, ganancia desde LUFS, ceiling
  -1 dBTP, AAC una vez) + `atempo`/`librosa.pitch_shift` como transformación interina
  explícita.
- **Tramo 2 (opcional, license-gated)**: Pedalboard/Rubber Band como transformación
  combinada preferida (una sola llamada tempo+pitch, `high_quality=True`), con
  cadena de fallback observable (Pedalboard → ffmpeg `rubberband` → `atempo` → sin
  transformación + warning) y failure-mode tests (pedalboard tiene issues conocidos:
  [#267](https://github.com/spotify/pedalboard/issues/267), [#340](https://github.com/spotify/pedalboard/issues/340)).

**Rationale**: el core es distributable sin restricciones GPL; la calidad DSP es un
upgrade opcional detrás del mismo protocolo. Modo estricto falla antes de render si la
calidad no se puede honrar; best-effort registra la degradación (FR-E20).

## Selección automática de regiones útiles (ADR-0004)

**Decisión**: `clip_analysis.py` hace sampling sparse (≤320 px, 250 ms, refinamiento
en bordes) y mide negro/exposición, freeze/motion, blur, escenas y energía de audio.
Genera candidatos que caben completos y los rankea con pesos/tie-break versionados.
`selection_mode=fixed` siempre gana; auto persiste `SelectedClipRange`; fallback
earliest-usable→0 mantiene el flujo aun si análisis/cache fallan.

**Rationale**: evita tomar siempre los primeros segundos sin añadir scrubbing ni
controles obligatorios. Se descartan ML, red y análisis semántico para mantener
ingesta rápida, explicable, determinista e import-safe.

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

## Detección de key: key-profile correlation sobre chroma (ADR-0003, hallazgo #2)

**Decisión**: librosa **no expone `estimate_key`** en su API documentada (verificado);
la key se implementa en `analysis._estimate_key(chroma)` sobre
`librosa.feature.chroma_cqt` con **perfiles Krumhansl-Schmuckler** (mayor/menor) —
correlación de Pearson sobre los 12 bins, devolviendo `KeyEstimate(tonic, mode,
confidence)`. Sin dependencia nueva; testable con escalas sintéticas. Un análisis
incierto produce `confidence` baja — el planner la respeta (desactiva pitch-shift,
elige corte limpio/fade corto en vez de forzar beatmatch).

**Alternativas**: `librosa.estimate_key` (no existe — corregido), essentia `key`
(AGPL, opcional detrás del protocolo), heurísticas de energía por bin (menos precisas).

## Análisis de audio: protocolo + librosa como backend por defecto + cache

**Decisión**: `analysis.py` expone un **protocolo de analizador**; el backend por
defecto usa librosa ≥ 0.10 (beat map desde timestamps reales, onsets, phrases,
chroma, waveform downsampled, audible start/end). aubio solo como fallback de BPM;
essentia opcional detrás del protocolo (AGPL). Los datos no disponibles se representan
con baja confianza, nunca fabricados.

**Cache (FR-E19)**: resultados cacheados atómicamente con fingerprint del contenido +
schema version + backend version; un cache de otro backend/versión no se reutiliza.

**Alternativas**: aubio solo (sin key/chroma), essentia como default (peso + AGPL).

## BPM, ratio y phase lock (ADR-0005)

**Decisión**: el número BPM promedio no sincroniza por sí solo. El planner usa beat
timestamps y el convenio único `playback_rate = target_bpm/source_bpm`, con la pista
saliente/master como target. Un ratio >1 acelera; el mapping es
`output = output_anchor + (source-source_anchor)/playback_rate`. El downbeat entrante
se ancla al saliente a 48 kHz y se valida cada beat del solape (<=10 ms).

Tempo constante requiere variación normalizada de intervalos <=1%. Sobre ese umbral,
se generan `TempoSegment` beat-a-beat con ratio local
`source_interval/target_interval`. Si el backend solo ofrece `atempo` constante, el
automix usa corte/fade: no aproxima una pista variable con BPM medio. Ratios fuera de
`[0.94,1.06]` tampoco se clamp-ean. `beats[::4]` queda como heurística legacy con
confianza de downbeat cero.

**Rationale**: evita ratios recíprocos, kicks desfasados y deriva acumulativa sin
exponer controles DJ. El mismo mapa inverso retimea video vinculado.

## Sync A/V: segmento media vinculado con caps (ADR-0003, hallazgo #4)

**Decisión**: la corrección de tempo del `TransitionPlan` aplica al **segmento media
vinculado** (audio Y video) con **reloj de muestras** (48 kHz integer) vs **frames**
(FPS del perfil) y **cap del 6%** por defecto; `harmonize_to_key` puede cambiar pitch
sin cambiar duración. El usuario que quiera timing de video intacto debe mutear el
clip o desactivar el sync (ADR-0003 §5). El redondeo se registra en el plan para que
preview y render reproduzcan exactamente los mismos índices.

**Alternativas**: solo audio (desync), loop/pad del audio (artificios de ritmo),
recorte del video (pierde contenido).

## Cortes beats + picos: tie-break, nunca fuera del grid (hallazgo #5)

**Decisión**: los cortes caen **siempre en el beat grid** (SC-E10). Los onsets son un
**desempate** entre beats candidatos dentro de ±½ beat del snap — el beat con onset
gana; si no hay onset cercano, se usa el beat más cercano.

**Rationale**: elimina la ambigüedad de FR-E16; la regla central (cortes en beats)
nunca se rompe (SC-E13 = refinamiento de SC-E10, no contradicción).

## Mix de audio: float32, loudness EBU R128, AAC una vez (ADR-0003, hallazgo #7)

**Decisión**: el mix opera en **float32 a 48 kHz** — una decodificación por fuente, a
lo sumo una transformación combinada por segmento, crossfade **equal-power** por
defecto, EQ complementaria de graves durante solape musical, **ganancia desde loudness
integrated** (no peak por pista), **ceiling -1 dBTP**, objetivo **-14 LUFS**
(configurable por perfil), PCM lossless solo como intermedio inevitable (`master.wav`
en el TempWorkspace), **AAC exactamente una vez** en el mux final (FR-E18).

**Rationale**: cierra la contradicción previa (research decía "sin WAV temp" mientras
el código esperaba uno) y adopta el estándar de loudness de streaming; sample peak
dBFS ≠ true peak dBTP.

## DSP: tramo 1 `atempo`/`librosa` interino, tramo 2 Pedalboard preferido (FR-E20)

**Decisión**: cadena de backends explícita y observable — Pedalboard/Rubber Band
(tramo 2, combinado tempo+pitch en una llamada) → ffmpeg `rubberband` → `atempo`
(tramo 1, tempo-only) → sin transformación con warning. El pitch nunca cae
silenciosamente en `asetrate` (cambia duración). Modo estricto falla antes de render;
best-effort registra la degradación en el resultado.

**Rationale**: ffmpeg ya está en la cadena para el core distributable; Pedalboard da
calidad superior pero es GPLv3-gated (ADR-0003 §8).

## Publicación transaccional: commit con backup/rollback (hallazgo #6)

**Decisión**: `TempWorkspace.publish_all()` hace commit multi-archivo con
**backup/rollback**: `.bak` de destinos existentes → `os.replace` de todos → ante
cualquier fallo, restaurar `.baks` y borrar publicados → `.bak` se eliminan solo al
éxito total. (Dos `os.replace` consecutivos no son atómicos.)

**Rationale**: SC-E07 (el usuario nunca ve un set parcial ni pierde salidas previas);
espeja el patrón de chroma-tv (backup + restauración).

**Alternativas**: publicación por directorio (cambia el contrato de nombres),
manifest de consistencia (más estado que mantener).

## Overlays WYSIWYG: rect normalizado + Director compartido (ADR-0006)

**Decisión**: los overlays de imagen se modelan como `ImageOverlay` con **rect
normalizado** (x, y, width; altura por aspect del PNG) en espacio del frame de salida,
opacidad, ventana de tiempo y z-order. La posición se persiste en el project y se
compone dentro de `Director.preview_frame` — el mismo camino que usa el render
(ADR-0001 Pattern A) ⇒ **paridad píxel a píxel** (SC-E25) sin sincronización extra.

Los campos legacy `logo_*` se leen para sintetizar `images[0]` y se reescriben al
guardar (migración con salida visual idéntica, SC-E26). El post-pass 9:16 recorta el
master, por lo que los overlays fuera del crop se recortan por diseño.

**Rationale**: coordenadas normalizadas = independencia de resolución y WYSIWYG
estructural; el costo por frame es un alpha composite numpy (despreciable). El
arrastre en la GUI (ADR-0002) solo escribe el rect normalizado.

**Alternativas**: anchors fijos + escala (no dan posición libre), coordenadas en
píxeles (dependen de resolución/formato), overlay por formato (futuro, ADR-0006
"Revisit when").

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
(SC-E03). Las curvas visuales son independientes de las curvas de audio, pero ambas
viven en el mismo `TransitionPlan`/timeline del Director (ADR-0003 §7).

**Alternativas**: `xfade`/`gegl` de FFmpeg post-proceso (rompe SC-E03); slide con
geometry (futuro).

## Decodificación: pipe rawvideo de FFmpeg vs cv2.VideoCapture

**Decisión**: decodificar fuentes con un subproceso FFmpeg (`-hwaccel` de
`hardware.py`) que escribe frames rawvideo por stdout; el trimmer los consume como
numpy (BGR) de forma *streaming*.

**Rationale**: consistente con chroma-tv Pattern C y con `hardware.py` (hwaccel
videotoolbox/d3d11va/vaapi con fallback); OpenCV no tiene backend de hw decode
portable.

**Alternativas**: cv2.VideoCapture (simple, sin hw), PyAV (rechazado en ADR-0001).

## Almacenamiento intermedio del trim: frames en vivo vs temp MP4

**Decisión**: `extract_segment` devuelve un **generador de frames** (sin archivo
intermedio) en el flujo normal; la salida (encode/preview) es responsabilidad del
`FrameWriter`, nunca del trimmer (hallazgo #3 cerrado).

**Rationale**: memoria acotada (SC-E09) y cero I/O intermedio.

## Transiciones: numpy en el Director vs xfade de FFmpeg post-proceso

**Decisión**: blends implementados en numpy dentro de `Director.preview_frame`.

**Rationale**: ADR-0001 Pattern A — preview y render comparten la misma composición;
xfade post-proceso rompería la paridad preview=render (SC-E03).

## Multi-formato: master único + post-pass vs re-render por formato

**Decisión**: se renderiza **una vez** el master 16:9 (1920×1080) con el Director y,
como post-pass de FFmpeg, la salida 9:16 se obtiene con center-crop
(656,0,607,1080) + scale a 1080×1920 (doc, STEP 7 opción B).

**Rationale**: mitad del costo de composición; el crop es determinista (SC-E08).

## Cancelación y progreso

**Decisión**: `threading.Event` de cancelación chequeado por frame + callback
`RenderEvent` con progreso 0–100 (basado en frames). El writer recibe la cancelación
y aborta el pipe FFmpeg. El GUI encolará los eventos (ADR-0002).

**Rationale**: patrón chroma-tv (worker + cola).
