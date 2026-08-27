# Feature Specification: Motor de render automático (auto-mix engine)

**Feature Branch**: `001-auto-mix-engine`
**Created**: 2026-08-21
**Status**: MVP implemented; Phase J accepted (not implemented)
**Input**: discovery doc (phases 2–7), ADR-0001 (patrones + hardware multi-plataforma),
ADR-0002 (preview compartida), ADR-0003 (audio de alta fidelidad), ADR-0004
(selección automática de regiones), ADR-0005 (BPM/ratio/phase lock), ADR-0006
(overlays WYSIWYG), ADR-0007 (alcance histórico), ADR-0008 (automix N pistas),
ADR-0009 (timeline/chroma aceptado) y código existente en `videoomatic/`

## Alcance

El **motor** es la cadena que convierte un `Project` validado + fuentes de video/audio
en un MP4 16:9 por defecto, con perfiles adicionales opcionales (incluido 9:16), y
preview compartida con el render. Incluye: `trimmer` (extracción), `composer`
(secuencia + transiciones + snap a
BPM), `overlays` (texto/logo), `audio` (automix N pistas + VO/ducking + normalización),
`encoder` (pipe FFmpeg + publicación atómica) y `renderer.Director` (orquestación).

**Fuera de alcance del MVP original**: timeline/controles DJ y polish avanzado de
GUI, smart reframing, TTS y batch. El upgrade post-MVP J incorpora un timeline
multicapa visual, sin convertir el producto en un editor DJ: permite ubicar y
recortar en tiempo texto/imágenes/video-overlay, editar cada transición y su
solapamiento y navegar con zoom. El zoom solo cambia la escala visual; **no existe
time stretching manual** en este alcance.

El chroma queda limitado a videos-overlay para CTA (por ejemplo, una invitación a
suscribirse sobre pantalla verde). No agrega chroma a los clips musicales
principales, corner-pinning ni composición de escenarios.

**Estado de Phase J**: ADR-0009 está aceptado y E10–E13 especificados, pero ninguna
de sus capacidades está implementada todavía. `AGENTS.md` permite chroma únicamente
para el futuro `VideoOverlay` CTA de T073 y continúa prohibiéndolo en clips musicales.

**El release se rige por
[ADR-0008](../../doc/ADR-0008-n-track-automix-mvp.md)**, que supersede el audio de
ADR-0007. El MVP mezcla las pistas musicales de N videos: análisis por pista,
ratio constante, phase lock y retiming A/V vinculado. No existe una BGM separada.
Key, pitch, EQ y tempo variable permanecen post-MVP.

**La ingesta se rige por
[ADR-0004](../../doc/ADR-0004-automatic-usable-clip-regions.md)**: cada video se
analiza de forma sparse y el motor elige automáticamente un rango útil completo. La
decisión se persiste como `SelectedClipRange`; un offset manual siempre prevalece.
Esto no agrega controles obligatorios: ingesta → automix → preview → render.

## Release gate MVP (ADR-0008)

Bloquean el release: un rango útil por fuente, trim, cut/crossfade, overlays
WYSIWYG, análisis de cada pista, beatmatch constante y phase lock medido, retiming
A/V vinculado, mix N-track/VO, loudness, Director compartido, export 16:9
transaccional y una GUI mínima PySide6 sin parámetros musicales. El perfil 9:16 se
conserva para solicitudes explícitas, pero dejó de ser salida predeterminada en T053.

No bloquean el release: tempo variable, key/libKeyFinder, pitch, frases/downbeats,
EQ DJ, múltiples highlights,
“otro momento”, wipe/slide y GUI avanzada. Los flags diferidos se rechazan como no
soportados; nunca se simula que fueron aplicados.

## User Stories & Testing *(mandatory)*

### User Story E0 - Elegir automáticamente un rango útil (Priority: P1)

Como usuario, quiero agregar videos sin buscar manualmente el mejor segundo de cada
uno, para que el automix evite aperturas negras, congeladas, borrosas o silenciosas.

**Independent Test**: fuente sintética con 2s negros/congelados seguidos de movimiento
nítido; pedir 3s y verificar que auto selecciona el tramo útil, mientras `fixed`
conserva exactamente el offset configurado.

**Acceptance Scenarios**:

1. **Given** un video con lead-in negro o congelado y un rango posterior utilizable,
   **When** `selection_mode=auto`, **Then** el rango elegido evita el lead-in y conserva
   exactamente `duration_sec`.
2. **Given** offset manual, **When** `selection_mode=fixed`, **Then** análisis y ranking
   no cambian el offset.
3. **Given** análisis/cache ausente o corrupto, **When** el video cabe, **Then** usa
   fallback earliest-usable→0 con warning y el automix continúa.
4. **Given** los mismos bytes/config/backend, **When** se repite análisis+selección,
   **Then** produce el mismo `SelectedClipRange` y JSON equivalente.

### User Story E1 - Extraer clips exactos (Priority: P1)

Como usuario, quiero que cada fuente se recorte exactamente a
`[start_offset, start_offset + duration]` para que la mezcla respete mi configuración.

**Why**: todo el timeline depende del trim correcto.

**Independent Test**: generar 2 fuentes sintéticas con `ffmpeg lavfi` (testsrc, duración
conocida), extraer segmentos y verificar con `ffprobe` duración y primer/last frame.

**Acceptance Scenarios**:

1. **Given** una fuente de 10s y un clip de 3s desde offset 2s, **When** se extrae,
   **Then** la salida dura 3s ± 1 frame y empieza en el frame correcto.
2. **Given** una fuente más corta que el clip pedido, **When** se valida, **Then**
   se reporta error claro sin crear archivos parciales.
