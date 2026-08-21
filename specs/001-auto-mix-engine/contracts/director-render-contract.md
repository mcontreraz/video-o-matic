# Contract: Director ↔ FrameWriter (render)

**Owners**: `renderer.py` (Director) y `encoder.py` (FrameWriter).
**Status**: Approved en spec `001-auto-mix-engine`.

## Responsabilidades

**Director (`Director.render`)** garantiza:

- Frames BGR `uint8` numpy con las dimensiones exactas del `ExportProfile` activo,
  a `fps` constante, en orden temporal estricto.
- Número de frames = `ceil(total_duration_sec * fps)` (SC-E02).
- Un solo frame por llamada a `writer.write` (sin buffers gigantes; streaming).
- Chequea `cancel_event` entre frames y llama `writer.cancel()` al abortar.
- Invoca `progress(event)` con `RenderEvent` (progreso 0–100 monótono).

**FrameWriter** garantiza:

- Acepta frames hasta `close()`; después de `close()` no acepta más.
- `cancel()` aborta el pipe FFmpeg lo antes posible (best-effort).
- `publish()` mueve el temporal a destino con `os.replace` (atómico) y devuelve el
  path; devuelve `None` si fue cancelado o falló.
- Nunca publica un archivo incompleto (SC-E07).

## Flujo

```
renderer: workspace = TempWorkspace()
          writer = encoder.FrameWriter(workspace, profile, audio_wav, caps)
          result = director.render(writer, cancel_event, progress)
          if result.status == "completed" and all formats ok:
              writer.publish() → outputs
          workspace.cleanup()   # sin restos en fallo/cancel
```

## Multi-formato

- El Director renderiza **una sola vez** el master 16:9.
- La salida 9:16 es un post-pass FFmpeg: center-crop `(656, 0, 607, 1080)` +
  scale a `1080×1920` (geometry.center_crop_box).
- Publicación: todos los formatos se escriben en el workspace y se publican
  **solo si todos tuvieron éxito** (transaccionalidad multi-archivo).

## Cancelación y limpieza

- Cancelar o fallar ⇒ `workspace.cleanup()` elimina todo el trabajo parcial.
- Los MP4 publicados en runs anteriores nunca se tocan hasta el `os.replace` final.
