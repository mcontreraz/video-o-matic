# Requirements Checklist — Motor de render

Chequeo del release gate ADR-0007 (engine T037 + producto T041). Solo los ítems MVP
bloquean el release; la sección post-MVP preserva ADR-0003/ADR-0005 como roadmap.

## Gate MVP — contrato de producto

- [ ] 2+ videos → automix → preview → MP4 16:9 y 9:16 con una sola BGM opcional
- [ ] Con BGM, es la única ancla y el audio incidental de videos queda silenciado
- [ ] Sin BGM, audio fuente en orden, A/V sync y sin tempo/pitch transformation
- [ ] Ninguna tarea o backend post-MVP es necesario para completar T037/T041

## Ingesta y selección automática (ADR-0004)

- [ ] FR-E23 selection_mode auto/fixed + migración v1→fixed
- [ ] FR-E24 subset MVP visual: black/exposure, freeze/motion y blur; sparse/import-safe
- [ ] FR-E25 candidatos completos, scoring determinista y fallback seguro
- [ ] FR-E26 un SelectedClipRange persistido y compartido por trim/preview/render

## Trim (E1)

- [ ] FR-E01 extracción exacta `[start, start+duration]` + fps 30 (VFR ok)
- [ ] FR-E02 hwaccel de `hardware.py` con fallback software
- [ ] FR-E03 validación clip cabe en fuente antes de render

## Compose (E2)

- [ ] FR-E04 clip activo + blend por t, respetando Plan (snaps BPM); timeline
  secuencial, ventana centrada en el corte
- [ ] FR-E05 cut / crossfade; fade-to-black, wipe y slide quedan post-MVP
- [ ] FR-E17 fades globales `fade_in_sec`/`fade_out_sec` del master

## Overlays (E3)

- [ ] FR-E06 texto PIL + N imágenes PNG alfa (`OverlayConfig.images`) por frame:
  rect normalizado, aspect, opacidad, ventana y z-order (ADR-0006)

## Mix de audio (E4, ADR-0003)

- [ ] FR-E07 BGM + VO/ducking con audio incidental silenciado; sin BGM, audio fuente
- [ ] FR-E18 mix float32: ganancia desde LUFS, ceiling -1 dBTP, -14 LUFS objetivo,
  crossfade equal-power, AAC una vez
- [ ] FR-E19 análisis/planning deterministas + cache (fingerprint/schema/backend)

## Encode + publicación (E5)

- [ ] FR-E08 pipe + codec/hwaccel detectado + AAC + publicación
- [ ] FR-E09 un MP4 por formato (youtube + tiktok), nombres del project
- [ ] FR-E10 9:16 = center-crop del master (607×1080 → 1080×1920)

## Director (E6)

- [ ] FR-E11 preview_frame(t) == render (mismo Director, mismo TransitionPlan)
- [ ] FR-E12 cancelable + progreso 0–100 + memoria acotada

## Análisis y cortes visuales (E7, ADR-0007)

- [ ] FR-E13 subset MVP: BPM/confianza, beats reales, waveform, LUFS/true peak y audible
- [ ] FR-E16 cortes visuales sobre beats con confianza; fallback temporal determinista
- [ ] FR-E27 rect normalizado persistido por overlay + render idéntico en preview/master;
  legacy `logo_*` migra a `images[0]` (ADR-0006)

## GUI mínima (E9, ADR-0002/0007)

- [ ] FR-E28 videos+BGM, preview, Automix & Render, progreso/cancel y abrir output
- [ ] SC-E27 flujo completo sin controles BPM/key/codec y ventana responsiva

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
- [ ] SC-E14 fades globales: p=0 en t=0 y p=0 en total−fade_out
- [ ] SC-E16 LUFS final ±0.5 del objetivo; true peak ≤ -1 dBTP
- [ ] SC-E17 análisis/planning deterministas y cache-versioned; preview==render
  consumen el mismo TransitionPlan
- [ ] SC-E20 black/freeze lead-in selecciona rango útil posterior
- [ ] SC-E21 fixed conserva exactamente el offset
- [ ] SC-E22 rango cabe, conserva duración y memoria acotada
- [ ] SC-E23 cache corrupto/fallo de análisis recupera con fallback
- [ ] SC-E24 preview/render consumen el mismo SelectedClipRange
- [ ] SC-E25 overlay en el mismo rect normalizado en preview y master (paridad píxel)
- [ ] SC-E26 proyecto v1 con `logo_*` migra a `images[0]` con salida visual idéntica

## Post-MVP — no bloquea T037 ni T041

- [ ] FR-E14/FR-E21 beatmatch, ratio canónico y `TempoMatchPlan`
- [ ] FR-E15 key/pitch/harmonía
- [ ] FR-E20 cadena DSP observable y modos strict/best-effort
- [ ] FR-E22 fase de todos los beats y tempo variable
- [ ] SC-E11/SC-E12 exactitud tempo/pitch y retiming A/V
- [ ] SC-E13 tie-break por onsets, SC-E15 fase ≤10 ms
- [ ] SC-E18 ratios recíprocos y SC-E19 mapa variable sin deriva

## Phase K — Auto Cue vocal-safe (T074, independiente)

- [ ] FR-E39 silencio de borde conservador (`-55 dBFS`/`0.5 s`), sin eliminar
  voz pre-beat; `fixed` y fallback de rango completo preservados; cache invalidado
- [ ] SC-E35 silencio digital se recorta dentro de 1 frame, intro a `-50 dBFS`
  se conserva desde su primer audio y nunca salta al beat tardío