3. **Given** una fuente VFR, **When** se extrae, **Then** se normaliza a la cadencia
   efectiva del plan; fuentes con una cadencia común conservan esa fps y proyectos
   mixtos/desconocidos usan la fps del perfil (T055/T056).
4. **Given** Apple Silicon / GPU disponible, **When** se decodifica, **Then** se usa
   el hwaccel detectado por `hardware.py` (fallback software).
5. **Given** un video agregado desde la GUI, **When** su duración es probeable,
   **Then** `duration_sec` parte con la duración completa de la fuente y el usuario
   puede acortarla; el límite histórico de 5 s solo permanece como fallback cuando
   no se puede hacer probe (T051).

### User Story E2 - Secuenciar con transiciones sobre el beat grid (Priority: P1)

Como usuario, quiero que los clips se encadenen en orden con la transición configurada
y, con `sync_to_bpm`, que los cortes caigan en los beats detectados.

**Why**: es el corazón del producto (mix musical automático).

**Independent Test**: plan de 3 clips con crossfade 0.5s → composición de frames;
verificar duración total y blends en las ventanas de transición.

**Acceptance Scenarios**:

1. **Given** transición cut, **When** se compone el frame en el corte, **Then** solo
   existe el clip entrante.
2. **Given** crossfade 0.5s en un corte en C, **When** t ∈ [C−0.25, C+0.25], **Then**
   el frame es la mezcla alfa (p=0→outgoing, p=1→incoming); fuera de la ventana solo
   existe el clip activo. El `Director.plan` básico es **secuencial**: total = Σ
   duraciones. `plan_mix` T063 ya expresa overlap real reduciendo los rangos audibles
   efectivos; **Phase J reemplaza ambos mecanismos por spans explícitos y FR-E34,
   sin descontar el mismo overlap dos veces**.
3. **Given** `sync_to_bpm`, **When** se planifica, **Then** los cortes caen en beats
   (Director.plan ya snap-ea; el composer debe respetar el plan).
4. **Given** transición más larga que una toma, **When** se valida, **Then** se
   rechaza (ya en models.validate).
5. **Given** fade-to-black o wipe (barrido), **When** se compone la ventana, **Then**
   el frame refleja el fundido a negro o el barrido direccional según `p`.
6. **Given** `fade_in_sec`/`fade_out_sec`, **When** t está en los bordes del mix,
   **Then** el master funde desde/a negro (SC-E14).

### User Story E3 - Overlays: texto + imágenes PNG flotantes WYSIWYG (Priority: P1)

Como usuario, quiero que texto (PIL) y **N imágenes PNG flotantes** (logo, marcas de
agua, stickers) se compongan por frame en rectángulos normalizados que coloco
arrastrando en el preview — **lo que veo en el preview es lo que se renderiza en el
master** (WYSIWYG, ADR-0006).

**Why**: identidad visual del mix (título + logo + suscripción) sin edición manual.

**Independent Test**: frame con texto "MIX" y 2 imágenes (z-order distinto, opacidad
0.5, ventana de tiempo) → verificar píxeles y paridad preview==render (SC-E25).

**Acceptance Scenarios**:

1. **Given** texto con `text_duration_sec`, **When** t está fuera de la ventana,
   **Then** no hay píxeles de texto.
2. **Given** PNG con alfa, **When** se compone, **Then** respeta transparencia
   (sin caja negra) y `opacity`.
3. **Given** rect normalizado persistido (x, y, width), **When** se previsualiza y se
   renderiza, **Then** la imagen aparece en el mismo rect (paridad píxel a píxel).
4. **Given** 2 imágenes con z_order distinto, **When** se componen, **Then** la de
   mayor z_order queda encima.
5. **Given** ventana `start_sec`/`end_sec`, **When** t está fuera, **Then** la imagen
   no aparece.
6. **Given** un proyecto legacy con `logo_*`, **When** se carga, **Then** migra a
   `images[0]` y la salida visual no cambia (SC-E26).

### User Story E4 - Master de N pistas + VO (Priority: P1)

Como usuario, quiero que las pistas musicales de mis videos se mezclen entre sí,
con intro/outro VO opcional, niveladas a -14 LUFS y limitadas a -1 dBTP.

**Why**: el audio ES el timing (mix musical); VO de CTA.

**Independent Test**: tonos sintéticos (sine) → mix → verificar loudness (-14 LUFS
objetivo, true peak ≤ -1 dBTP) y duración total.

**Acceptance Scenarios**:

1. **Given** VO de outro, **When** suena, **Then** el audio fuente baja
   `duck_source_db` durante el VO y vuelve después.
2. **Given** una transición calificada, **When** se mezcla, **Then** usa crossfade
   equal-power y los beats permanecen phase-locked.
3. **Given** menos de dos pistas con audio decodificable, **When** se valida,
   **Then** el automix falla con un mensaje accionable.
4. **Given** el mix final, **When** se normaliza, **Then** la loudness queda dentro de
   0.5 LU del objetivo y el true peak no excede -1 dBTP.

### User Story E5 - Codificar y publicar formatos atómicamente (Priority: P1)

Como usuario, quiero un MP4 16:9 del project por defecto y poder solicitar perfiles
adicionales, codificados con el mejor codec disponible y publicados como un conjunto
atómico cuando hay más de uno.

**Why**: entregables del producto; transaccionalidad (chroma-tv Pattern).

**Independent Test**: render corto default → un MP4 16:9 validado con `ffprobe`;
segunda ejecución con perfiles 16:9+9:16 explícitos → ambos válidos, publicación
conjunta y ausencia de `.tmp`.

**Acceptance Scenarios**:

1. **Given** macOS con VideoToolbox, **When** se renderiza, **Then** video es
   `h264_videotoolbox` (o `libx264` si falla).
2. **Given** Windows/Linux con NVENC/VAAPI, **When** se renderiza, **Then** se usa
   el encoder detectado (hardware.py) con fallback software.
