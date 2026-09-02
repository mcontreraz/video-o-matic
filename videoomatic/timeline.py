"""ADR-0009 temporal contract (T067): stable-ID timeline model.

A `Timeline` carries the *editable intent* of a project — typed overlay items
(text / image / video-CTA) and per-boundary `TransitionCue`s — each with a
stable id, a temporal `TimelineSpan` and a z-order. `Project` persists this
intent; `Director` keeps deriving the authoritative `MixPlan` from it.

The migration helpers convert the legacy `OverlayConfig` + `TransitionConfig`
into a `Timeline` and back. Both directions preserve the rendered output
exactly: overlays keep their normalized rects and timing, and the transition
default still comes from `TransitionConfig` (a cue is `auto` unless a later
task promotes it to `manual`). No GUI or chroma wiring lives here (T068+).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Sequence, Union

from .models import (
    ImageOverlay,
    OverlayConfig,
    Project,
    TransitionConfig,
    ValidationError,
    TEXT_POSITIONS,
    TRANSITION_KINDS,
)

OverlayItem = Union["TextTimelineItem", "ImageTimelineItem", "VideoTimelineItem"]


@dataclass(frozen=True)
class TimelineSpan:
    """A temporal window with a stable id and stacking order."""

    id: str
    start_sec: float
    end_sec: float
    z_order: int = 0

    def validate(self) -> None:
        if not self.id:
            raise ValidationError("TimelineSpan.id must not be empty")
        for name, value in (("start_sec", self.start_sec),
                            ("end_sec", self.end_sec)):
            if not isinstance(value, (int, float)) or not math.isfinite(value) \
                    or value < 0:
                raise ValidationError(
                    f"TimelineSpan.{name} must be a finite, non-negative "
                    f"number, got {value!r}")
        if self.end_sec < self.start_sec:
            raise ValidationError(
                f"TimelineSpan end before start ({self.start_sec} > {self.end_sec})")
        if isinstance(self.z_order, bool) or not isinstance(self.z_order, int):
            raise ValidationError(
                f"TimelineSpan.z_order must be an integer, got {self.z_order!r}")


@dataclass(frozen=True)
class TextTimelineItem(TimelineSpan):
    """A text overlay item (ADR-0006 §3 free placement)."""

    text: str = ""
    text_anchor: str = "center"
    text_x: float = 0.5
    text_y: float = 0.5
    text_font_size: int = 48
    text_color: str = "#FFFFFF"
    text_duration_sec: float | None = None

    def validate(self) -> None:
        super().validate()
        if self.text_anchor not in TEXT_POSITIONS:
            raise ValidationError(
                f"invalid text_anchor {self.text_anchor!r}; "
                f"expected one of {TEXT_POSITIONS}")
        if not (0.0 <= self.text_x <= 1.0) or not (0.0 <= self.text_y <= 1.0):
            raise ValidationError("text_x/text_y must be normalized to 0..1")
        if self.text_font_size <= 0:
            raise ValidationError("text_font_size must be > 0")
        if self.text_duration_sec is not None and (
                not math.isfinite(self.text_duration_sec)
                or self.text_duration_sec < 0):
            raise ValidationError(
                f"text_duration_sec must be finite >= 0, got {self.text_duration_sec!r}")


@dataclass(frozen=True)
class ImageTimelineItem(TimelineSpan):
    """A floating alpha-PNG overlay item (ADR-0006)."""

    path: str = ""
    x: float = 0.0
    y: float = 0.0
    width: float = 0.2
    opacity: float = 1.0
    legacy_anchor: str | None = None
    # Legacy `ImageOverlay` with start_sec=None is ALWAYS visible (any
    # project duration). The flag preserves that semantics through the
    # timeline roundtrip; any edit (move/trim) makes the window explicit.
    unbounded: bool = False

    def validate(self) -> None:
        super().validate()
        if not isinstance(self.unbounded, bool):
            raise ValidationError(
                f"ImageTimelineItem.unbounded must be a bool, "
                f"got {self.unbounded!r}")
        # Delegate to the proven ImageOverlay contract so geometry rules stay
        # identical (WYSIWYG, SC-E25).
        ImageOverlay(
            path=self.path, x=self.x, y=self.y, width=self.width,
            opacity=self.opacity, start_sec=self.start_sec, end_sec=self.end_sec,
            z_order=self.z_order, legacy_anchor=self.legacy_anchor,
        ).validate()


@dataclass(frozen=True)
class VideoTimelineItem(TimelineSpan):
    """A CTA video overlay (ADR-0009 §5); chroma is configured but applied in T073.

    First version is muted, play-once and may produce alpha by chroma keying.
    No musical-source chroma, tracking, corner-pinning, loop or overlay audio.
    """

    path: str = ""
    x: float = 0.0                      # normalized on-screen rect (ADR-0009 §5)
    y: float = 0.0
    width: float = 0.5
    opacity: float = 1.0
    source_start_sec: float = 0.0       # playhead into the source clip
    chroma_color: tuple[int, int, int] = (0, 0, 0)
    chroma_tolerance: float = 0.10
    softness: float = 0.0
    spill_suppression: float = 0.0
    muted: bool = True
    play_once: bool = True

    def validate(self) -> None:
        super().validate()
        if not self.path.strip():
            raise ValidationError("VideoTimelineItem.path must not be empty")
        for name, value in (("x", self.x), ("y", self.y)):
            if not math.isfinite(value) or not (0.0 <= value <= 1.0):
                raise ValidationError(
                    f"VideoTimelineItem.{name} must be normalized 0..1, "
                    f"got {value!r}")
        if not math.isfinite(self.width) or not (0.0 < self.width <= 1.0):
            raise ValidationError(
                f"VideoTimelineItem.width must be a normalized rect in (0, 1], "
                f"got {self.width!r}")
        if not math.isfinite(self.opacity) or not (0.0 <= self.opacity <= 1.0):
            raise ValidationError(
                f"VideoTimelineItem.opacity must be within [0,1], got "
                f"{self.opacity!r}")
        if not math.isfinite(self.source_start_sec) \
                or self.source_start_sec < 0:
            raise ValidationError(
                f"VideoTimelineItem.source_start_sec must be finite >= 0, "
                f"got {self.source_start_sec!r}")
        if not (isinstance(self.chroma_color, (tuple, list))
                and len(self.chroma_color) == 3
                and all(isinstance(c, int) and 0 <= c <= 255
                        for c in self.chroma_color)):
            raise ValidationError(
                f"chroma_color must be an (R,G,B) int triple 0..255, "
                f"got {self.chroma_color!r}")
        for name, value in (("chroma_tolerance", self.chroma_tolerance),
                            ("softness", self.softness),
                            ("spill_suppression", self.spill_suppression)):
            if not math.isfinite(value) or not (0.0 <= value <= 1.0):
                raise ValidationError(
                    f"VideoTimelineItem.{name} must be within [0,1], got {value!r}")


@dataclass(frozen=True)
class TransitionCue:
    """A per-boundary transition override derived from / replacing the default."""

    id: str
    boundary_index: int        # between sources[boundary_index] and +1
    kind: str
    overlap_sec: float
    source: str = "auto"       # auto (from TransitionConfig) | manual

    def validate(self) -> None:
        if self.source not in ("auto", "manual"):
            raise ValidationError(
                f"TransitionCue.source must be 'auto' or 'manual', "
                f"got {self.source!r}")
        if self.kind not in TRANSITION_KINDS:
            raise ValidationError(
                f"invalid transition kind {self.kind!r}; "
                f"expected one of {TRANSITION_KINDS}")
        if not math.isfinite(self.overlap_sec) or self.overlap_sec < 0:
            raise ValidationError(
                f"overlap_sec must be finite >= 0, got {self.overlap_sec!r}")
        if not isinstance(self.boundary_index, int) or self.boundary_index < 0:
            raise ValidationError(
                f"boundary_index must be a non-negative int, "
                f"got {self.boundary_index!r}")


@dataclass(frozen=True)
class Timeline:
    """Editable intent layer: overlay items + per-boundary transition cues."""

    items: tuple[OverlayItem, ...] = ()
    transitions: tuple[TransitionCue, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", tuple(self.items))
        object.__setattr__(self, "transitions", tuple(self.transitions))

    def validate(self) -> None:
        seen: set[str] = set()
        for item in self.items:
            item.validate()
            if item.id in seen:
                raise ValidationError(
                    f"duplicate timeline item id {item.id!r}")
            seen.add(item.id)
        # Exactly one cue per boundary: a manual edit must replace — not stack
        # with — the auto cue, otherwise resolution can't pick a winner
        # deterministically (T067 review P1).
        by_boundary: dict[int, int] = {}
        for cue in self.transitions:
            cue.validate()
            by_boundary[cue.boundary_index] = \
                by_boundary.get(cue.boundary_index, 0) + 1
        for boundary_index, count in by_boundary.items():
            if count > 1:
                raise ValidationError(
                    f"only one TransitionCue allowed per boundary, got "
                    f"{count} at boundary_index {boundary_index}")

    # --- migration ------------------------------------------------------- #
    def to_dict(self) -> dict:
        return {
            "items": [_item_to_dict(it) for it in self.items],
            "transitions": [{
                "id": c.id,
                "boundary_index": c.boundary_index,
                "kind": c.kind,
                "overlap_sec": c.overlap_sec,
                "source": c.source,
            } for c in self.transitions],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Timeline":
        items = tuple(_item_from_dict(d) for d in data.get("items", ()))
        transitions = tuple(
            TransitionCue(
                id=str(c["id"]),
                boundary_index=int(c["boundary_index"]),
                kind=str(c["kind"]),
                overlap_sec=float(c["overlap_sec"]),
                source=str(c.get("source", "auto")),
            )
            for c in data.get("transitions", ()))
        return cls(items=items, transitions=transitions)


# --------------------------------------------------------------------------- #
# Migration: legacy OverlayConfig/TransitionConfig <-> Timeline
# --------------------------------------------------------------------------- #
def timeline_from_project(project: Project) -> Timeline:
    """Derive the editable Timeline from a legacy project (all cues `auto`)."""
    items: list[OverlayItem] = []
    ov = project.overlays
    total = project.total_duration_sec()
    if ov.text:
        items.append(TextTimelineItem(
            id="text-0",
            z_order=1000,          # legacy text stacked above images (parity)
            start_sec=0.0,
            end_sec=ov.text_duration_sec if ov.text_duration_sec is not None
            else total,
            text=ov.text,
            text_anchor=ov.text_anchor,
            text_x=ov.text_x,
            text_y=ov.text_y,
            text_font_size=ov.text_font_size,
            text_color=ov.text_color,
            text_duration_sec=ov.text_duration_sec,
        ))
    for i, img in enumerate(ov.images):
        items.append(ImageTimelineItem(
            id=f"image-{i}",
            start_sec=img.start_sec if img.start_sec is not None else 0.0,
            end_sec=img.end_sec if img.end_sec is not None else total,
            path=img.path,
            x=img.x,
            y=img.y,
            width=img.width,
            opacity=img.opacity,
            z_order=img.z_order,
            legacy_anchor=img.legacy_anchor,
            unbounded=img.start_sec is None and img.end_sec is None,
        ))
    transitions = tuple(
        TransitionCue(
            id=f"transition-{i}",
            boundary_index=i,
            kind=project.transition.kind,
            overlap_sec=project.transition.duration_sec,
        )
        for i in range(max(0, len(project.sources) - 1)))
    return Timeline(items=tuple(items), transitions=transitions)


def overlay_config_from_timeline(timeline: Timeline) -> OverlayConfig:
    """Rebuild a legacy `OverlayConfig` from timeline items (output-preserving)."""
    text = None
    text_anchor = "center"
    text_x = text_y = 0.5
    text_font_size = 48
    text_color = "#FFFFFF"
    text_duration_sec = None
    images: list[ImageOverlay] = []
    for it in timeline.items:
        if isinstance(it, TextTimelineItem):
            text = it.text
            text_anchor = it.text_anchor
            text_x = it.text_x
            text_y = it.text_y
            text_font_size = it.text_font_size
            text_color = it.text_color
            text_duration_sec = it.text_duration_sec
        elif isinstance(it, ImageTimelineItem):
            images.append(ImageOverlay(
                path=it.path,
                x=it.x,
                y=it.y,
                width=it.width,
                opacity=it.opacity,
                start_sec=None if it.unbounded else it.start_sec,
                end_sec=None if it.unbounded else it.end_sec,
                z_order=it.z_order,
                legacy_anchor=it.legacy_anchor,
            ))
        # VideoTimelineItem has no legacy OverlayConfig equivalent yet (T073).
    return OverlayConfig(
        text=text,
        text_position=None,           # canonical free placement -> matches render
        text_anchor=text_anchor,
        text_x=text_x,
        text_y=text_y,
        text_font_size=text_font_size,
        text_color=text_color,
        text_duration_sec=text_duration_sec,
        images=tuple(images),
    )


def transition_for_boundary(timeline: Timeline, index: int,
                            default: TransitionConfig) -> tuple[str, float]:
    """Resolve (kind, overlap_sec) for boundary `index`.

    A `manual` cue wins explicitly (the user's edit must not be discarded by an
    auto cue on the same boundary); otherwise the `TransitionConfig` default or
    the first matching auto cue applies. The overlap is a single window consumed
    once by visual/audio/total duration.
    """
    chosen: TransitionCue | None = None
    for cue in timeline.transitions:
        if cue.boundary_index != index:
            continue
        if cue.source == "manual":
            chosen = cue
            break
        if chosen is None:
            chosen = cue
    if chosen is None:
        return default.kind, default.duration_sec
    return chosen.kind, chosen.overlap_sec


# --------------------------------------------------------------------------- #
# Pure mutations (T070, FR-E36): the GUI applies these; widgets never mutate.
# --------------------------------------------------------------------------- #
def new_item_id(timeline: Timeline, prefix: str) -> str:
    """Smallest unused stable id ``{prefix}-{n}`` (n from 0)."""
    used = {it.id for it in timeline.items}
    n = 0
    while f"{prefix}-{n}" in used:
        n += 1
    return f"{prefix}-{n}"


def add_item(timeline: Timeline, item: OverlayItem) -> Timeline:
    """Append an overlay item (its id must be unique — see `new_item_id`)."""
    out = Timeline(items=(*timeline.items, item),
                   transitions=timeline.transitions)
    out.validate()
    return out


def remove_item(timeline: Timeline, item_id: str) -> Timeline:
    """Drop the item with `item_id`; unknown ids are a no-op."""
    return Timeline(items=tuple(it for it in timeline.items
                                if it.id != item_id),
                    transitions=timeline.transitions)


def move_item(timeline: Timeline, item_id: str, new_start_sec: float,
              *, clamp_min: float = 0.0) -> Timeline:
    """Body drag (FR-E32): move the item start, preserving its duration.

    This is trim/visibility — never time stretching. The new start is
    clamped to `clamp_min`; the window keeps `end - start` exactly.
    """
    found = False
    new_items: list[OverlayItem] = []
    for it in timeline.items:
        if it.id == item_id:
            found = True
            duration = it.end_sec - it.start_sec
            start = max(clamp_min, float(new_start_sec))
            kwargs = {"start_sec": start, "end_sec": start + duration}
            if isinstance(it, ImageTimelineItem):
                kwargs["unbounded"] = False
            it = replace(it, **kwargs)
        new_items.append(it)
    if not found:
        raise ValidationError(f"unknown timeline item id {item_id!r}")
    out = Timeline(items=tuple(new_items), transitions=timeline.transitions)
    out.validate()
    return out


def trim_item(timeline: Timeline, item_id: str, *,
              start_sec: float | None = None,
              end_sec: float | None = None,
              minimum_sec: float = 0.0) -> Timeline:
    """Edge handles (FR-E32): move one window edge, never both (no stretch).

    `start_sec`/`end_sec` move their own edge only; the untouched edge keeps
    its value. `minimum_sec` bounds the resulting duration from below.
    """
    found = False
    new_items: list[OverlayItem] = []
    for it in timeline.items:
        if it.id == item_id:
            found = True
            s = float(start_sec) if start_sec is not None else it.start_sec
            e = float(end_sec) if end_sec is not None else it.end_sec
            if start_sec is not None and e - s < minimum_sec:
                s = e - minimum_sec
            if end_sec is not None and e - s < minimum_sec:
                e = s + minimum_sec
            kwargs = {"start_sec": s, "end_sec": e}
            if isinstance(it, ImageTimelineItem):
                kwargs["unbounded"] = False
            it = replace(it, **kwargs)
        new_items.append(it)
    if not found:
        raise ValidationError(f"unknown timeline item id {item_id!r}")
    out = Timeline(items=tuple(new_items), transitions=timeline.transitions)
    out.validate()
    return out


def update_item(timeline: Timeline, item_id: str, **fields) -> Timeline:
    """Replace fields of one item (geometry/chroma edits, T073).

    Any field edit makes an unbounded image window explicit; the updated
    timeline is validated (rect/chroma contracts live on the item types).
    """
    found = False
    new_items: list[OverlayItem] = []
    for it in timeline.items:
        if it.id == item_id:
            found = True
            if (isinstance(it, ImageTimelineItem) and "unbounded" not in fields
                    and it.unbounded):
                fields["unbounded"] = False
            it = replace(it, **fields)
        new_items.append(it)
    if not found:
        raise ValidationError(f"unknown timeline item id {item_id!r}")
    out = Timeline(items=tuple(new_items), transitions=timeline.transitions)
    out.validate()
    return out


def set_item_z_order(timeline: Timeline, item_id: str, z_order: int) -> Timeline:
    """Restack one overlay item (global z-order, T067 review)."""
    found = False
    new_items: list[OverlayItem] = []
    for it in timeline.items:
        if it.id == item_id:
            found = True
            it = replace(it, z_order=z_order)
        new_items.append(it)
    if not found:
        raise ValidationError(f"unknown timeline item id {item_id!r}")
    out = Timeline(items=tuple(new_items), transitions=timeline.transitions)
    out.validate()
    return out


def transition_cue_for(timeline: Timeline, index: int) -> TransitionCue | None:
    """The (single) cue at boundary `index`, or None."""
    for cue in timeline.transitions:
        if cue.boundary_index == index:
            return cue
    return None


def upsert_transition_cue(timeline: Timeline, cue: TransitionCue) -> Timeline:
    """Replace the cue at `cue.boundary_index` (one per boundary, FR-E33).

    A manual edit replaces — never stacks with — the auto cue so boundary
    resolution stays deterministic (T067 review P1).
    """
    transitions = tuple(c for c in timeline.transitions
                        if c.boundary_index != cue.boundary_index) + (cue,)
    out = Timeline(items=timeline.items, transitions=transitions)
    out.validate()
    return out


def resolve_boundary_overlaps(timeline: Timeline, n_sources: int,
                              default: TransitionConfig
                              ) -> tuple[tuple[str, float], ...]:
    """Per-boundary (kind, overlap_sec) for a Phase J plan (FR-E33/E34).

    Manual cues win over auto cues; a missing boundary inherits the
    `TransitionConfig` default. `kind == "cut"` yields overlap 0 — a cut can
    never create a shared window.
    """
    out: list[tuple[str, float]] = []
    for i in range(max(0, n_sources - 1)):
        kind, overlap = transition_for_boundary(timeline, i, default)
        if kind == "cut":
            overlap = 0.0
        out.append((kind, round(float(overlap), 4)))
    return tuple(out)


def validate_boundary_overlap(kind: str, overlap_sec: float,
                              dur_prev: float, dur_next: float) -> None:
    """An overlap window must fit inside BOTH clips (FR-E34).

    The GUI limits a new overlap to `min(duration) − 1 frame`; validation
    rejects any overlap >= the shorter clip. `kind == "cut"` forces 0.
    """
    if kind == "cut":
        if overlap_sec > 0:
            raise ValidationError(
                f"a cut boundary cannot overlap (got {overlap_sec}s)")
        return
    if not math.isfinite(overlap_sec) or overlap_sec < 0:
        raise ValidationError(
            f"overlap_sec must be finite >= 0, got {overlap_sec!r}")
    shortest = min(dur_prev, dur_next)
    if overlap_sec >= shortest:
        raise ValidationError(
            f"overlap {overlap_sec}s does not fit the shorter clip "
            f"({shortest}s) — the window must be inside both clips")


# --------------------------------------------------------------------------- #
# (de)serialization of individual items
# --------------------------------------------------------------------------- #
def _item_to_dict(it: OverlayItem) -> dict:
    base = {
        "type": _type_name(it),
        "id": it.id,
        "start_sec": it.start_sec,
        "end_sec": it.end_sec,
        "z_order": it.z_order,
    }
    if isinstance(it, TextTimelineItem):
        base.update({
            "text": it.text, "text_anchor": it.text_anchor,
            "text_x": it.text_x, "text_y": it.text_y,
            "text_font_size": it.text_font_size, "text_color": it.text_color,
            "text_duration_sec": it.text_duration_sec,
        })
    elif isinstance(it, ImageTimelineItem):
        base.update({
            "path": it.path, "x": it.x, "y": it.y, "width": it.width,
            "opacity": it.opacity, "legacy_anchor": it.legacy_anchor,
            "unbounded": it.unbounded,
        })
    elif isinstance(it, VideoTimelineItem):
        base.update({
            "path": it.path, "x": it.x, "y": it.y, "width": it.width,
            "opacity": it.opacity, "source_start_sec": it.source_start_sec,
            "chroma_color": list(it.chroma_color),
            "chroma_tolerance": it.chroma_tolerance, "softness": it.softness,
            "spill_suppression": it.spill_suppression, "muted": it.muted,
            "play_once": it.play_once,
        })
    return base


def _item_from_dict(d: dict) -> OverlayItem:
    kind = d["type"]
    sid = str(d["id"])
    start = float(d["start_sec"])
    end = float(d["end_sec"])
    z = int(d.get("z_order", 0))
    if kind == "text":
        return TextTimelineItem(
            id=sid, start_sec=start, end_sec=end, z_order=z,
            text=d.get("text", ""), text_anchor=d.get("text_anchor", "center"),
            text_x=float(d.get("text_x", 0.5)),
            text_y=float(d.get("text_y", 0.5)),
            text_font_size=int(d.get("text_font_size", 48)),
            text_color=d.get("text_color", "#FFFFFF"),
            text_duration_sec=d.get("text_duration_sec"),
        )
    if kind == "image":
        return ImageTimelineItem(
            id=sid, start_sec=start, end_sec=end, z_order=z,
            path=d.get("path", ""), x=float(d.get("x", 0.0)),
            y=float(d.get("y", 0.0)), width=float(d.get("width", 0.2)),
            opacity=float(d.get("opacity", 1.0)),
            legacy_anchor=d.get("legacy_anchor"),
            unbounded=bool(d.get("unbounded", False)),
        )
    if kind == "video":
        return VideoTimelineItem(
            id=sid, start_sec=start, end_sec=end, z_order=z,
            path=d.get("path", ""),
            x=float(d.get("x", 0.0)), y=float(d.get("y", 0.0)),
            width=float(d.get("width", 0.5)),
            opacity=float(d.get("opacity", 1.0)),
            source_start_sec=float(d.get("source_start_sec", 0.0)),
            chroma_color=tuple(int(c) for c in d.get("chroma_color", (0, 0, 0))),
            chroma_tolerance=float(d.get("chroma_tolerance", 0.10)),
            softness=float(d.get("softness", 0.0)),
            spill_suppression=float(d.get("spill_suppression", 0.0)),
            muted=bool(d.get("muted", True)),
            play_once=bool(d.get("play_once", True)),
        )
    raise ValidationError(f"unknown timeline item type {kind!r}")


def _type_name(it: OverlayItem) -> str:
    if isinstance(it, TextTimelineItem):
        return "text"
    if isinstance(it, ImageTimelineItem):
        return "image"
    return "video"
