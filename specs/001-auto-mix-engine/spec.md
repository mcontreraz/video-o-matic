# Feature Specification: Motor de render automático (auto-mix engine)

**Feature Branch**: `001-auto-mix-engine`
**Created**: 2026-08-21
**Status**: Approved (pending implementation)
**Input**: discovery doc (phases 2–7), ADR-0001 (patrones + hardware multi-plataforma),
ADR-0002 (preview compartida), stubs existentes en `videoomatic/`

## Alcance

El **motor** es la cadena que convierte un `Project` validado + fuentes de video/audio
en los dos MP4 de salida (16:9 YouTube + 9:16 TikTok), con preview compartida con el
render. Incluye: `trimmer` (extracción), `composer` (secuencia + transiciones + snap a
BPM), `overlays` (texto/logo), `audio` (mix VO + ducking + BGM + normalización),
`encoder` (pipe FFmpeg + publicación atómica) y `renderer.Director` (orquestación).

**Fuera de alcance**: GUI PySide6 (ADR-0002, fase GUI), smart reframing, TTS.
El análisis de audio (BPM → `AudioAnalysis` completo: waveform, picos, key) SÍ está
en alcance y expande el `bpm.py` actual a una capa de análisis única (`analysis.py`).

## User Stories & Testing *(mandatory)*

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
3. **Given** una fuente VFR, **When** se extrae, **Then** se normaliza a 30 fps.
4. **Given** Apple Silicon / GPU disponible, **When** se decodifica, **Then** se usa
   el hwaccel detectado por `hardware.py` (fallback software).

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
   existe el clip activo. El timeline es **secuencial**: total = Σ duraciones, sin
   reducción por solape (hallazgo #1 cerrado).
3. **Given** `sync_to_bpm`, **When** se planifica, **Then** los cortes caen en beats
   (Director.plan ya snap-ea; el composer debe respetar el plan).
4. **Given** transición más larga que una toma, **When** se valida, **Then** se
   rechaza (ya en models.validate).
5. **Given** fade-to-black o wipe (barrido), **When** se compone la ventana, **Then**
   el frame refleja el fundido a negro o el barrido direccional según `p`.
6. **Given** `fade_in_sec`/`fade_out_sec`, **When** t está en los bordes del mix,
   **Then** el master funde desde/a negro (SC-E14).

### User Story E3 - Overlays de texto y logo (Priority: P2)

Como usuario, quiero que texto (PIL) y logo (PNG alfa) se compongan por frame en las
posiciones/duración configuradas.

**Why**: identidad visual del mix (título + suscripción).

**Independent Test**: frame con texto "MIX" bottom-center y logo top-right →
verificar píxeles del texto y del logo sobre el fondo.

**Acceptance Scenarios**:

1. **Given** texto con `text_duration_sec`, **When** t está fuera de la ventana,
   **Then** no hay píxeles de texto.
2. **Given** PNG con alfa, **When** se compone, **Then** el logo respeta transparencia
   (sin caja negra).
3. **Given** posición inválida, **When** se valida, **Then** se rechaza (models).

### User Story E4 - Mix de audio (VO + ducking + BGM) (Priority: P1)

Como usuario, quiero audio maestro = audio de clips + intro/outro VO (con ducking) +
BGM opcional, normalizado a -1 dBFS.

**Why**: el audio ES el timing (mix musical); VO de CTA.

**Independent Test**: tonos sintéticos (sine) → mix → verificar pico -1 dBFS ±0.5 y
duración total.

**Acceptance Scenarios**:

1. **Given** VO de outro, **When** suena, **Then** el audio fuente baja
   `duck_source_db` durante el VO y vuelve después.
2. **Given** BGM, **When** se mezcla, **Then** va a volumen reducido bajo el resto.
3. **Given** clips mudos, **When** se mezcla, **Then** el maestro conserva VO/BGM.
4. **Given** el mix final, **When** se normaliza, **Then** el pico es -1 dBFS ±0.5.

### User Story E5 - Codificar y publicar multi-formato atómicamente (Priority: P1)

Como usuario, quiero 2 MP4 (16:9 + 9:16) del mismo project, codificados con el mejor
codec disponible y publicados solo si todo el trabajo tuvo éxito.

**Why**: entregables del producto; transaccionalidad (chroma-tv Pattern).

**Independent Test**: render corto → `ffprobe` de ambos archivos (codec según
hardware, audio AAC, duración) y ausencia de `.tmp`.

**Acceptance Scenarios**:

1. **Given** macOS con VideoToolbox, **When** se renderiza, **Then** video es
   `h264_videotoolbox` (o `libx264` si falla).
2. **Given** Windows/Linux con NVENC/VAAPI, **When** se renderiza, **Then** se usa
   el encoder detectado (hardware.py) con fallback software.
3. **Given** render fallido o cancelado, **When** termina, **Then** no hay archivos
   temporales y los MP4 previos sobreviven.
4. **Given** salida 9:16, **When** se genera, **Then** es el center-crop del master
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

### User Story E7 - Análisis de audio: waveform, picos, key y sync (Priority: P1)

Como usuario musical, quiero que el motor analice la música (BPM, beats, picos,
waveform, **tonalidad**) y que el audio de los clips se **sincronice al BPM** de la
música (beat-matching) y/o se **armonice a su key**, sin distorsionar el otro eje.

**Why**: un mix musical suena "pegado" cuando los clips calzan con el tempo y la
tonalidad de la música.

**Independent Test**: tonos sintéticos de BPM y frecuencia conocidos → verificar
`AudioAnalysis` (bpm, onsets, key) y transformaciones (atempo preserva pitch;
pitch-shift preserva tempo).

**Acceptance Scenarios**:

1. **Given** una pista de música, **When** se ejecuta `analyze_audio()`, **Then** se
   obtienen bpm, beats, downbeats, onsets (picos), waveform downsampled y key.
2. **Given** `sync_clip_audio_to_bpm`, **When** se renderiza, **Then** el audio de cada
   clip se time-stretchea al BPM de la música **sin cambiar su tonalidad**.
3. **Given** `harmonize_to_key`, **When** se renderiza, **Then** la tonalidad del audio
   de cada clip se ajusta a la key de la música **sin cambiar el tempo**.
4. **Given** beats y picos detectados, **When** se planifican cortes, **Then** los
   cortes caen en beats **prefiriendo picos cercanos** (SC-E13).

## Requirements *(mandatory)*

### Functional Requirements

- **FR-E01**: El trimmer MUST extraer exactamente `[start_offset, start_offset+duration]`
  y normalizar a 30 fps (fuentes VFR incluidas).
- **FR-E02**: La decodificación MUST usar el hwaccel de `hardware.py`
  (videotoolbox/d3d11va/vaapi) con fallback software automático.
- **FR-E03**: El trimmer MUST validar que el clip quepa en la fuente antes de renderizar.
- **FR-E04**: El composer MUST resolver el clip activo y el blend de transición para
  cualquier t, respetando el `Plan` del Director (incl. snaps de BPM). El timeline es
  **secuencial** (total = Σ duraciones) y la ventana de blend se **centra en el corte**
  `[C − td/2, C + td/2]`.
- **FR-E05**: El composer MUST soportar cut, crossfade (**superposición**),
  fade-to-black (**fades**) y wipe (**barrido**, dirección configurable), con duración
  de transición < duración de toma (validado). **Slide queda diferido** (registrado en
  `TRANSITION_KINDS` para compatibilidad, sin implementar en esta iteración).
- **FR-E17**: El master MUST aplicar fades globales de entrada/salida
  (`fade_in_sec`/`fade_out_sec` del project) fundiendo desde/a negro en los bordes.
- **FR-E06**: Los overlays MUST componer texto (PIL → numpy RGBA) y logo (PNG alfa)
  por frame con posiciones y `text_duration_sec`.
- **FR-E07**: El mix de audio MUST concatenar audio de clips, aplicar intro/outro VO
  con ducking (`duck_source_db`), mezclar BGM a volumen reducido y normalizar a
  -1 dBFS de pico.
- **FR-E08**: El encoder MUST codificar frames BGR por pipe a FFmpeg con el
  codec/hwaccel detectado, muxear audio AAC y publicar atómicamente
  (tmp → fsync → rename).
- **FR-E09**: El render MUST producir exactamente un MP4 por formato (youtube 16:9 +
  tiktok 9:16) con nombres derivados del project name.
- **FR-E10**: La salida 9:16 MUST ser el center-crop del master 16:9 (607×1080)
  escalado a 1080×1920.
- **FR-E11**: `preview_frame(t)` y el render MUST compartir la misma composición
  (mismo Director).
- **FR-E12**: El render MUST ser cancelable (threading.Event) con callback de progreso
  0–100 y memoria acotada (streaming, sin buffer completo).
- **FR-E13**: El análisis MUST producir `AudioAnalysis` (bpm, beats, downbeats,
  onsets/picos, waveform downsampled para UI, key) vía librosa; aubio solo como
  fallback de BPM.
- **FR-E14**: Con `sync_clip_audio_to_bpm`, el audio Y el video de cada clip MUST
  time-stretchearse al BPM de la música con el **mismo ratio** (ffmpeg `atempo` +
  `setpts`): el pitch se preserva, A/V permanecen sincronizados, y la duración
  efectiva del clip cambia por el ratio — el `Plan` usa esa duración (hallazgo #4
  cerrado).
- **FR-E15**: Con `harmonize_to_key`, el audio de cada clip MUST pitch-shiftearse a
  la key detectada de la música **preservando el tempo** (librosa `pitch_shift`).
- **FR-E16**: Los cortes MUST caer **siempre en el beat grid** (SC-E10). Los
  picos/onsets solo **desempatan** entre beats candidatos dentro de la tolerancia de
  snap (ej. ±½ beat) — nunca mueven un corte fuera del grid (hallazgo #5 cerrado).

### Key Entities

- **SegmentPlan**: cortes + transición + duración total (Director.plan).
- **FrameWriter**: protocolo de escritura de frames (encode/guardado).
- **RenderRequest**: snapshot de project + perfil + paths de salida.
- **RenderResult**: estado, paths, frames, duración, codec usado.
- **RenderEvent**: status/progress/completed/failed/cancelled.

## Success Criteria *(mandatory)*

- **SC-E01**: La duración del segmento extraído difiere del pedido en < 1 frame.
- **SC-E02**: La duración del master difiere del `Plan.total_duration_sec` en < 1 frame.
- **SC-E03**: `preview_frame(t)` y el frame del render coinciden píxel a píxel para
  el mismo índice de frame.
- **SC-E04**: El render es determinista: mismos inputs → mismos frames (sin aleatoriedad
  salvo la semilla de secuencia ya existente).
- **SC-E05**: El pico del mix final es -1 dBFS ± 0.5.
- **SC-E06**: Ambos MP4 pasan `ffprobe`: video según cadena de hardware, audio AAC,
  duración correcta.
- **SC-E07**: Fallo/cancelación deja 0 archivos temporales y no modifica MP4 previos.
- **SC-E08**: La salida 9:16 equivale al center-crop (656,0,607,1080) del master.
- **SC-E09**: El pico de memoria se mantiene acotado (streaming) para 20+ clips.
- **SC-E10**: Con `sync_to_bpm`, cada corte cae en un beat (tolerancia 1 frame).
- **SC-E11**: `time_stretch` al BPM objetivo: tempo ±1% del objetivo, pitch sin cambio
  medible; duración efectiva del clip = original/ratio; A/V sincronizados (el video
  usa el mismo ratio con `setpts`).
- **SC-E12**: `pitch_shift` a la key objetivo: key ±1 semitono, tempo sin cambio.
- **SC-E13**: Cada corte cae en un beat (SC-E10); con picos disponibles, el snap
  prefiere el beat con onset dentro de ±½ beat (tie-break, nunca fuera del grid).
- **SC-E14**: Con fades globales configurados, el master funde desde negro en t=0
  (p=0) y a negro en `total - fade_out_sec` (p=0), con `fade_in_sec`/`fade_out_sec`.

## Assumptions

- Fuentes locales accesibles; espacio suficiente en disco.
- FFmpeg/ffprobe disponibles (doctor verifica; si no, el render falla con mensaje claro).
- El audio de BPM se detecta sobre el archivo de música/BGM del project.
- **librosa ≥ 0.10** para `chroma_cqt`; la detección de key se implementa sobre chroma
  (perfiles Krumhansl-Schmuckler) — librosa **no expone `estimate_key`** (hallazgo #2
  cerrado); aubio solo fallback de BPM.
- El sync/armonización aplican al **audio de los clips** (no al video); son flags
  opcionales del project (`sync_clip_audio_to_bpm`, `harmonize_to_key`).
- La preview GUI (ADR-0002) consumirá `preview_frame` — el contrato Director no cambia.
- El mix de audio se hace con el filter graph de FFmpeg (sample-accurate); pydub queda
  como utilidad de pre-procesamiento.
- La transaccionalidad cubre el conjunto de formatos: si un formato falla, ninguno se
  publica.
