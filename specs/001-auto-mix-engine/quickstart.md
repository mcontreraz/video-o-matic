# Quickstart and Acceptance Run — Motor de render

El audio se rige por ADR-0003 y ADR-0005 (tramo 1 = core, sin Pedalboard; tramo 2
opcional y GPL-gated). Requisitos: FFmpeg/ffprobe en PATH, dependencias instaladas,
suite verde previa.

1. Generar fuentes sintéticas:
   ```bash
   ffmpeg -y -f lavfi -i testsrc2=duration=10:size=640x360:rate=30 -pix_fmt yuv420p -c:v libx264 /tmp/s1.mp4
   ffmpeg -y -f lavfi -i testsrc2=duration=8:size=1280x720:rate=30 -pix_fmt yuv420p -c:v libx264 /tmp/s2.mp4
   ffmpeg -y -f lavfi -i testsrc2=duration=6:size=640x360:rate=30 -pix_fmt yuv420p -c:v libx264 /tmp/s3.mp4
   ffmpeg -y -f lavfi -i "sine=frequency=440:duration=12" /tmp/tone.wav
   ```
2. Proyecto de prueba con 3 clips (5s/4s/3s), crossfade 0.5s, texto "MIX", BGM tone,
   `sync_to_bpm: false` (sin audio real de música).
3. Generar PNG de overlay con alfa y colocarlo en el project con rect normalizado
   (ADR-0006):
   ```bash
   python3 -c "from PIL import Image; im=Image.new('RGBA',(200,100),(255,0,0,160)); im.save('/tmp/logo.png')"
   ```
   → `overlays.images: [{"path": "/tmp/logo.png", "x": 0.05, "y": 0.05, "width": 0.2,
   "opacity": 1.0}]` → verificar el mismo rect en preview y en ambos MP4 (SC-E25);
   y un project legacy con `logo_path/logo_position/logo_scale` → migra a `images[0]`
   con salida idéntica (SC-E26).
3. `python -m videoomatic doctor` → confirmar codec/hwaccel + backends de audio
   disponibles + license mode (ADR-0003).
4. `python -m videoomatic analyze tone.wav --json` → verificar bpm+confianza,
   onsets/phrase, key y loudness (E7).
5. `python -m videoomatic validate project.json` → sin errores.
6. `python -m videoomatic render project.json` → 2 MP4 en `output/`.
7. Verificar:
   ```bash
   ffprobe -v error -show_entries stream=codec_name,width,height -of csv output/<name>_full.mp4
   ffprobe -v error -show_entries stream=codec_name,width,height -of csv output/<name>_short.mp4
   ls output/                       # sin archivos .tmp
   ```
   Y loudness del master: `ffmpeg -i output/<name>_full.mp4 -af ebur128 -f null -` →
   integrated ≈ -14 LUFS, true peak ≤ -1 dBTP (SC-E16).
8. `python -m unittest discover -s tests -v` → suite completa verde.
9. Ejecutar fixture ADR-0004: video con 2s black/freeze seguido de movimiento; auto
   debe elegir después de 2s, fixed debe conservar 0, cache corrupto debe recuperarse.
10. Ejecutar los fixtures de clicks 124→128 y 128→124: verificar ratios
   `1.032258...` / `0.96875`, error de cada beat ≤10 ms y fallback fuera del 6%.
11. Ejecutar fixture de tempo variable: múltiples `TempoSegment`, anchors sin deriva;
    con backend constante debe elegir corte/fade.
12. Ejecutar integración con BGM musical + clip con audio incidental: BGM debe ser
    target; el audio incidental nunca se convierte en ancla.
13. Marcar el checklist `checklists/requirements.md` como completado.