3. **Given** render fallido o cancelado, **When** termina, **Then** no hay archivos
   temporales y los MP4 previos sobreviven.
4. **Given** perfil 9:16 solicitado explícitamente, **When** se genera, **Then** es el center-crop del master
   16:9 (607×1080 → 1080×1920).

### User Story E6 - Preview = render (Priority: P1)

Como usuario, quiero que `preview_frame(t)` y el render produzcan exactamente el mismo
frame para el mismo t, y que el render sea cancelable con progreso.

**Why**: ADR-0001 Pattern A; el GUI (ADR-0002) y el CLI dependen de ello.

**Independent Test**: comparar frame de preview vs frame del render en los mismos t
(índices de frame); cancelar un render y verificar limpieza.

**Acceptance Scenarios**:

1. **Given** una config, **When** se pide preview_frame(t) y se renderiza, **Then**
   los frames coinciden (mismo índice → mismo píxel).
2. **Given** render activo, **When** se cancela, **Then** el trabajo para y limpia
   temporales.
3. **Given** progreso, **When** se renderiza, **Then** el callback reporta 0→100 sin
   saltos hacia atrás.

### User Story E7 - Análisis por pista y cortes musicales (Priority: P1, MVP)

Como usuario, quiero agregar N videos musicales y obtener automáticamente
transiciones de audio/video que respiren con sus beats, sin controles DJ.

**Independent Test**: tres videos con clicks 124/128 BPM conocidos; verificar ratio,
anchors, fase del overlap, retiming A/V y cortes visuales compartidos.

**Acceptance Scenarios**:

1. **Given** pistas con confianza suficiente, **When** se planifica, **Then** la
   entrante se adapta al clock saliente/master y el corte visual comparte anchors.
2. **Given** confianza baja, ratio >6% o backend no calificado, **When** se planifica,
   **Then** usa corte/fade corto y no declara sincronización falsa.
3. **Given** un overlap musical calificado, **When** se mezcla, **Then** todos sus
   beats tienen error absoluto <=10 ms.
4. **Given** retiming, **When** se renderiza, **Then** audio y video permanecen
   vinculados dentro de un frame.

### User Story E8 - Beatmatch constante y phase lock (Priority: P1, MVP)

Como usuario musical, quiero que el motor analice cada pista con confianza real y
sincronice conservadoramente BPM y fase, sin romper A/V (ADR-0003/0005/0008).

**Why**: un mix musical suena "pegado" cuando los clips calzan con el tempo y la
tonalidad de la música — sin forzar beatmatches falsos.

**Independent Test MVP**: tonos/clicks sintéticos de BPM conocido → verificar
`AudioAnalysis` (bpm+confianza, beats reales, waveform y loudness) y el
`TransitionPlan` constant-tempo (caps, fase de beat ≤10 ms, A/V sync). Key, onset,
phrase y downbeat verdadero son enriquecimientos post-MVP/best-effort.

**Acceptance Scenarios**:

1. **Given** cada pista de música, **When** se ejecuta `analyze_audio()`, **Then** el
   gate MVP obtiene bpm+confianza, beat map desde timestamps, waveform downsampled,
   audible bounds y loudness (LUFS + true peak). Key/onsets/phrases pueden poblarse
   best-effort; downbeat verdadero requiere detector y confianza explícitos.
2. **Given** `sync_clip_audio_to_bpm`, **When** se planifica, **Then** el `TransitionPlan`
   aplica el tempo al **segmento media vinculado** (audio+video) con cap del 6% y A/V
   en sync dentro de un frame; con confianza baja elige corte limpio o fade corto.
3. **Given** una transición calificada, **When** se ejecuta, **Then** el adapter
   respeta el ratio canónico y demuestra <=10 ms por beat en el overlap.
4. **Given** beats y picos detectados, **When** se planifican cortes, **Then** los
   cortes caen en beats (tie-break con onsets, nunca fuera del grid — FR-E16).
5. **Given** una pista entrante de 124 BPM y una referencia de 128 BPM, **When** se
   planifica el sync MVP, **Then** `playback_rate = 128/124`, se ancla beat-a-beat a
   nivel de muestras y cada beat validado mantiene error de fase <= 10 ms. Solo un
   detector futuro con confianza positiva puede elevarlo a downbeat-a-downbeat.
6. **Given** tempo variable, **When** un ratio constante produciría deriva, **Then**
   el plan contiene segmentos beat-a-beat; si el backend no puede ejecutarlos, usa
   corte/fade limpio en vez de aproximar con BPM promedio (post-MVP para ejecución).

### User Story E9 - Flujo simple de escritorio (Priority: P1, MVP)

Como usuario no técnico, quiero agregar videos musicales, previsualizar y pulsar
“Automix & Render”, sin configurar BPM, key, codec ni timeline.

**Acceptance Scenarios**:

1. **Given** uno o más videos, **When** ejecuto el flujo, **Then** veo el plan en
   preview y puedo renderizar el MP4 16:9 predeterminado; beatmatch/overlap musical
   requiere al menos dos pistas decodificables.
2. **Given** un render activo, **When** observo progreso o cancelo, **Then** la UI no
   se bloquea y refleja el resultado del worker.
3. **Given** render exitoso, **When** termina, **Then** puedo abrir la carpeta de salida.

### User Story E10 - Preview robusto con fuentes heterogéneas (Priority: P1, Phase J)

Como usuario, quiero recorrer cualquier transición en el master preview aunque los
videos tengan resoluciones u orientaciones diferentes.

**Independent Test**: mezclar una fuente 1920x1080 con una 1080x1920 y pedir frames
antes, dentro y después del crossfade, tanto por decoder persistente como por scrub
exacto; todos deben usar el mismo canvas 16:9 escalado y no producir errores numpy.

