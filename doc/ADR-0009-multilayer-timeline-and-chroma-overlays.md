# ADR-0009: Timeline multicapa y video-overlay chroma

- **Status**: Accepted; implementation pending (T066–T073)
- **Date**: 2026-08-27
- **Related**: ADR-0001 (Director compartido), ADR-0002 (PySide6), ADR-0006
  (overlays WYSIWYG), ADR-0008 (automix N pistas)
- **Supersedes**: la exclusión absoluta de chroma únicamente para el
  caso acotado de videos-overlay CTA; no habilita chroma en clips musicales ni
  corner-pinning

## Context

El timeline actual pinta dos lanes desde `Director.plan()` y convierte un click en
segundos. No representa overlays, no selecciona items, no expone sus ventanas de
tiempo y usa una escala fija. El texto es un singleton, las imágenes tienen timing
persistido pero no editable y las transiciones comparten una configuración global.
`gui_impl.py` también concentra timeline, stage, workers y controlador.

Además, el preview reduce cada fuente con un factor relativo. Durante un crossfade,
fuentes con resoluciones/orientaciones distintas pueden llegar a numpy con shapes
incompatibles. Render usa canvas fijo, por lo que hoy existen dos contratos de
geometría implícitos.

## Decision

### 1. Un solo reloj y un solo canvas de composición

Toda fuente se normaliza al canvas del master antes de blends y overlays. Preview
persistente, scrub exacto y render difieren en resolución/decoder, no en geometría.
El compositor valida shapes y reporta contexto antes de operar.

### 2. Project persiste intención; Plan resuelve ejecución

Los elementos temporales tienen ID estable, tipo, ventana y z-order. El Project
persiste la intención editable; Director deriva el Plan autoritativo. La escena Qt
solo proyecta y muta esos contratos mediante comandos testeables, nunca mantiene una
timeline paralela necesaria para renderizar.

Texto, imagen y video-overlay comparten semántica temporal. La migración del texto
singleton y `ImageOverlay` preserva píxeles y JSON legacy tolerante.

### 3. Transición por frontera

`TransitionConfig` sigue siendo el default del AutoMix. Cada frontera puede tener un
`TransitionCue` con kind, `overlap_sec` y origen auto/manual. El cue manual prevalece
en futuros recálculos. El overlap es una sola ventana usada por composición visual,
audio y duración total; se descuenta exactamente una vez.

Esto supersede para planes Phase J la semántica histórica de `Director.plan`, donde
los clips eran contiguos y el blend no reducía `total_duration_sec`. No modifica la
carga de planes legacy. La GUI limita un overlap nuevo a la duración menor menos un
frame; datos externos inválidos se rechazan en validación.

### 4. Interacción estilo editor, alcance acotado

El timeline muestra lanes para fuentes, transiciones y overlays. Cuerpo/handles
mueven o recortan ventanas; las transiciones se seleccionan en la frontera y exponen
tipo/duración. Cmd+rueda en macOS o Ctrl+rueda en Windows/Linux hace zoom bajo cursor;
rueda sin modificador desplaza; +/− y Fit completan la navegación.

Zoom es una transformación del viewport. No cambia medios, BPM, duración persistida,
velocidad ni pitch. **Time stretching queda fuera de alcance.**

### 5. Compositor multicapa y chroma CTA

Un compositor resuelve capas activas, z-order y geometría, llamado siempre desde
`Director.preview_frame`. MasterPreview usa la misma geometría para chrome/hit-test.
El video-overlay añade un reloj fuente y decoder persistente acotado. La primera
versión es muted, play-once y puede producir alpha por chroma configurable (color,
tolerancia, softness y spill suppression).

No se incorpora chroma a los clips musicales, reemplazo de fondo, tracking,
corner-pinning, loop ni audio de overlay.

### 6. Límites modulares

- `timeline.py`: operaciones temporales puras y validación.
- `compositor.py`: capas activas, geometría y composición.
- `timeline_widget.py`: escena Qt, items, handles, zoom y scroll.
- `master_preview.py`: stage WYSIWYG y chrome de selección.
- `media_workers.py`: decode/análisis/render fuera del hilo Qt.
- `renderer.Director`: orquestación y única entrada compartida preview/render.

Los nombres finales pueden variar durante T068, pero las responsabilidades no deben
volver a concentrarse en `gui_impl.py`.

## Consequences

### Positive

- Overlays y transiciones se entienden y editan en el mismo reloj que se renderiza.
- El bug de shapes se elimina en el límite correcto, antes del blend.
- Chroma se añade como una capa nueva sin ramificar preview y render.
- Zoom/fit permite revisar proyectos largos sin mutar su contenido.

### Trade-offs

- Migración de contratos y selección por ID en vez de índices efímeros.
- Más decoders simultáneos: la política LRU debe considerar transición + CTA activo.
- Preview de audio equal-power puede aproximar el DSP del render; cualquier diferencia
  debe mostrarse, nunca llamarse paridad exacta.

## Acceptance gate

ADR aceptable cuando T066–T073 demuestren: canvas homogéneo, migración sin cambios
visuales, zoom que no cambia JSON, cues manuales persistentes, overlap A/V único,
overlays temporales WYSIWYG y CTA chroma preview==render con recursos acotados.
