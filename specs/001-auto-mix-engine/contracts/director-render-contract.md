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
- `publish()` mueve **su** temporal al destino con `os.replace` y devuelve el path;
  devuelve `None` si fue cancelado o falló. El commit transaccional multi-archivo lo
  orquesta `TempWorkspace.publish_all()` (backup/rollback, hallazgo #6).
- Nunca publica un archivo incompleto (SC-E07).

## Flujo

```
renderer: workspace = TempWorkspace()
          master_wav = audio.mix_master_audio(project, workspace)   # → master.wav
          writer = encoder.FrameWriter(workspace, profile, master_wav, caps)
          result = director.render(writer, cancel_event, progress)
          if result.status == "completed" and all formats ok:
              workspace.publish_all(outputs, dest_dir)   # backup/rollback
          workspace.cleanup()   # sin restos en fallo/cancel
```

## Multi-formato y publicación

- El Director renderiza **una sola vez** el master 16:9.
- La salida 9:16 es un post-pass FFmpeg: center-crop `(656, 0, 607, 1080)` +
  scale a `1080×1920` (geometry.center_crop_box).
- **`publish_all` (hallazgo #6)**: commit con backup/rollback — `.bak` de destinos
  existentes → `os.replace` de todos → ante cualquier fallo, restaurar `.baks` y
  borrar publicados → `.bak` se eliminan solo al éxito total. Dos `os.replace`
  consecutivos no son atómicos; este commit da el comportamiento transaccional
  esperado (SC-E07).

## Cancelación y limpieza

- Cancelar o fallar ⇒ `workspace.cleanup()` elimina todo el trabajo parcial.
- Los MP4 publicados en runs anteriores nunca se tocan hasta el `os.replace` final.