**Acceptance Scenarios**:

1. **Given** dos fuentes con shapes distintos, **When** el playhead entra en el
   solapamiento, **Then** ambas se normalizan al canvas del master antes del blend.
2. **Given** reproducción continua o scrub exacto, **When** se pide el mismo frame,
   **Then** ambos caminos entregan la misma geometría y composición.
3. **Given** una incompatibilidad interna de shapes, **When** llega al compositor,
   **Then** el error identifica las dimensiones y fuentes en vez de exponer solamente
   `operands could not be broadcast together`.

### User Story E11 - Timeline multicapa WYSIWYG (Priority: P1, Phase J)

Como usuario, quiero ver los videos, texto, imágenes y futuros CTA chroma como clips
temporales en un timeline estilo Clipchamp, para moverlos y ajustar cuándo aparecen
mientras observo el resultado en el master preview.

**Independent Test**: mover y recortar un texto y una imagen desde sus clips de
timeline, guardar/reabrir y comprobar sus ventanas exactas en preview y render.

**Acceptance Scenarios**:

1. **Given** un overlay seleccionado, **When** arrastro su cuerpo, **Then** cambia su
   inicio manteniendo duración y el master preview se actualiza.
2. **Given** un overlay seleccionado, **When** arrastro sus handles, **Then** cambia
   su ventana de aparición sin cambiar velocidad de ningún medio.
3. **Given** un timeline largo, **When** uso Cmd+rueda en macOS o Ctrl+rueda en
   Windows/Linux, **Then** el zoom se centra bajo el cursor; la rueda sin modificador
   conserva el desplazamiento normal.
4. **Given** cualquier duración, **When** pulso Fit, **Then** todos los clips caben en
   el viewport sin alterar tiempos, BPM ni playback rate.
5. **Given** capas solapadas, **When** cambia el playhead, **Then** el master preview
   y el render activan el mismo conjunto ordenado por z-order.

### User Story E12 - Solapamientos y transiciones por unión (Priority: P1, Phase J)

Como usuario, quiero seleccionar cada unión entre videos y ajustar visualmente su
tipo y duración de solapamiento, heredando el default efectivo del proyecto (20 s
en proyectos nuevos creados por la GUI).

**Independent Test**: tres clips con dos `TransitionCue` distintos; editar uno,
recalcular AutoMix y verificar que el override manual sobrevive y que audio/video
usan exactamente las ventanas persistidas.

**Acceptance Scenarios**:

1. **Given** dos clips adyacentes, **When** agrego o selecciono una transición,
   **Then** aparece un cue centrado en la unión y el inspector permite tipo y segundos.
2. **Given** una transición, **When** cambio su duración, **Then** la zona de
   solapamiento se representa a escala y el total descuenta ese solapamiento real.
3. **Given** un cue manual, **When** AutoMix recalcula BPM/cues, **Then** conserva el
   tipo y solapamiento bloqueados por el usuario.
4. **Given** una unión sin override, **When** se genera el plan, **Then** hereda el
   `TransitionConfig` efectivo del proyecto. Proyectos nuevos de GUI parten en
   crossfade 20 s (T065); proyectos cargados/API conservan su valor y el default de
   la dataclass sigue siendo 0.5 s.
5. **Given** una ventana que no cabe en cualquiera de los dos clips, **When** se
   edita en GUI, **Then** se limita a `min(duraciones) − 1 frame`; si llega desde
   JSON/API, la validación la rechaza antes del render con explicación visible.
6. **Given** preview de transporte durante un crossfade, **When** atraviesa la unión,
   **Then** se oyen ambas fuentes con ganancias coherentes con el solapamiento; el
   retiming DSP exacto puede seguir siendo render-only y debe indicarse honestamente.

### User Story E13 - Video overlay con chroma para CTA (Priority: P2, Phase J)

Como usuario, quiero colocar un video de pantalla verde sobre el master para mostrar
una invitación a suscribirse durante una ventana elegida en el timeline.

**Independent Test**: video sintético con fondo verde y sujeto no verde; componerlo
sobre frames conocidos y verificar máscara, borde suave, timing, posición, z-order y
paridad preview/render.

**Acceptance Scenarios**:

1. **Given** un video-overlay, **When** lo ubico en el timeline y preview, **Then**
   conserva inicio/fin, rect normalizado, opacidad y z-order tras guardar/reabrir.
2. **Given** chroma habilitado, **When** se compone, **Then** el color clave se vuelve
   transparente con tolerancia, suavidad y spill suppression configurables.
3. **Given** reproducción o render, **When** el overlay está activo, **Then** un
   decoder persistente/acotado entrega sus frames sin lanzar FFmpeg por frame.
4. **Given** la primera versión, **When** se agrega un CTA, **Then** su audio está
   silenciado y se reproduce una vez; loop y audio de overlay quedan fuera de alcance.

### User Story E14 - Auto Cue conservador para intros vocales (Priority: P1, Phase K)

Como usuario, quiero que Auto Cue elimine silencio técnico al comienzo o final sin
cortar una intro suave o a cappella, aunque el primer beat aparezca varios segundos
después.

**Independent Test**: fuente sintética con 1 s de silencio digital, voz/tono a
`-50 dBFS` desde t=1 s y beats desde t=4 s → Auto Cue comienza cerca de t=1 s, no
en t=4 s; una fuente con voz a `-50 dBFS` desde t=0 conserva t=0.

**Acceptance Scenarios**:

1. **Given** silencio técnico seguido por una intro vocal suave, **When** Auto Cue
   analiza el borde, **Then** recorta solamente el silencio confirmado y conserva la
   voz anterior al primer beat.
2. **Given** una intro a cappella sin beat confiable, **When** se genera el plan,
   **Then** su inicio audible se conserva y la ausencia de beat no desplaza el cue.
