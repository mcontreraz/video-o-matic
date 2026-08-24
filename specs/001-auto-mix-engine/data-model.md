# Data Model — Motor de render

**Aplicabilidad MVP (ADR-0008)**: el release usa un rango y análisis musical por
fuente; `TempoMatchPlan` constante y retiming A/V son obligatorios. Key, pitch y
tempo variable permanecen opcionales/default-safe.

`Project.background_music` es un campo legacy a eliminar mediante migración. No es
una fuente musical activa ni puede silenciar las pistas de `Project.sources`.

## ClipConfig + selección automática (ADR-0004)

- `selection_mode: str = "auto"` — `auto | fixed`.
- Proyectos nuevos usan `auto`; schema v1 sin campo migra a `fixed` para preservar
  exactamente el comportamiento previo.
- `start_offset_sec` sigue siendo float; en fixed manda siempre, en auto es fallback.

```python
@dataclass(frozen=True)
class ClipRegion:
    start_sec: float
    end_sec: float
    visual_score: float
    audio_score: float
    stability_score: float
    confidence: float
    reasons: tuple[str, ...] = ()

@dataclass(frozen=True)
class ClipAnalysis:
    source_fingerprint: str
    analyzer_version: str
    duration_sec: float
    audible_start_sec: float
    audible_end_sec: float
    visual_start_sec: float
    visual_end_sec: float
    scene_boundaries_sec: tuple[float, ...]
    motion_envelope: tuple[float, ...]
    sharpness_envelope: tuple[float, ...]
    luminance_envelope: tuple[float, ...]
    audio_energy_envelope: tuple[float, ...]
    regions: tuple[ClipRegion, ...]
    warnings: tuple[str, ...] = ()

@dataclass(frozen=True)
class SelectedClipRange:
    clip_index: int
    start_sec: float
    duration_sec: float
    automatic: bool
    candidate_index: int
    score: float
    reasons: tuple[str, ...] = ()
```

`ClipAnalysis` contiene hechos/candidatos; `SelectedClipRange` es la decisión
persistida. Todas las colecciones son tuples. El MVP persiste una sola decisión por
fuente; alternativas y “otro momento” son post-MVP.

## TransitionConfig (video)

- `kind`: `cut` | `crossfade` (**superposición**) | `fade-to-black` (**fades**) |
  `wipe` (**barrido**). `slide` queda registrado en `TRANSITION_KINDS` pero diferido.
- `duration_sec`: debe ser < la duración de la toma más corta (validado en models).
- `wipe_direction`: `"left-right"` (default) | `"right-left"` | `"top-bottom"` |
  `"bottom-top"` — avance de la frontera del barrido.

