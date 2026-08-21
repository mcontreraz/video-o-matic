# Data Model — Motor de render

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

**Scoring de cortes (E7/FR-E16)**: los cortes caen **siempre en el beat grid**
(SC-E10). Cuando hay `onsets_sec`, el snap prefiere el **beat con onset** dentro de
±½ beat (tie-break entre beats candidatos) — nunca se mueve un corte fuera del grid
(hallazgo #5 cerrado).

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

## Audio maestro (mix)

Pipeline de **una pasada** con filter graph FFmpeg (sample-accurate) que escribe el
WAV maestro **en el TempWorkspace** (hallazgo #7 cerrado — el encoder lo muxea desde
ese archivo):

1. `adelay` para posicionar VO intro/outro y BGM en el timeline.
2. `volume` para ducking del audio fuente durante VO (`duck_source_db`).
3. `amix` (inputs: fuente concat, VO, BGM) con normalize off.
4. `loudnorm` / ganancia final → pico -1 dBFS.
5. Salida `master.wav` en el workspace → `encoder.encode_frames(..., audio_wav=...)`.

## Overlay por frame

- Texto: PIL `ImageDraw` → RGBA numpy → alpha composite sobre el frame.
- Logo: PNG RGBA redimensionado (`logo_scale`) → alpha composite en `logo_position`.
- Timing: `text_duration_sec=None` → todo el video; si no, solo la ventana configurada.