3. **Given** audio continuo con una pausa interior, **When** se detectan sus bordes,
   **Then** la pausa interior no recorta ni divide el rango.
4. **Given** audio completamente silencioso, análisis fallido o resultado ambiguo,
   **When** se planifica, **Then** se conserva el rango seleccionado completo como
   fallback conservador.
5. **Given** un rango `fixed`, **When** Auto Cue se ejecuta, **Then** inicio y duración
   permanecen exactos.
6. **Given** un análisis cacheado con la política anterior, **When** cambia la política
   vocal-safe, **Then** el schema de análisis invalida esos bounds antiguos.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-E01**: El trimmer MUST extraer exactamente `[start_offset, start_offset+duration]`
  y normalizar fuentes VFR a la fps efectiva del Plan. Si todas las fuentes tienen
  una cadencia común se conserva; si son mixtas/desconocidas se usa la del perfil.
- **FR-E02**: La decodificación MUST usar el hwaccel de `hardware.py`
  (videotoolbox/d3d11va/vaapi) con fallback software automático.
- **FR-E03**: El trimmer MUST validar que el clip quepa en la fuente antes de renderizar.
- **FR-E04**: El composer MUST resolver el clip activo y el blend de transición para
  cualquier t, respetando el `Plan` del Director (incl. snaps de BPM). El timeline es
  **secuencial** (total = Σ duraciones) y la ventana de blend se **centra en el corte**
  `[C − td/2, C + td/2]`. Esta es la semántica del `Director.plan` básico. T063
  implementa overlap AutoCue acortando rangos efectivos; **FR-E34 supersede ambos
  enfoques para planes Phase J** con spans explícitos y una sola deducción.
- **FR-E05**: El composer MUST soportar cut, crossfade (**superposición**),
  fade-to-black (**fades**) y wipe (**barrido**, dirección configurable), con duración
  de transición < duración de toma (validado). **Slide queda diferido** (registrado en
  `TRANSITION_KINDS` para compatibilidad, sin implementar en esta iteración).
  **Gate MVP**: solo cut y crossfade; fade-to-black/wipe quedan post-MVP.
- **FR-E17**: El master MUST aplicar fades globales de entrada/salida
  (`fade_in_sec`/`fade_out_sec` del project) fundiendo desde/a negro en los bordes.
- **FR-E18**: El mix maestro MUST operar en float32 (PCM lossless solo como
  intermedio inevitable), ganancia desde **loudness integrated**, crossfade
  equal-power por defecto, **ceiling -1 dBTP** y objetivo de **-14 LUFS** integrados
  (configurable por perfil); AAC se codifica exactamente **una vez** en el mux final.
- **FR-E19**: Análisis y planificación MUST ser deterministas y cacheados con
  fingerprint del contenido + schema version + backend version (un cache de otro
  backend/versión no se reutiliza).
- **FR-E20**: La cadena de backends DSP MUST ser explícita y observable (ADR-0003):
  Pedalboard/Rubber Band (tramo 2) → ffmpeg `rubberband` → `atempo` (tramo 1) → sin
  transformación con warning. El modo estricto falla antes de renderizar si la
  calidad no puede honrarse; el best-effort registra la degradación en el resultado.
- **FR-E06**: Los overlays MUST componer texto (PIL → numpy RGBA) y una lista de
  imágenes PNG alfa (`OverlayConfig.images`) por frame, cada una con rect normalizado
  (x, y, width; altura por aspect del PNG), opacidad, ventana de tiempo y z-order
  (ADR-0006).
- **FR-E07**: El mix MUST integrar las N pistas fuente ya transformadas por el
  `TempoMatchPlan`. La calificación de fase controla retiming/beatmatch, pero el
  fallback MUST conservar la transición y duración elegidas en Controls
  (crossfade equal-power para toda transición no-`cut`), sin declararla
  sincronizada. En clips `auto`, Auto Cue MUST excluir los bordes silenciosos
  detectados y solapar ambas fuentes durante toda la transición; rangos `fixed`
  no se modifican. VO intro/outro con ducking, -14 LUFS y -1 dBTP
  (ADR-0003/0008). No existe BGM.
- **FR-E07a**: El BPM MUST calcularse desde la mediana de intervalos reales
  (`60 / segundos_por_beat`), corrigiendo hipótesis half/double-time dentro de
  90–180 BPM. La rejilla de beats MUST expandirse o decimarse junto al valor;
  nunca se corrige sólo la etiqueta visible.
- **FR-E08**: El encoder MUST codificar frames BGR por pipe a FFmpeg con el
  codec/hwaccel detectado, muxear audio AAC y publicar atómicamente
  (tmp → fsync → rename).
- **FR-E09**: El render MUST producir por defecto exactamente un MP4 YouTube 16:9
  con nombre derivado del project. Si el caller solicita perfiles adicionales, MUST
  producir uno por perfil y publicar el conjunto transaccionalmente.
- **FR-E10**: La salida 9:16 MUST ser el center-crop del master 16:9 (607×1080)
  escalado a 1080×1920.
- **FR-E11**: `preview_frame(t)` y el render MUST compartir la misma composición
  (mismo Director).
- **FR-E12**: El render MUST ser cancelable (threading.Event) con callback de progreso
  0–100 y memoria acotada (streaming, sin buffer completo).
- **FR-E13**: El gate MVP de `AudioAnalysis` MUST producir por pista bpm con
  confianza, beat map desde timestamps reales, waveform, loudness integrated (EBU
  R128), true peak y audible start/end. Backend por defecto: librosa; aubio solo
  fallback BPM. Key por key-profile correlation (**nunca `librosa.estimate_key`**),
  onsets y frases son best-effort/post-MVP. `beats[::4]` puede persistir como
  heurística legacy de compás con confianza downbeat implícitamente cero, pero MUST
  NOT justificar ni etiquetar phase lock downbeat-a-downbeat.
