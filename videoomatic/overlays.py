"""Text + floating PNG overlay rendering (Phase D, T014/T016; ADR-0006).

Overlays are composed per frame from persisted normalized rects. This module
provides the single overlay operation that T033 must wire into both
`Director.preview_frame` and the render loop to establish SC-E25 parity.

- Text: PIL `ImageDraw` → numpy RGBA layer → alpha composite (`render_text_layer`).
- Images: normalized rect → pixel rect, aspect-kept resize (never distorts),
  `opacity` scales alpha, `start_sec`/`end_sec` window, `z_order` stacking
  (`render_image_overlays`).

PIL and numpy are imported lazily (AGENTS.md): the module stays import-safe
without either installed.
"""

from __future__ import annotations

from .geometry import ANCHORS, anchor_to_rect
from .models import OverlayConfig, Project

_PNG_CACHE: dict = {}          # path → decoded RGBA (bounded, per-process)
MAX_CACHE_ENTRIES = 64
TEXT_MARGIN_FRAC = 0.05        # text inset from the frame edge


def text_visible(config: OverlayConfig, time_sec: float, total_sec: float) -> bool:
    """Whether the text overlay is active at `time_sec`.

    None → always visible; otherwise only during the first
    `text_duration_sec` seconds (title-at-start convention).
    """
    if config.text is None:
        return False
    if config.text_duration_sec is None:
        return True
    return 0.0 <= time_sec < config.text_duration_sec


# --------------------------------------------------------------------------- #
# Text (T014)
# --------------------------------------------------------------------------- #
def _load_font(size: int):
    """Pillow's bundled scalable font (deterministic across platforms)."""
    from PIL import ImageFont

    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover - Pillow < 10.1
        return ImageFont.load_default()


