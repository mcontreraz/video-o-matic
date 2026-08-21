# Quickstart y acceptance run — MVP

Este gate implementa ADR-0007: videos separados + una BGM opcional → automix →
preview → MP4 16:9 y 9:16. Requiere FFmpeg/ffprobe y la suite verde.

1. Generar tres videos cortos. Al menos uno debe comenzar con 2 s negros/congelados
   y luego mostrar movimiento; los videos incluyen un tono incidental distinguible.
2. Generar una BGM de clicks con beats conocidos y duración suficiente para el mix.
3. Crear un proyecto con selección `auto`, tomas de ~5 s, crossfade de 0.5 s, texto,
   una imagen PNG alfa con rect normalizado y la BGM. No activar flags post-MVP.
4. Ejecutar:

   ```bash
   python -m videoomatic doctor
   python -m videoomatic analyze /tmp/bgm.wav --json
   python -m videoomatic validate /tmp/project.json
   python -m videoomatic render /tmp/project.json
   ```

5. Verificar que el rango automático evita black/freeze, `fixed` conserva exactamente
   su offset y preview/render consumen el mismo `SelectedClipRange`.
6. Verificar que cada corte visual está a no más de un frame de un beat cuando la
   confianza es suficiente; con confianza baja debe haber fallback temporal estable.
7. Escuchar/medir el master: la BGM es el único ancla, el audio incidental no aparece,
   VO hace ducking, loudness queda a -14 LUFS ±0.5 y true peak ≤ -1 dBTP.
8. Renderizar también un fixture sin BGM y comprobar que el audio fuente se conserva
   en orden y sincronizado, sin cambio de tempo o pitch.
9. Confirmar overlay WYSIWYG y exportación:

   ```bash
   ffprobe -v error -show_entries stream=codec_name,width,height -of csv output/<name>_full.mp4
   ffprobe -v error -show_entries stream=codec_name,width,height -of csv output/<name>_short.mp4
   python3 -m unittest discover -s tests -v
   python3 -m compileall -q videoomatic tests
   ```

   Ambos MP4 deben ser reproducibles, no deben quedar `.tmp` y un fallo/cancelación
   debe conservar outputs previos.
10. Tras pasar el engine gate, lanzar `python -m videoomatic gui` y repetir desde la
    UI: agregar/reordenar videos, elegir BGM, preview, “Automix & Render”, progreso,
    cancelación y abrir output. No deben aparecer controles BPM/key/codec/timeline.

## No forma parte de este gate

Los fixtures 124↔128, error de fase ≤10 ms, tempo variable, `TempoMatchPlan`, key,
pitch, Pedalboard/Rubber Band, múltiples highlights y “otro momento” son aceptación
post-MVP. Se ejecutarán al implementar P001–P006; no bloquean T037 ni T041.