- **FR-E14**: Con `sync_clip_audio_to_bpm`, la corrección de tempo se planifica en
  `mix_planner.py` (puro/determinista) con **cap del 6% por defecto** y aplica al
  **segmento media vinculado** (audio Y video — reloj de muestras ADR-0003): A/V
  sincronizados dentro de un frame; con confianza baja el plan elige corte limpio o
  fade corto en vez de forzar un beatmatch.
- **FR-E15**: Con `harmonize_to_key`, el pitch-shift se planifica con **cap de 2
  semitonos** y se desactiva si la confianza de key está bajo el umbral configurado;
  preserva el tempo. Tramo 1: `librosa.pitch_shift` como interino explícito; tramo 2:
  Pedalboard/Rubber Band preferido (ADR-0003).
- **FR-E16**: Los cortes MUST caer **siempre en el beat grid** (SC-E10). Los
  picos/onsets solo **desempatan** entre beats candidatos dentro de la tolerancia de
  snap (ej. ±½ beat) — nunca mueven un corte fuera del grid (hallazgo #5 cerrado).
- **FR-E21**: El tempo sync MUST usar el convenio único
  `playback_rate = target_bpm / source_bpm` (mayor que 1 acelera), con la pista
  saliente/master como target. `TransitionPlan` MUST persistir `TempoMatchPlan`,
  anchors y posiciones de muestra; ratios fuera de `[0.94, 1.06]` MUST elegir
  fallback y nunca ser clamp-eados silenciosamente (ADR-0005).
- **FR-E22**: El planner MUST validar fase de todos los beats del solape. Tempo
  variable MUST producir un mapa beat-a-beat; `atempo` constante no puede fingir
  soporte variable. `beats[::4]` MUST tener confianza de downbeat cero y no puede
  justificar alineación downbeat-a-downbeat (ADR-0005).
- **FR-E23**: `ClipConfig` MUST incluir `selection_mode=auto|fixed`. Proyectos nuevos
  usan auto; proyectos schema v1 sin el campo migran a fixed. Fixed MUST prevalecer
  y conservar exactamente `start_offset_sec` (ADR-0004).
- **FR-E24**: `clip_analysis.py` MUST analizar sparse y con memoria acotada: negro/
  exposición, freeze/motion, blur, escenas y actividad de audio; imports pesados lazy,
  sin modelos, red ni decode full-resolution retenido (ADR-0004). **Gate MVP**:
  negro/exposición, freeze/motion y blur; escenas/actividad de audio son post-MVP.
- **FR-E25**: Los candidatos MUST caber completos, mantener `duration_sec`, usar
  scoring/tie-break versionados y deterministas, y aplicar fallback
  earliest-usable→0 sin aleatoriedad (ADR-0004).
- **FR-E26**: `SelectedClipRange` MUST persistirse en el automix plan y ser compartido
  por trim, preview y render. “Otro momento” elige el siguiente candidato persistido,
  nunca una selección aleatoria (ADR-0004). **Gate MVP**: persistencia de un solo
  rango; candidatos alternativos y “otro momento” son post-MVP.
- **FR-E27**: La posición de cada imagen overlay MUST persistirse como rect normalizado
  en el project y renderizarse **idéntica** en preview y master (WYSIWYG, ADR-0006);
  los campos legacy `logo_*` MUST migrar a `images[0]` preservando la salida visual.
- **FR-E28**: La GUI PySide6 mínima MUST permitir agregar/reordenar/eliminar videos
  musicales, mostrar análisis/estado de transición, preview, automix/render,
  progreso, cancelación y apertura del output; MUST ejecutar trabajo en workers,
  no exponer controles DJ y no mostrar un selector BGM.
- **FR-E29**: Todo frame fuente MUST normalizarse al canvas de composición antes de
  `composer.blend`, tanto en preview persistente como en scrub exacto y render; el
  blend MUST validar shapes y reportar contexto accionable si divergen.
- **FR-E30**: El timeline MUST usar escala temporal dinámica con zoom bajo cursor
  (`Cmd+wheel` macOS, `Ctrl+wheel` Windows/Linux), scroll sin modificador y acción
  Fit. Cambiar zoom MUST NOT modificar duración, rango fuente, BPM ni playback rate.
- **FR-E31**: Cada elemento temporal editable MUST tener ID estable, tipo,
  `start_sec`, `end_sec` y `z_order`. Texto, imagen y video-overlay MUST compartir
  semántica de ventana; proyectos existentes MUST migrar sin cambiar su salida.
- **FR-E32**: Arrastrar un elemento temporal MUST mover su inicio conservando
  duración; sus handles MUST ajustar inicio/fin. Esta operación es trim/visibilidad,
  nunca time stretching.
- **FR-E33**: Cada frontera de clips MAY persistir un `TransitionCue` con tipo,
  `overlap_sec` y estado manual/auto. Sin override MUST heredar el
  `TransitionConfig` global. Un override manual MUST sobrevivir a recalcular AutoMix.
- **FR-E34**: Para planes Phase J, `TransitionCue.overlap_sec` MUST reemplazar la
  regla secuencial de FR-E04 y ser la ventana autoritativa compartida
  por la composición visual y el crossfade de audio; el plan total MUST descontar
  cada solapamiento real una sola vez y rechazar ventanas que no caben.
- **FR-E35**: El timeline MUST mostrar pistas separadas para videos principales,
  transiciones y overlays, con selección, hit-test, handles y representación del
  playhead sobre el mismo reloj de `Plan` consumido por Director.
- **FR-E36**: La GUI MUST separar widget de timeline, master preview, workers y
  controlador de edición; las mutaciones temporales MUST vivir en funciones puras o
  comandos testeables, no dentro de `paintEvent`.
- **FR-E37**: `VideoOverlay` MUST soportar path, ventana, tiempo fuente, rect
  normalizado, opacidad, z-order y chroma (color, tolerancia, softness, spill).
  La primera versión MUST ser muted, play-once y usar decode streaming acotado.
- **FR-E38**: Texto, imagen y video-overlay MUST pasar por un compositor multicapa
  único invocado desde `Director.preview_frame`; geometría/hit regions usadas por la
  GUI MUST derivar del mismo cálculo para preservar WYSIWYG.
- **FR-E39**: Auto Cue MUST recortar solo silencio de borde confirmado mediante una
  política conservadora con default `-55 dBFS` y duración mínima `0.5 s`. En la escala
  negativa, hacer el umbral más conservador significa usar un valor más negativo. El
  inicio audible MUST NOT saltar al primer beat: los beats pueden alinear una
  transición dentro del material conservado, pero nunca eliminar voz pre-beat. Pausas
  interiores no alteran los bounds; rangos `fixed` prevalecen; ante silencio total,
  fallo o ambigüedad MUST conservarse el rango completo. Todo cambio de esta política
  MUST invalidar el cache de `AudioAnalysis`.

### Clasificación del release gate

- **MVP completo**: FR-E01..E04, FR-E06..E14, FR-E17..E19, FR-E21..E23, FR-E25,
  FR-E27 y FR-E28.
- **MVP parcial**: FR-E05 (cut/crossfade), FR-E13 (subset por pista descrito), FR-E16
  (snap visual), FR-E24 (métricas visuales básicas) y FR-E26 (un rango persistido).
- **Post-MVP**: FR-E15 (key/pitch), FR-E20 (backends avanzados) y la ejecución
  variable-tempo de FR-E22.
- **Phase J aceptado, pendiente**: FR-E29..E38; no forman parte del gate histórico y
  permanecen sin implementar hasta completar T066–T073.
- **Phase K independiente, pendiente**: FR-E39; puede implementarse después de T066
  sin esperar T067–T073 y no modifica el contrato temporal de Phase J.

### Key Entities

- **SegmentPlan**: cortes + transición + duración total (Director.plan).
- **TempoMatchPlan**: BPM source/target, ratio, anchors, segmentos y errores de fase.
- **BeatAnchor / TempoSegment**: mapeo sample-accurate source → output.
- **ClipAnalysis / ClipRegion**: observaciones sparse y candidatos rankeados.
- **SelectedClipRange**: decisión source start/duration, modo, score y razones.
- **ImageOverlay**: imagen PNG flotante con rect normalizado, opacidad, timing y
  z-order (WYSIWYG, ADR-0006).
- **TimelineItem / TimelineSpan**: identidad y ventana temporal común para elementos
  editables, independiente de la escala visual del widget.
- **TransitionCue**: override persistido por frontera con tipo, solapamiento y origen
  `auto|manual`; el global queda como default.
- **TextOverlay / VideoOverlay**: capas temporales tipadas; video añade reloj fuente y
  parámetros de chroma, muted/play-once en la primera versión.
- **FrameWriter**: protocolo de escritura de frames (encode/guardado).
- **RenderRequest**: snapshot de project + perfil + paths de salida.
- **RenderResult**: estado, paths, frames, duración, codec usado.
- **RenderEvent**: status/progress/completed/failed/cancelled.

## Success Criteria *(mandatory)*

- **SC-E01**: La duración del segmento extraído difiere del pedido en < 1 frame.
- **SC-E02**: La duración del master difiere del `Plan.total_duration_sec` en < 1 frame.
- **SC-E03**: `Director.preview_frame(t)` a resolución completa y el frame del render
  coinciden píxel a píxel para el mismo índice. La GUI T050 compone a escala 0.5:
  debe conservar contenido/geometría WYSIWYG, pero sus arrays no se comparan
  píxel-a-píxel contra 1920x1080.
- **SC-E04**: El render es determinista: mismos inputs → mismos frames (sin aleatoriedad
  salvo la semilla de secuencia ya existente).
- **SC-E05**: El master final mantiene true peak ≤ -1 dBTP y loudness dentro de 0.5 LU
  del objetivo (detallado en SC-E16).
- **SC-E06**: Cada MP4 solicitado pasa `ffprobe`: video según cadena de hardware,
  audio AAC y duración correcta; el default solicita solo 16:9.
- **SC-E07**: Fallo/cancelación deja 0 archivos temporales y no modifica MP4 previos.
- **SC-E08**: La salida 9:16 equivale al center-crop (656,0,607,1080) del master.
- **SC-E09**: El pico de memoria se mantiene acotado (streaming) para 20+ clips.
- **SC-E10**: Con `sync_to_bpm`, cada corte cae en un beat (tolerancia 1 frame).
- **SC-E11**: Tempo solicitado dentro de 1%; drift de pitch ≤ 10 cents cuando el pitch
  se mantiene; A/V vinculados sincronizados dentro de un frame de salida.
- **SC-E12**: Pitch shift solicitado dentro de 10 cents; drift de duración ≤ un bloque
  de audio cuando el tempo se mantiene.
- **SC-E13**: Cada corte cae en un beat (SC-E10); con picos disponibles, el snap
  prefiere el beat con onset dentro de ±½ beat (tie-break, nunca fuera del grid).
- **SC-E14**: Con fades globales configurados, el master funde desde negro en t=0
  (p=0) y a negro en `total - fade_out_sec` (p=0), con `fade_in_sec`/`fade_out_sec`.
- **SC-E15**: Con confianza alta, el error de fase de beat de las transiciones es
  ≤ 10 ms. Downbeat-a-downbeat solo aplica cuando exista detección con confianza
  explícita; la heurística legacy `beats[::4]` no califica.
- **SC-E16**: La loudness integrada final está dentro de 0.5 LU del objetivo y el true
  peak no excede -1 dBTP.
- **SC-E17**: Análisis y planificación repetidos son deterministas y cache-versioned;
  preview y render consumen el mismo `TransitionPlan` persistido.
- **SC-E18**: 124→128 BPM produce ratio `1.032258...`; 128→124 produce `0.96875`;
  ningún adaptador invierte el convenio canónico.
- **SC-E19**: Con confianza alta, cada beat validado del solape tiene error absoluto
  <= 10 ms. Los fixtures constantes bloquean el MVP; tempo variable con múltiples
  `TempoSegment` permanece como aceptación post-MVP.
- **SC-E20**: Una fuente con lead-in negro/frozen elige un rango útil posterior cuando
  existe uno que cabe completo.
- **SC-E21**: Fixed override conserva exactamente el offset configurado en proyectos
  nuevos y migrados.
- **SC-E22**: El rango automático siempre cabe y conserva la duración dentro de un
  frame; análisis no retiene frames full-resolution.
- **SC-E23**: Cache corrupto se recupera; fallo de análisis produce fallback válido
  cuando la fuente cabe.
- **SC-E24**: Preview y render consumen el mismo `SelectedClipRange` persistido.
- **SC-E25**: Cada imagen overlay aparece en el mismo rect normalizado (paridad píxel
  a píxel dentro de redondeo) en `preview_frame` y en el frame del render (ADR-0006).
- **SC-E26**: Un proyecto v1 con `logo_*` carga, migra a `images[0]` y produce la
  misma salida visual (mismos píxeles).
- **SC-E27**: Desde la GUI, un usuario completa ingesta→preview→render 16:9 sin
  configurar BPM/key/codec; la ventana permanece responsiva durante render/cancel.
- **SC-E28**: Fuentes horizontal y vertical atraviesan cada transición en preview
  persistente y scrub exacto sin mismatch de shapes; el canvas resultante coincide.
- **SC-E29**: Mover/recortar overlays en el timeline y guardar/reabrir conserva sus
  tiempos dentro de un frame y sus píxeles coinciden en preview/render.
- **SC-E30**: Fit muestra el 100% del plan; diez ciclos de zoom bajo cursor mantienen
  el tiempo bajo ese cursor dentro de un píxel y no modifican el project serializado.
- **SC-E31**: Dos fronteras pueden tener transiciones/solapamientos distintos; cada
  una produce duración total y ventanas A/V exactas dentro de un frame/muestra.
- **SC-E32**: Un cue manual permanece byte-equivalente después de recalcular AutoMix;
  los cues auto siguen el default vigente.
- **SC-E33**: Un CTA chroma elimina el fondo verde sin caja opaca, respeta timing y
  rect y coincide en preview/render dentro del redondeo de máscara.
- **SC-E34**: La reproducción del preview mantiene cola acotada con una transición y
  un video-overlay activos; no inicia un proceso FFmpeg por frame.
- **SC-E35**: En un clip único/primero con 1 s de silencio digital, señal a
  `-50 dBFS` desde t=1 s y beats desde t=4 s, `audible_start_sec` queda en t=1 s
  ± 1 frame y `Cut.media_start_sec` conserva esa intro. Con la misma señal desde
  t=0, ambos quedan en t=0 ± 1 frame; `fixed` permanece byte-equivalente y
  silencio/fallo conserva el rango completo.

### Gate de aceptación

Bloquean el MVP SC-E01..E11, SC-E14..E18, la parte constant-tempo de SC-E19 y
SC-E20..E27. SC-E12 (pitch), SC-E13 (onsets) y la parte variable-tempo de SC-E19
permanecen post-MVP.

El upgrade Phase J tiene gate propio SC-E28..E34 y no reabre el gate histórico del
MVP. Ninguna capacidad chroma se considera aceptada hasta completar T073.

Phase K se acepta con SC-E35 y tampoco reabre el gate histórico del MVP.

## Assumptions

- Fuentes locales accesibles; espacio suficiente en disco.
- FFmpeg/ffprobe disponibles (doctor verifica; si no, el render falla con mensaje claro).
- Un solo video puede previsualizarse/renderizarse. Beatmatch, phase lock y overlap
  musical requieren al menos dos videos con audio decodificable; no existe una BGM
  separada (T056/ADR-0008).
- **librosa ≥ 0.10** para `chroma_cqt`; key vía key-profile correlation
  (Krumhansl-Schmuckler) — librosa **no expone `estimate_key`**; aubio solo fallback
  de BPM.
- ADR-0003/ADR-0005/ADR-0008 exigen ratio constante, phase lock y retiming A/V en
  el MVP. Pitch, key, EQ y warping variable permanecen diferidos.
- La selección automática cambia solo el rango fuente; nunca acorta la duración
  solicitada ni convierte video-o-matic en un editor manual.
- Los overlays de imagen se posicionan en **espacio normalizado del frame de salida**
  (ADR-0006); el post-pass 9:16 puede recortarlos por diseño (lo que se ve en el
  preview 16:9 es lo que se renderiza).
- La preview GUI (ADR-0002) consumirá `preview_frame` — el contrato Director no cambia.
- El mix de audio se hace con el filter graph de FFmpeg (sample-accurate); pydub queda
  como utilidad de pre-procesamiento.
- La transaccionalidad cubre el conjunto de formatos: si un formato falla, ninguno se
  publica.
- El zoom/fit del timeline es solo una transformación de viewport. No se implementa
  time stretching, cambio manual de velocidad ni pitch como parte de este upgrade.
- El chroma se aplica exclusivamente a overlays CTA; los clips musicales principales
  conservan el pipeline actual.
