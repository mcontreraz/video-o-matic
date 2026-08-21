# Requirements Checklist — Motor de render

Chequeo del spec antes de cerrar la feature (Phase H, T036). El audio se rige por
ADR-0003 y ADR-0005 (tramo 1 = core; tramo 2 opcional y GPL-gated).

## Ingesta y selección automática (ADR-0004)

- [ ] FR-E23 selection_mode auto/fixed + migración v1→fixed
- [ ] FR-E24 análisis sparse/import-safe sin ML/red ni memoria full-resolution
- [ ] FR-E25 candidatos completos, scoring determinista y fallback seguro
- [ ] FR-E26 SelectedClipRange persistido y compartido por trim/preview/render

## Trim (E1)

- [ ] FR-E01 extracción exacta `[start, start+duration]` + fps 30 (VFR ok)
- [ ] FR-E02 hwaccel de `hardware.py` con fallback software
- [ ] FR-E03 validación clip cabe en fuente antes de render

## Compose (E2)

- [ ] FR-E04 clip activo + blend por t, respetando Plan (snaps BPM); timeline
  secuencial, ventana centrada en el corte
- [ ] FR-E05 cut / crossfade (superposición) / fade-to-black (fades) / wipe (barrido,
  dirección); slide diferido
- [ ] FR-E17 fades globales `fade_in_sec`/`fade_out_sec` del master

## Overlays (E3)

- [ ] FR-E06 texto PIL + N imágenes PNG alfa (`OverlayConfig.images`) por frame:
  rect normalizado, aspect, opacidad, ventana y z-order (ADR-0006)

## Mix de audio (E4, ADR-0003)

- [ ] FR-E07 VO ducking + BGM + clips mudos integrados al mix
- [ ] FR-E18 mix float32: ganancia desde LUFS, ceiling -1 dBTP, -14 LUFS objetivo,
  crossfade equal-power, AAC una vez
- [ ] FR-E19 análisis/planning deterministas + cache (fingerprint/schema/backend)
- [ ] FR-E20 cadena DSP explícita (Pedalboard → rubberband → atempo → none+warn);
  strict/best-effort

## Encode + publicación (E5)

- [ ] FR-E08 pipe + codec/hwaccel detectado + AAC + publicación
- [ ] FR-E09 un MP4 por formato (youtube + tiktok), nombres del project
- [ ] FR-E10 9:16 = center-crop del master (607×1080 → 1080×1920)

## Director (E6)

- [ ] FR-E11 preview_frame(t) == render (mismo Director, mismo TransitionPlan)
- [ ] FR-E12 cancelable + progreso 0–100 + memoria acotada

## Análisis y sync (E7, ADR-0003)

- [ ] FR-E13 AudioAnalysis completo (bpm+confianza, beat map, onsets, phrase,
  waveform, KeyEstimate, LUFS/true peak, audible)
- [ ] FR-E14 `sync_clip_audio_to_bpm` → segmento vinculado, cap 6%, A/V en sync
- [ ] FR-E15 `harmonize_to_key` → cap 2 semitonos, desactivado si key incierta
- [ ] FR-E16 cortes siempre en beat grid; onsets como tie-break (SC-E10/E13)
- [ ] FR-E21 ratio único target/source + TempoMatchPlan sample-accurate + cap 6%
- [ ] FR-E22 validación de todos los beats + mapa variable; sin downbeats fabricados
- [ ] FR-E27 rect normalizado persistido por overlay + render idéntico en preview/master;
  legacy `logo_*` migra a `images[0]` (ADR-0006)

## Success criteria

- [ ] SC-E01 trim ±1 frame
- [ ] SC-E02 master ±1 frame vs Plan
- [ ] SC-E03 preview == render píxel a píxel
- [ ] SC-E04 determinismo
- [ ] SC-E05 true peak ≤ -1 dBTP en el master
- [ ] SC-E06 ffprobe OK ambos formatos (codec cadena + AAC)
- [ ] SC-E07 fallo/cancel: 0 temporales, previos intactos (rollback)
- [ ] SC-E08 9:16 == crop (656,0,607,1080)
- [ ] SC-E09 memoria acotada (20+ clips)
- [ ] SC-E10 cortes BPM en beats (tol 1 frame)
- [ ] SC-E11 tempo solicitado ±1%; pitch drift ≤10 cents; A/V sync ≤1 frame
- [ ] SC-E12 pitch solicitado ±10 cents; duración drift ≤1 bloque
- [ ] SC-E13 cada corte en beat (tie-break onsets, nunca fuera del grid)
- [ ] SC-E14 fades globales: p=0 en t=0 y p=0 en total−fade_out
- [ ] SC-E15 fase beat/downbeat ≤10 ms con confianza alta
- [ ] SC-E16 LUFS final ±0.5 del objetivo; true peak ≤ -1 dBTP
- [ ] SC-E17 análisis/planning deterministas y cache-versioned; preview==render
  consumen el mismo TransitionPlan
- [ ] SC-E18 ratios 124→128 = 1.032258... y 128→124 = 0.96875
- [ ] SC-E19 cada beat ≤10 ms; tempo variable usa múltiples segmentos sin deriva
- [ ] SC-E20 black/freeze lead-in selecciona rango útil posterior
- [ ] SC-E21 fixed conserva exactamente el offset
- [ ] SC-E22 rango cabe, conserva duración y memoria acotada
- [ ] SC-E23 cache corrupto/fallo de análisis recupera con fallback
- [ ] SC-E24 preview/render consumen el mismo SelectedClipRange
- [ ] SC-E25 overlay en el mismo rect normalizado en preview y master (paridad píxel)
- [ ] SC-E26 proyecto v1 con `logo_*` migra a `images[0]` con salida visual idéntica
