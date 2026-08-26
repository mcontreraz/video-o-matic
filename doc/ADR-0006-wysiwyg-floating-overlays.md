# ADR-0006: WYSIWYG floating PNG overlays

- **Status**: Accepted
- **Date**: 2026-08-21 (amended 2026-08-25: interactive PNG **and text** editing
  is a required future product capability)
- **Related**: ADR-0001 (shared Director ⇒ preview == render), ADR-0002
  (PySide6 preview GUI)
- **Delivery applicability**: normalized-rect persistence + preview==render parity
  (SC-E25/E26) exist in the engine. Interactive add/select/drag/resize for PNGs
  and free positioning for text are required future product behavior, not optional
  GUI polish. The current GUI is non-conforming until that editor exists.
- **Supersedes**: the single-logo, fixed-anchor model (`OverlayConfig.logo_path /
  logo_position / logo_scale`) in favor of a list of normalized-rectangle
  `ImageOverlay` entries; the legacy fields remain as a load-compatible view

## Context

The product needs branding/decoration elements that float on the master video — a
logo in a corner, watermarks, stickers — placed **freely and visually** (WYSIWYG):
what the user sees in the preview is exactly what renders in the master.

The current contract supports only **one** logo at a **fixed anchor** (`top-right`,
`logo_scale`). Anchors cannot express "a little lower than top-right, slightly
smaller", and there is no place for a second image. Requiring numeric coordinates
would break the one-click automix workflow.

ADR-0001 Pattern A makes WYSIWYG structural: `preview_frame(t)` and the final render
share the same `Director`, and overlays are composed inside `preview_frame`. If the
position is persisted in the project, preview and master cannot diverge — no extra
synchronization mechanism is needed.

## Decision

### 1. A list of normalized-rectangle image overlays

```python
@dataclass(frozen=True)
class ImageOverlay:
    path: str                  # alpha PNG
    x: float                   # normalized 0..1, top-left origin
    y: float                   # normalized 0..1, top-left origin
    width: float               # normalized 0..1; height = width * PNG aspect
    opacity: float = 1.0
    start_sec: float | None = None   # None = whole video
    end_sec: float | None = None
    z_order: int = 0

@dataclass(frozen=True)
class OverlayConfig:
    ...
    images: tuple[ImageOverlay, ...] = ()
```

- Coordinates are **normalized to the output frame** (0..1), top-left origin —
  resolution-independent, identical placement in the 16:9 master and the 9:16
  center-crop post-pass is *not* required (see 4).
- **Aspect**: width-driven — height = `width * png_h / png_w`; the PNG is never
  distorted. A locked aspect is implied; free-stretch is not in scope.
- **Timing**: optional `start_sec`/`end_sec` per image; `None` = entire video.
- **Stacking**: `z_order` (higher on top).

### 2. Legacy compatibility and migration

- `logo_path / logo_position / logo_scale` remain **load-compatible**: on load they
  synthesize `images[0]` with the rect derived from the anchor and scale.
- Saving always writes `images`; the legacy fields are rewritten from `images[0]`
  for readers of the old shape, so old consumers keep working.
- Migrated entries retain an optional compatibility-only `legacy_anchor` until
  the user moves them. Rendering resolves that anchor after the PNG and output
  frame aspects are known; this prevents center/bottom legacy logos from clipping.
- An explicit `images: []` is authoritative and clears the mirrored legacy logo.
- The migration must preserve the **visual output**: a v1 project loads and renders
  identically after migration (SC-E21).

### 3. WYSIWYG guarantee

- Overlays are composed in `Director.preview_frame` (Phase C) — the same frame path
  feeds preview and render (ADR-0001 Pattern A) ⇒ pixel parity (SC-E20).
- The GUI (ADR-0002) lets the user add multiple alpha PNGs, select/remove them and
  **drag/resize each image directly on the preview canvas**. It persists the
  normalized rect to the project JSON (atomic write) on release; numeric fields
  remain available under details for advanced users.
- Text is also a selectable visual overlay. The user edits its content and style,
  then drags it freely on the preview. Fixed values such as `top-left` and
  `bottom-center` are convenience presets only; they must not be the sole
  positioning mechanism.
- The future persisted text contract must therefore carry normalized placement
  (at minimum `x`/`y`, with its rendered bounds derived deterministically from
  text/font/style). Existing `text_position` projects migrate to the equivalent
  normalized preset without changing their rendered output.
- Selection outlines, resize handles and other editor chrome are GUI-only and must
  never appear in `Director.preview_frame()` or the exported media.
- No modal positioning dialogs, no mandatory editing step — the default automix
  places nothing extra.

### 4. Rendering and formats

- Overlays are placed in **output-frame normalized space**: the 16:9 master renders
  them at their rect; the 9:16 post-pass (center-crop 607×1080 → 1080×1920) crops
  the master, so overlays outside the crop are naturally cut — consistent with
  "what you see in the 16:9 preview" semantics. A per-format overlay placement
  (different logo position for Shorts) is a future extension, not this ADR.
- Cost: one alpha composite per frame per image in numpy — negligible; each PNG is
  decoded once and cached per export profile (assets prepared once per worker,
  chroma-tv pattern).

## Agent implementation order

1. Amend the engine spec kit (spec/data-model/research/plan/tasks/quickstart) and
   discovery to reference this ADR.
2. Add `ImageOverlay`, `OverlayConfig.images`, legacy synthesis/migration and
   persistence tests (v1 projects keep their visual output).
3. Implement `render_image_overlays()`: normalized rect → target pixel rect,
   aspect-kept resize, opacity, timing, z-order; pure function tests on synthetic
   RGBA frames (16:9 and 9:16).
4. Extend Phase C overlay tests to assert preview-frame parity (SC-E20).
5. GUI (ADR-0002 phase): add/list/select/remove PNGs; drag/resize PNGs; select and
   freely drag text; write normalized placement for both asset types.

Do not combine contract migration and GUI drag implementation in one task.

## Acceptance criteria

- An overlay placed at `(0.05, 0.05, 0.2)` in the preview renders at the same
  normalized rect in the master (pixel parity within rounding).
- Height follows PNG aspect; the image is never distorted.
- A v1 project with `logo_*` loads and renders identically after migration to
  `images[0]`.
- Two overlays with different `z_order` stack correctly; timing windows hide/show
  the image at the configured seconds.
- `opacity=0.5` halves the alpha contribution (blend check).
- 16:9 and 9:16 masters both render the overlay without distortion (the 9:16
  center-crop may cut it, by design).
- Preview and render consume the same persisted `images` tuple.
- A user can add at least two PNGs from the GUI, order/select/remove them and place
  each without editing JSON.
- A user can drag both a PNG and the text overlay to arbitrary positions; saving,
  reopening and rendering preserves those positions within pixel-rounding error.

## Consequences

### Positive

- True WYSIWYG branding with zero extra sync machinery (structural via ADR-0001).
- Multiple floating images (logo, watermarks, stickers) with per-image timing and
  stacking.
- Resolution-independent placement; legacy projects keep their output.

### Trade-offs

- Contract growth: `images` tuple + migration path.
- GUI drag/resize and selection are a required interaction surface (ADR-0002
  phase) and require focused Qt event/geometry tests.
- Per-format overlay placement (different Shorts position) is not yet supported.

## Revisit when

- Per-export-profile overlay placement becomes a requirement (different logo
  position for 9:16).
- Video-in-overlay (animated PNG/loop) or per-overlay effects (rotation, blur) are
  required.
- GPU acceleration of the composite becomes necessary for many concurrent images.