def _parse_color(hex_color: str) -> tuple[int, int, int]:
    """'#RRGGBB' (or '#RGB') → (r, g, b)."""
    value = hex_color.lstrip("#")
    if len(value) == 3:
        value = "".join(c * 2 for c in value)
    if len(value) != 6:
        raise ValueError(f"invalid color {hex_color!r}; expected #RRGGBB")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _text_anchor(bbox_w: int, bbox_h: int, position: str,
                 frame_w: int, frame_h: int) -> tuple[int, int]:
    """Top-left pixel for a text bbox placed at a frame anchor with a margin."""
    if position not in ANCHORS:
        raise ValueError(f"invalid text_position {position!r}; expected one of {ANCHORS}")
    margin = max(4, int(TEXT_MARGIN_FRAC * min(frame_w, frame_h)))
    if position == "top-left":
        return (margin, margin)
    if position == "top-center":
        return ((frame_w - bbox_w) // 2, margin)
    if position == "top-right":
        return (frame_w - bbox_w - margin, margin)
    if position == "center":
        return ((frame_w - bbox_w) // 2, (frame_h - bbox_h) // 2)
    if position == "bottom-left":
        return (margin, frame_h - bbox_h - margin)
    if position == "bottom-center":
        return ((frame_w - bbox_w) // 2, frame_h - bbox_h - margin)
    # bottom-right
    return (frame_w - bbox_w - margin, frame_h - bbox_h - margin)


def _text_anchor_free(bbox_w: int, bbox_h: int, anchor: str,
                      x: float, y: float,
                      frame_w: int, frame_h: int) -> tuple[int, int]:
    """Top-left pixel for a text bbox whose `anchor` point sits at (x, y).

    ADR-0006 §3 (T048): free placement — no preset margin, the box follows
    the normalized anchor position exactly (what the user dragged).
    """
    if anchor not in ANCHORS:
        raise ValueError(f"invalid text_anchor {anchor!r}; expected one of {ANCHORS}")
    if anchor == "top-left":
        ox, oy = 0, 0
    elif anchor == "top-center":
        ox, oy = bbox_w // 2, 0
    elif anchor == "top-right":
        ox, oy = bbox_w, 0
    elif anchor == "center":
        ox, oy = bbox_w // 2, bbox_h // 2
    elif anchor == "bottom-left":
        ox, oy = 0, bbox_h
    elif anchor == "bottom-center":
        ox, oy = bbox_w // 2, bbox_h
    else:  # bottom-right
        ox, oy = bbox_w, bbox_h
    return (int(round(x * frame_w - ox)), int(round(y * frame_h - oy)))


def text_bbox(text: str, font_size: int) -> tuple[int, int]:
    """Deterministic text bounds (w, h) for `text` at `font_size` (T048).

    Shared by the renderer (placement) and the GUI (preview chrome/hit-test)
    so the selection box hugs the rendered text (ADR-0006 §3).
    """
    from PIL import Image, ImageDraw

    draw = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
    font = _load_font(font_size)
    x0, y0, x1, y1 = draw.multiline_textbbox((0, 0), text, font=font)
    return int(x1 - x0), int(y1 - y0)


def text_rect(text: str, frame_size: tuple[int, int], font_size: int,
              *, position: str | None = "bottom-center",
              anchor: str = "center", x: float = 0.5,
              y: float = 0.5) -> tuple[int, int, int, int]:
    """Pixel rect `(x, y, w, h)` of the text bbox placed per ADR-0006.

    Single geometry source for the render path (`render_text_layer`) and the
    GUI chrome/hit-test (via `compositor`) — the selection box hugs the
    rendered text exactly (ADR-0009 / T069).
    """
    from PIL import Image, ImageDraw

    frame_w, frame_h = frame_size
    draw = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
    font = _load_font(font_size)
    bbox = draw.multiline_textbbox((0, 0), text, font=font)
    bbox_w, bbox_h = int(bbox[2] - bbox[0]), int(bbox[3] - bbox[1])
    if position is not None:
        px, py = _text_anchor(bbox_w, bbox_h, position, frame_w, frame_h)
    else:
        px, py = _text_anchor_free(bbox_w, bbox_h, anchor, x, y,
                                   frame_w, frame_h)
    return (px, py, bbox_w, bbox_h)


def render_text_layer(text: str, *, frame_size: tuple[int, int],
                      font_size: int = 48, color: str = "#FFFFFF",
                      position: str | None = "bottom-center",
                      anchor: str = "center", x: float = 0.5,
                      y: float = 0.5) -> "np.ndarray":
    """PIL → numpy RGBA layer (transparent background) with `text` drawn.

    Supports `\n` for multi-line text. With `position` (legacy preset) the
    bbox is anchored with the preset margin; with `position=None`
    (ADR-0006 §3, T048) the box's `anchor` point sits exactly at normalized
    (x, y). Returns a full-frame RGBA layer ready for alpha compositing.
    """
    import numpy as np
    from PIL import Image, ImageDraw

    frame_w, frame_h = frame_size
    layer = np.zeros((frame_h, frame_w, 4), dtype=np.uint8)
    img = Image.fromarray(layer, "RGBA")
    draw = ImageDraw.Draw(img)
    font = _load_font(font_size)
    px, py, _, _ = text_rect(text, frame_size, font_size,
                            position=position, anchor=anchor, x=x, y=y)
    draw.multiline_text((px, py), text, font=font, fill=_parse_color(color) + (255,))
    return np.asarray(img)


def composite_text_layer(frame, layer_rgba) -> "np.ndarray":
    """Alpha-composite a full-frame RGBA `layer` over a BGR `frame`."""
    import numpy as np

    a = layer_rgba[..., 3:4].astype(np.float32) / 255.0
    fg = layer_rgba[..., :3][..., ::-1].astype(np.float32)   # RGBA → BGR
    return (fg * a + frame.astype(np.float32) * (1.0 - a)).astype(np.uint8)


# --------------------------------------------------------------------------- #
# Images (T016)
# --------------------------------------------------------------------------- #
def image_visible(overlay, time_sec: float) -> bool:
    """Timing window: `start_sec`/`end_sec` (None = whole video)."""
    if overlay.start_sec is not None and time_sec < overlay.start_sec:
        return False
    if overlay.end_sec is not None and time_sec >= overlay.end_sec:
        return False
    return True


def _load_png_rgba(path: str) -> "np.ndarray":
    """Decode an alpha PNG once and cache it (bounded) — reused per frame."""
    import numpy as np
    from PIL import Image

    cached = _PNG_CACHE.get(path)
    if cached is not None:
        return cached
    arr = np.asarray(Image.open(path).convert("RGBA"))
    if len(_PNG_CACHE) >= MAX_CACHE_ENTRIES:
        _PNG_CACHE.clear()
    _PNG_CACHE[path] = arr
    return arr


def image_rect(overlay, frame_size: tuple[int, int]) -> "tuple[int, int, int, int] | None":
    """Pixel rect `(x, y, w, h)` of `overlay` on a frame of `frame_size` (w, h).

    This is the single geometry source for BOTH the render path (via
    `_composite_image`) and the GUI chrome/hit-test (via `compositor`),
    so the selection box hugs the rendered overlay exactly (ADR-0009 / T069).
    """
    import numpy as np  # noqa: F401  (kept lazy to match module import rule)

    w, h = frame_size
    pw = int(round(overlay.width * w))
    if pw < 1:
        return None
    png = _load_png_rgba(overlay.path)
    png_h, png_w = png.shape[:2]
    ph = max(1, int(round(pw * png_h / png_w)))            # aspect kept
    if overlay.legacy_anchor is not None:
        # Resolve migrated anchors only after both PNG and frame aspects are
        # known; a square guess at load time clips center/bottom logos.
        nx, ny = anchor_to_rect(
            overlay.legacy_anchor, pw / w, height=ph / h)
        px, py = int(round(nx * w)), int(round(ny * h))
    else:
        px = int(round(overlay.x * w))
        py = int(round(overlay.y * h))
    return (px, py, pw, ph)


def _composite_image(frame_bgr, overlay) -> "np.ndarray":
    """Alpha-composite one overlay onto `frame_bgr` at its pixel rect."""
    import numpy as np
    from PIL import Image

    h, w = frame_bgr.shape[:2]
    rect = image_rect(overlay, (w, h))
    if rect is None:
        return frame_bgr
    px, py, pw, ph = rect

    x0, y0 = max(px, 0), max(py, 0)
    x1, y1 = min(px + pw, w), min(py + ph, h)
    if x1 <= x0 or y1 <= y0:
        return frame_bgr                                   # fully off-frame

    png = _load_png_rgba(overlay.path)
    resized = np.asarray(Image.fromarray(png).resize((pw, ph), Image.LANCZOS))
    region = resized[y0 - py:y1 - py, x0 - px:x1 - px]
    a = (region[..., 3:4].astype(np.float32) / 255.0) * float(overlay.opacity)
    fg = region[..., :3][..., ::-1].astype(np.float32)     # RGBA → BGR
    bg = frame_bgr[y0:y1, x0:x1].astype(np.float32)
    frame_bgr[y0:y1, x0:x1] = (fg * a + bg * (1.0 - a)).astype(np.uint8)
    return frame_bgr


def render_image_overlays(frame, images, time_sec: float) -> "np.ndarray":
    """Composite all overlays (z_order, higher on top) over a BGR frame.

    Returns a new frame; the input is never mutated. Overlays outside their
    timing window are skipped (SC-E26 window semantics).
    """
    out = frame.copy()
    for overlay in sorted(images, key=lambda o: o.z_order):
        if not image_visible(overlay, time_sec):
            continue
        out = _composite_image(out, overlay)
    return out


# --------------------------------------------------------------------------- #
# Combined frame operation (shared wiring lands with Director in T033)
# --------------------------------------------------------------------------- #
def render_overlay_frame(frame, project: Project, time_sec: float,
                         *, total_sec: float | None = None,
                         font_scale: float = 1.0) -> "np.ndarray":
    """Compose text + image overlays onto `frame` (BGR uint8).

    Delegates to :func:`videoomatic.compositor.compose_overlays` — the shared
    multilayer path that `Director.preview_frame` and the render loop use
    (ADR-0006 §3 / T069). `font_scale` (T050) scales the text font by the
    preview-resolution factor, so a preview composed on a small canvas stays
    WYSIWYG with the full-res render (normalized image rects need no scaling).
    """
    from .compositor import compose_overlays

    return compose_overlays(frame, project, time_sec, total_sec=total_sec,
                           font_scale=font_scale)
