# Data Model — Motor de render

## TransitionConfig (video)

- `kind`: `cut` | `crossfade` (**superposición**) | `fade-to-black` (**fades**) |
  `wipe` (**barrido**). `slide` queda registrado en `TRANSITION_KINDS` pero diferido.
- `duration_sec`: debe ser < la duración de la toma más corta (validado en models).
- `wipe_direction`: `"left-right"` (default) | `"right-left"` | `"top-bottom"` |
  `"bottom-top"` — avance de la frontera del barrido.

## Project — campos nuevos

- `fade_in_sec: float = 0.0`, `fade_out_sec: float = 0.0` — fades globales desde/a
  negro en los bordes del master (FR-E17, SC-E14).
- `sync_clip_audio_to_bpm: bool = False` — time-stretch del audio de cada clip al
  BPM de la música (`atempo`, pitch preservado).
- `harmonize_to_key: bool = False` — pitch-shift del audio de cada clip a la key de
  la música (librosa `pitch_shift`, tempo preservado).

Todos entran en `persistence` (to/from dict, defaults tolerantes → carga sin romper
proyectos previos).

## AudioAnalysis (análisis completo del audio)

Producido por `analysis.analyze_audio()` (extiende `bpm.py`):

- `duration_sec`, `sample_rate`.
- `bpm`, `beats_sec`, `downbeats_sec` (de `bpm.py`/librosa).
- `onsets_sec`: picos/transients (`librosa.onset.onset_detect`) — candidatos de corte.
- `waveform`: envelope downsampled (RMS por columna, `waveform_points`) para la UI.
- `key: str | None` — `librosa.estimate_key` (ej. "C major"), None si no detectable.

## SegmentPlan

Producido por `Director.plan()` (ya implementado):

- `cuts`: tupla de `Cut(index, start_sec, duration_sec, snapped)`.
- `transition_kind`, `transition_duration_sec`.
- `total_duration_sec`.
- `bpm`, `beat_count` (opcional, cuando hay `BeatInfo`).

**Scoring de cortes (E7/FR-E16)**: el plan snap-ea a beats como hoy, pero cuando hay
`onsets_sec` prefiere el **pico más cercano** dentro de una tolerancia (ej. ±0.15s o
½ beat) si coincide con la ventana del corte — el corte cae en un beat o en un pico
(SC-E13).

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
- Publicación: escribir en el workspace → `publish()` mueve (os.replace) al destino.

## Audio maestro (mix)

Pipeline de una pasada con filter graph FFmpeg (sample-accurate):

1. `adelay` para posicionar VO intro/outro y BGM en el timeline.
2. `volume` para ducking del audio fuente durante VO (`duck_source_db`).
3. `amix` (inputs: fuente concat, VO, BGM) con normalize off.
4. `loudnorm` / ganancia final → pico -1 dBFS.
5. Salida WAV temporal (sin temp? — ver research.md) → mux en encode.

## Overlay por frame

- Texto: PIL `ImageDraw` → RGBA numpy → alpha composite sobre el frame.
- Logo: PNG RGBA redimensionado (`logo_scale`) → alpha composite en `logo_position`.
- Timing: `text_duration_sec=None` → todo el video; si no, solo la ventana configurada.
