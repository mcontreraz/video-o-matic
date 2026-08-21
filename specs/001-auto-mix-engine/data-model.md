# Data Model — Motor de render

## SegmentPlan

Producido por `Director.plan()` (ya implementado):

- `cuts`: tupla de `Cut(index, start_sec, duration_sec, snapped)`.
- `transition_kind`, `transition_duration_sec`.
- `total_duration_sec`.
- `bpm`, `beat_count` (opcional, cuando hay `BeatInfo`).

Uso: el composer resuelve para cada `t` el/los clips activos y la ventana de blend.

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
