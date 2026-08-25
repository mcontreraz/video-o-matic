# Quickstart y acceptance run — MVP

Este gate implementa ADR-0008: N videos con sus pistas musicales → automix
(N-track, phase-locked cuando es posible) → preview → MP4 16:9 y 9:16.
Requiere FFmpeg/ffprobe y la suite verde.

1. Generar tres videos cortos. Al menos uno debe comenzar con 2 s negros/congelados
   y luego mostrar movimiento; los videos incluyen una pista de audio (tono o
   clicks) distinguible. Los clips 124↔128 BPM sirven para el acceptance de
   phase lock.
2. Crear un proyecto con selección `auto` (o `fixed` para verificar el offset),
   tomas de ~2-5 s, crossfade de 0.5 s, texto y una imagen PNG alfa con rect
   normalizado. No activar flags post-MVP.
3. Ejecutar:

   ```bash
   python -m videoomatic doctor
   python -m videoomatic analyze /tmp/clip1.mp4 --json
   python -m videoomatic plan /tmp/project.json
   python -m videoomatic validate /tmp/project.json
   python -m videoomatic render /tmp/project.json
   ```

4. Verificar que el rango automático evita black/freeze, `fixed` conserva exactamente
   su offset y preview/render consumen el mismo `SelectedClipRange` (FR-E26) y el
   mismo `TransitionPlan` (FR-E11) — el video decodifica desde `media_start_sec +
   local` para compartir el mismo momento que el audio.
5. Verificar que el master contiene TODAS las pistas fuente (ADR-0008): no existe
   ruta BGM que las silencie. Con dos pistas cualificadas (rate dentro del 6% y
   fase ≤10 ms), el incoming se retimea y ambos suenan en la misma grilla; con
   confianza baja el plan cae en fallback honesto (corte limpio/fade corto).
6. Escuchar/medir el master: loudness a -14 LUFS ±0.5, true peak ≤ -1 dBTP,
   ducking del VO cuando hay voice-over.
7. Confirmar overlay WYSIWYG y exportación:

   ```bash
   ffprobe -v error -show_entries stream=codec_name,width,height -of csv output/<name>-youtube.mp4
   ffprobe -v error -show_entries stream=codec_name,width,height -of csv output/<name>-tiktok.mp4
   python3 -m unittest discover -s tests -v
   python3 -m compileall -q videoomatic tests
   ```

   Ambos MP4 deben ser reproducibles (h264 + AAC), el 9:16 es el center-crop del
   master 16:9, no deben quedar `.tmp`/`.bak` y un fallo/cancelación debe
   conservar outputs previos (TempWorkspace.publish_all con backup/rollback).
8. Tras pasar el engine gate, lanzar `python -m videoomatic gui` y repetir desde la
   UI: agregar/reordenar videos, preview, “Automix & Render”, progreso, cancelación
   y abrir output. No deben aparecer controles BPM/key/codec/timeline.

## No forma parte de este gate

Tempo variable, key/pitch, Pedalboard/Rubber Band, EQ DJ, múltiples highlights y
“otro momento” son aceptación post-MVP (P001–P006). El `batch` CLI es post-MVP.
