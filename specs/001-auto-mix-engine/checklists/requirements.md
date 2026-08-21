# Requirements Checklist — Motor de render

Chequeo del spec antes de cerrar la feature (Phase F, T021).

## Trim (E1)

- [ ] FR-E01 extracción exacta `[start, start+duration]` + fps 30 (VFR ok)
- [ ] FR-E02 hwaccel de `hardware.py` con fallback software
- [ ] FR-E03 validación clip cabe en fuente antes de render

## Compose (E2)

- [ ] FR-E04 clip activo + blend por t, respetando Plan (snaps BPM)
- [ ] FR-E05 cut / crossfade (superposición) / fade-to-black (fades) / wipe (barrido,
  dirección); slide diferido
- [ ] FR-E17 fades globales `fade_in_sec`/`fade_out_sec` del master

## Overlays (E3)

- [ ] FR-E06 texto PIL + logo PNG alfa, posiciones y `text_duration_sec`

## Audio (E4)

- [ ] FR-E07 concat clips + VO ducking + BGM reducido + normalización -1 dBFS

## Encode + publicación (E5)

- [ ] FR-E08 pipe + codec/hwaccel detectado + AAC + publicación atómica
- [ ] FR-E09 un MP4 por formato (youtube + tiktok), nombres del project
- [ ] FR-E10 9:16 = center-crop del master (607×1080 → 1080×1920)

## Director (E6)

- [ ] FR-E11 preview_frame(t) == render (mismo Director)
- [ ] FR-E12 cancelable + progreso 0–100 + memoria acotada

## Análisis y sync (E7)

- [ ] FR-E13 `analyze_audio()` → AudioAnalysis (bpm/beats/downbeats/onsets/waveform/key)
- [ ] FR-E14 `sync_clip_audio_to_bpm` → atempo preservando pitch
- [ ] FR-E15 `harmonize_to_key` → pitch_shift preservando tempo
- [ ] FR-E16 cortes beats + picos combinados

## Success criteria

- [ ] SC-E01 trim ±1 frame
- [ ] SC-E02 master ±1 frame vs Plan
- [ ] SC-E03 preview == render píxel a píxel
- [ ] SC-E04 determinismo
- [ ] SC-E05 pico -1 dBFS ±0.5
- [ ] SC-E06 ffprobe OK ambos formatos (codec cadena + AAC)
- [ ] SC-E07 fallo/cancel: 0 temporales, previos intactos
- [ ] SC-E08 9:16 == crop (656,0,607,1080)
- [ ] SC-E09 memoria acotada (20+ clips)
- [ ] SC-E10 cortes BPM en beats (tol 1 frame)
- [ ] SC-E11 time-stretch: tempo ±1% objetivo, pitch sin cambio
- [ ] SC-E12 pitch-shift: key ±1 semitono, tempo sin cambio
- [ ] SC-E13 cada corte en beat o pico (tol 1 frame)
- [ ] SC-E14 fades globales: p=0 en t=0 y p=0 en total−fade_out