**Modelo de timeline (hallazgo #1 cerrado)**: secuencial — total = Σ duraciones de
clips (sin reducción por solape). La ventana de blend de una transición en el corte
C es `[C − td/2, C + td/2]`; fuera de ella solo existe el clip activo. Esto mantiene
los snaps de BPM en posiciones acumuladas predecibles (SC-E10).

## Project — campos nuevos

- `fade_in_sec: float = 0.0`, `fade_out_sec: float = 0.0` — fades globales desde/a
  negro en los bordes del master (FR-E17, SC-E14).
- `sync_clip_audio_to_bpm: bool = False` — time-stretch del audio (ffmpeg `atempo`)
  Y del video (`setpts`) de cada clip al BPM de la música con el mismo ratio: la
  duración efectiva del clip = `duration_sec / ratio`, y el `Plan` la usa (A/V
  sincronizados, hallazgo #4 cerrado).
- `harmonize_to_key: bool = False` — pitch-shift del audio de cada clip a la key de
  la música (librosa `pitch_shift`, tempo preservado).

Ambos flags son **post-MVP**. Hasta implementar P004–P006, validate debe rechazarlos
si son `true`; no puede ignorarlos ni reportar una transformación inexistente.

Todos entran en `persistence` (to/from dict, defaults tolerantes → carga sin romper
proyectos previos).

## AudioAnalysis + contratos de análisis (ADR-0003)

Contratos frozen en `models.py` (tuples, nunca listas mutables):

```python
@dataclass(frozen=True)
class KeyEstimate:
    tonic: str | None          # "C", "G#"... None si no detectable
    mode: str | None           # "major" | "minor" | None
    confidence: float          # 0..1

@dataclass(frozen=True)
class AudioAnalysis:
    duration_sec: float
    sample_rate: int
    bpm: float | None
    tempo_confidence: float
    beats_sec: tuple[float, ...]          # beat map desde timestamps reales
    downbeats_sec: tuple[float, ...]
    onsets_sec: tuple[float, ...]
    phrase_boundaries_sec: tuple[float, ...]
    waveform: tuple[float, ...]           # envelope downsampled para la UI
    key: KeyEstimate
    integrated_lufs: float | None         # EBU R128
    true_peak_dbtp: float | None
    audible_start_sec: float
    audible_end_sec: float
    backend: str                          # "librosa" | "aubio" | "essentia"
    backend_version: str
```

`BeatInfo` (bpm.py) queda como **vista de compatibilidad**; el planning nuevo consume
`AudioAnalysis`. Cache de análisis: fingerprint del contenido + schema version +
backend version (FR-E19); un cache de otro backend/versión no se reutiliza.

En el MVP son obligatorios por cada pista `duration_sec`, BPM/confianza,
`beats_sec`, waveform, loudness y audible bounds. Key/downbeats/onsets/frases
pueden quedar vacíos o con confianza cero.

## TempoMatchPlan (ADR-0005/0008 — constant-tempo MVP)

```python
@dataclass(frozen=True)
class BeatAnchor:
    source_beat_index: int
    target_beat_index: int
    source_sample: int
    output_sample: int
    is_downbeat: bool

@dataclass(frozen=True)
class TempoSegment:
    source_start_sample: int
    source_end_sample: int
    output_start_sample: int
    output_end_sample: int
    playback_rate: float       # target_bpm/source_bpm; >1 acelera

@dataclass(frozen=True)
class TempoMatchPlan:
    source_bpm: float
    target_bpm: float
    playback_rate: float       # cap [0.94, 1.06]
    variable_tempo: bool
    anchors: tuple[BeatAnchor, ...]
    segments: tuple[TempoSegment, ...]
    phase_error_ms: tuple[float, ...]
    confidence: float
    fallback_reason: str | None = None
```

Este contrato se persiste y ejecuta en el MVP para tempo constante. El target es
siempre la pista saliente ya ligada al master clock. El mapping canónico es
`output = output_anchor + (source - source_anchor) / playback_rate`. Si la variación
normalizada de intervalos supera 1%, el MVP usa fallback limpio; el mapa variable
beat-a-beat se implementa post-MVP y nunca se finge con BPM promedio.

## TransitionPlan (mix_planner.py — puro, determinista, persistido)

```python
@dataclass(frozen=True)
class TransitionPlan:
    outgoing_index: int
    incoming_index: int
    outgoing_start_sec: float
    incoming_start_sec: float
    duration_sec: float
    duration_bars: int
    pitch_shift_semitones: float   # cap 2 semitonos; 0 si key incierta
    gain_out_db: float
    gain_in_db: float
    curve: str                # "equal-power" por defecto
    confidence: float
    tempo_match: TempoMatchPlan | None = None  # None solo en fallback honesto
    notes: tuple[str, ...] = ()
```

**Reloj de muestras vs frames (ADR-0003)**: el audio usa posiciones de muestra enteras
a 48 kHz canónicos; el video usa posiciones de frame enteras al FPS del perfil. Los
segundos son solo representación de intercambio. Beats/fades de audio se redondean
una vez a índices de muestra; los cortes visuales se redondean al frame más cercano;
el planner registra los redondeos para que preview y render los reproduzcan igual.

## SegmentPlan

Producido por `Director.plan()` (ya implementado):

- `cuts`: tupla de `Cut(index, start_sec, duration_sec, snapped)`.
- `transition_kind`, `transition_duration_sec`.
- `total_duration_sec`.
- `bpm`, `beat_count` (opcional, cuando hay `BeatInfo`).

**Scoring MVP de cortes (E7/FR-E16)**: con dos pistas calificadas, el corte visual y
el overlap de audio comparten los anchors persistidos; sin confianza se registra un
fallback limpio. El tie-break por onsets/frases es post-MVP.

## FrameWriter (protocolo)

Contrato entre `Director.render` y el destino (encoder o preview):

- `write(frame: np.ndarray) -> None` — frame BGR uint8, tamaño exacto del perfil.
- `close() -> None` — flush final + cierre.
- `cancel() -> None` — señal de cancelación (best-effort).
- `publish() -> str | None` — mueve el archivo temporal a su destino final
  (publicación atómica) y devuelve el path publicado, o None si fue cancelado/fallido.

## RenderRequest

- `project`: snapshot inmutable de `Project` (validado).
- `profiles`: lista de `ExportProfile` (youtube, tiktok).
- `output_dir`: directorio destino.
- `beat_info: BeatInfo | None` — para `sync_to_bpm` (ya resuelto por CLI/plan).

## RenderResult

- `status`: `completed | failed | cancelled`.
- `outputs`: lista de paths publicados (1 por formato).
- `frames`: conteo total de frames del master.
- `duration_sec`: duración del master.
- `codec`: encoder usado (del `hardware.detect()`).
- `error: str | None`.

## RenderEvent

- `kind`: `status | progress | completed | failed | cancelled`.
- `progress`: 0–100 cuando aplica.
- `message`: texto informativo.
- `outputs`: lista opcional (en `completed`).

Callback de progreso: `Callable[[RenderEvent], None]` (invocado desde el hilo de
render; la UI lo encola — ADR-0002).

## TempWorkspace

- `root`: dir temporal único por job (`tempfile.mkdtemp`).
- `cleanup()`: elimina TODO al finalizar (éxito → solo quedan los publicados;
  fallo/cancel → no queda nada).
- `publish_all(outputs: dict[str, Path], dest_dir: Path) -> list[Path]`:
  **commit con backup/rollback** (hallazgo #6 cerrado) —
  1. para cada destino existente, moverlo a `<dest>.bak`;
  2. `os.replace` de cada temporal al destino (con `fsync`);
  3. si **cualquier** paso falla, restaurar los `.bak` y borrar los publicados;
  4. eliminar `.bak` solo tras éxito total.
  Dos `os.replace` consecutivos no son atómicos — el backup/rollback da el
  comportamiento transaccional esperado (SC-E07).

## Audio maestro (mix, ADR-0003)

Pipeline en float32 a 48 kHz (una sola transformación por segmento, una sola
decodificación por fuente, PCM lossless solo como intermedio inevitable, AAC
exactamente una vez en el mux final):

1. `mix_planner.py` produce el `TransitionPlan` visual (puro y persistido).
2. `audio.py` retima la pista entrante según el `TempoMatchPlan` constante y el mismo
   mapping retima los frames del segmento vinculado.
3. Crossfade **equal-power** solo donde el solape esté phase-locked; fallback limpio
   cuando no lo esté. EQ DJ queda post-MVP.
4. Ganancia desde **loudness integrated** (EBU R128), ceiling final **-1 dBTP**,
   objetivo **-14 LUFS** integrados (configurable por perfil).
5. `master.wav` (PCM lossless) en el TempWorkspace → `encoder.encode_frames(
   ..., audio_wav=...)` → AAC una vez.

Pitch/key, EQ y tempo variable se añaden detrás de estos contratos. La mezcla entre
canciones, ratio constante, phase lock y retiming A/V pertenecen al camino MVP.

## Overlay por frame (ADR-0006 — WYSIWYG)

```python
@dataclass(frozen=True)
class ImageOverlay:
    path: str                  # PNG con alfa
    x: float                   # normalizado 0..1, top-left origin
    y: float                   # normalizado 0..1, top-left origin
    width: float               # normalizado 0..1; height = width * PNG aspect
    opacity: float = 1.0
    start_sec: float | None = None   # None = todo el video
    end_sec: float | None = None
    z_order: int = 0
    legacy_anchor: str | None = None  # solo migración; aspect real en render
```

- `OverlayConfig.images: tuple[ImageOverlay, ...] = ()` — lista de imágenes flotantes.
- **Legacy**: `logo_path / logo_position / logo_scale` se leen para sintetizar
  `images[0]` (rect derivado del anchor + scale); al guardar se escribe `images` y los
  campos legacy se reescriben desde `images[0]` (compat de lectura). La migración
  preserva la salida visual (SC-E26).
- El overlay migrado conserva `legacy_anchor` hasta que el usuario lo mueva; el
  render lo resuelve cuando conoce el aspect real del PNG y del frame. Una lista
  `images: []` explícita es autoritativa y elimina la vista legacy.
- **Render**: rect normalizado → rect en píxeles del frame de salida; resize con
  aspect del PNG (nunca distorsiona); alpha composite por z_order; ventana
  start/end; `opacity` escala el canal alfa. Texto: PIL `ImageDraw` → RGBA numpy →
  alpha composite; `text_duration_sec=None` → todo el video.
- **WYSIWYG**: la posición persistida se compone en `preview_frame` y en el render
  (mismo Director) → paridad píxel a píxel (SC-E25).
