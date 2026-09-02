"""Versioned atomic JSON persistence (chroma-tv Pattern B).

Every write goes to a sibling temp file, fsyncs, then atomically renames into
place — an interrupted write can never truncate a valid store. Projects carry
a schema `version`; loading tolerates missing optional fields (migration hook).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .geometry import anchor_to_rect, rect_to_anchor
from .models import (
    LOGO_WIDTH_NORM,
    SCHEMA_VERSION,
    MigrationError,
    AudioAnalysis,
    BeatInfo,
    ClipAnalysis,
    ClipConfig,
    ClipRegion,
    ExportProfile,
    ImageOverlay,
    KeyEstimate,
    OverlayConfig,
    Project,
    SelectedClipRange,
    TransitionConfig,
    TransitionPlan,
    VoiceOverConfig,
)

JSON = dict[str, Any]


def atomic_write(path: str | Path, data: JSON, indent: int = 2) -> None:
    """Write `data` to `path` atomically (temp → fsync → rename)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=indent, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)


def read_json(path: str | Path, default: JSON | None = None) -> JSON | None:
    """Read a JSON file; return `default` when missing or corrupt."""
    p = Path(path)
    if not p.is_file():
        return default
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


# --------------------------------------------------------------------------- #
# Project serialization
# --------------------------------------------------------------------------- #

def image_overlay_to_dict(overlay: ImageOverlay) -> JSON:
    return {
        "path": overlay.path,
        "x": overlay.x,
        "y": overlay.y,
        "width": overlay.width,
        "opacity": overlay.opacity,
        "start_sec": overlay.start_sec,
        "end_sec": overlay.end_sec,
        "z_order": overlay.z_order,
        "legacy_anchor": overlay.legacy_anchor,
    }


def image_overlay_from_dict(data: JSON) -> ImageOverlay:
    return ImageOverlay(
        path=str(data["path"]),
        x=float(data.get("x", 0.0)),
        y=float(data.get("y", 0.0)),
        width=float(data.get("width", LOGO_WIDTH_NORM)),
        opacity=float(data.get("opacity", 1.0)),
        start_sec=_optional_float(data.get("start_sec")),
        end_sec=_optional_float(data.get("end_sec")),
        z_order=int(data.get("z_order", 0)),
        legacy_anchor=data.get("legacy_anchor"),
    )


def _optional_float(value: Any) -> float | None:
    return None if value is None else float(value)


def logo_rect_from_legacy(path: str, position: str, scale: float) -> ImageOverlay:
    """ADR-0006 §2: synthesize `images[0]` from the legacy `logo_*` fields.

    Width = `LOGO_WIDTH_NORM × scale` (clamped to (0, 1]); the rect is placed
    at the anchor assuming a square aspect (the PNG aspect is unknown at load
    time — at render the actual height follows the same (x, y) origin).
    """
    width = min(max(LOGO_WIDTH_NORM * scale, 1e-3), 1.0)
    x, y = anchor_to_rect(position, width)
    return ImageOverlay(path=path, x=round(x, 6), y=round(y, 6),
                        width=round(width, 6), legacy_anchor=position)


def legacy_fields_from_image(overlay: ImageOverlay) -> tuple[str | None, str, float]:
    """Save-side rewrite: `logo_*` mirror `images[0]` for old consumers."""
    scale = overlay.width / LOGO_WIDTH_NORM if overlay.width else 1.0
    return (overlay.path,
            overlay.legacy_anchor or rect_to_anchor(
                overlay.x, overlay.y, overlay.width),
            round(max(scale, 1e-3), 6))


def project_to_dict(project: Project) -> JSON:
    return {
        "name": project.name,
        "sources": [
            {
                "source_path": c.source_path,
                "duration_sec": c.duration_sec,
                "start_offset_sec": c.start_offset_sec,
                "mute_source": c.mute_source,
                "selection_mode": c.selection_mode,
            }
            for c in project.sources
        ],
        "transition": {
            "kind": project.transition.kind,
            "duration_sec": project.transition.duration_sec,
            "wipe_direction": getattr(project.transition, "wipe_direction",
                                      "left-right"),
        },
        "overlays": {
            "text": project.overlays.text,
            # ADR-0006 §3 (T048): saved projects are canonical free placement;
            # the legacy preset is migrated on load and never written back.
            "text_position": None,
            "text_anchor": project.overlays.text_anchor,
            "text_x": project.overlays.text_x,
            "text_y": project.overlays.text_y,
            "text_font_size": project.overlays.text_font_size,
            "text_color": project.overlays.text_color,
            "text_duration_sec": project.overlays.text_duration_sec,
            "images": [image_overlay_to_dict(o) for o in project.overlays.images],
            # ADR-0006 §2: legacy fields mirror images[0] for old consumers.
            **(_legacy_logo_fields(project.overlays)),
        },
        "voice_over": {
            "intro_path": project.voice_over.intro_path,
            "outro_path": project.voice_over.outro_path,
            "duck_source_db": project.voice_over.duck_source_db,
            "fade_in_ms": project.voice_over.fade_in_ms,
            "fade_out_ms": project.voice_over.fade_out_ms,
        },
        "output_dir": project.output_dir,
        "sync_to_bpm": project.sync_to_bpm,
        "fade_in_sec": project.fade_in_sec,
        "fade_out_sec": project.fade_out_sec,
        "version": project.version,
        **(_timeline_to_dict(project.timeline)),
    }


def _legacy_logo_fields(overlays: OverlayConfig) -> dict[str, Any]:
    """logo_* mirror images[0]; an empty canonical list means no legacy logo."""
    if overlays.images:
        path, position, scale = legacy_fields_from_image(overlays.images[0])
        return {"logo_path": path, "logo_position": position, "logo_scale": scale}
    return {"logo_path": None, "logo_position": "top-right", "logo_scale": 1.0}


def project_from_dict(data: JSON) -> Project:
    """Build a Project tolerantly: missing optional fields fall back to defaults.

    Schema migration (PR #1): the declared `version` decides how a missing
    `selection_mode` is interpreted — legacy (< SCHEMA_VERSION) loads as
    "fixed" (exact offsets preserved); current schema defaults to "auto".
    An explicit `selection_mode` always wins over the migration default.
    """
    declared_version = int(data.get("version", 1))  # missing version = legacy v1
    if data.get("background_music"):
        # ADR-0008: BGM was removed from the schema. Migrate explicitly.
        raise MigrationError(
            "project uses legacy `background_music` (ADR-0008 removed it): "
            "ingest that media as a normal source track instead — it must "
            "never be reused as a separate BGM path")
    legacy = declared_version < SCHEMA_VERSION
    sources = tuple(
        ClipConfig(
            source_path=s["source_path"],
            duration_sec=float(s["duration_sec"]),
            start_offset_sec=float(s.get("start_offset_sec", 0.0)),
            mute_source=bool(s.get("mute_source", False)),
            selection_mode=str(s.get("selection_mode", "fixed" if legacy else "auto")),
        )
        for s in data.get("sources", [])
    )
    transition = TransitionConfig(
        kind=data.get("transition", {}).get("kind", "crossfade"),
        duration_sec=float(data.get("transition", {}).get("duration_sec", 0.5)),
        wipe_direction=data.get("transition", {}).get(
            "wipe_direction", "left-right"),
    )
    ov = data.get("overlays", {})
    logo_path = ov.get("logo_path")
    logo_position = str(ov.get("logo_position", "top-right"))
    logo_scale = float(ov.get("logo_scale", 1.0))
    raw_images = ov.get("images")
    # Once present, the canonical list is authoritative even when empty. This
    # prevents a deleted image from being resurrected by mirrored logo_* fields.
    if raw_images is not None:
        images = tuple(image_overlay_from_dict(o) for o in raw_images)
        if not images:
            logo_path = None
            logo_position = "top-right"
            logo_scale = 1.0
    elif logo_path:
        # ADR-0006 §2: legacy project → synthesize images[0] (SC-E26).
        images = (logo_rect_from_legacy(logo_path, logo_position, logo_scale),)
    else:
        images = ()
    # ADR-0006 §3 (T048): legacy `text_position` preset → canonical free
    # placement (anchor + normalized x/y) preserving the rendered output on
    # the 1920×1080 master.
    from .models import preset_text_placement

    legacy_position = ov.get("text_position")
    if legacy_position and "text_anchor" not in ov:
        anchor, tx, ty = preset_text_placement(str(legacy_position))
    else:
        anchor = str(ov.get("text_anchor", "center"))
        tx = float(ov.get("text_x", 0.5))
        ty = float(ov.get("text_y", 0.5))
    overlays = OverlayConfig(
        text=ov.get("text"),
        text_position=None,
        text_anchor=anchor,
        text_x=tx,
        text_y=ty,
        text_font_size=int(ov.get("text_font_size", 48)),
        text_color=ov.get("text_color", "#FFFFFF"),
        text_duration_sec=ov.get("text_duration_sec"),
        logo_path=logo_path,
        logo_position=logo_position,
        logo_scale=logo_scale,
        images=images,
    )
    vo = data.get("voice_over", {})
    voice_over = VoiceOverConfig(
        intro_path=vo.get("intro_path"),
        outro_path=vo.get("outro_path"),
        duck_source_db=float(vo.get("duck_source_db", -12.0)),
        fade_in_ms=int(vo.get("fade_in_ms", 200)),
        fade_out_ms=int(vo.get("fade_out_ms", 200)),
    )
    return Project(
        name=str(data.get("name", "")),
        sources=sources,
        transition=transition,
        overlays=overlays,
        voice_over=voice_over,
        output_dir=str(data.get("output_dir", "output")),
        sync_to_bpm=bool(data.get("sync_to_bpm", False)),
        fade_in_sec=float(data.get("fade_in_sec", 0.0)),
        fade_out_sec=float(data.get("fade_out_sec", 0.0)),
        version=declared_version,  # preserve declared version so migration is stable
        timeline=_timeline_from_dict(data.get("timeline")),
    )


def _timeline_to_dict(timeline: object | None) -> dict:
    """Serialize the ADR-0009 timeline only when present (T067)."""
    if timeline is None:
        return {}
    from .timeline import Timeline

    if not isinstance(timeline, Timeline):
        return {}
    return {"timeline": timeline.to_dict()}


def _timeline_from_dict(data: object | None):
    """Strict load for present timelines; tolerant only of true absence.

    Absence (``None`` — no timeline key, legacy project) → ``None`` so older
    saves still open. Any *present* value — including an empty ``{}`` (a valid
    but empty timeline) or a mistyped one (``[]``, ``"broken"``, ``42``) — is
    parsed and validated; corruption/mistyping surfaces instead of silently
    degrading to the legacy default and losing the user's intent (T067 review
    P2).
    """
    if data is None:
        return None
    from .timeline import Timeline, ValidationError

    # A present value that is not an object is corruption, not absence: surface
    # it (e.g. [], "broken", 42) rather than silently degrading to legacy/None.
    if not isinstance(data, dict):
        raise ValidationError(
            f"present timeline must be an object, got {type(data).__name__}")
    timeline = Timeline.from_dict(dict(data))
    timeline.validate()
    return timeline


def save_project(project: Project, path: str | Path) -> None:
    atomic_write(path, project_to_dict(project))


def load_project(path: str | Path) -> Project:
    data = read_json(path)
    if data is None:
        raise FileNotFoundError(f"project file missing or corrupt: {path}")
    return project_from_dict(data)


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #

DEFAULT_SETTINGS: JSON = {
    "version": SCHEMA_VERSION,
    "last_output_dir": "output",
    "last_profiles": ["youtube", "tiktok"],
}


def load_settings(path: str | Path) -> JSON:
    data = read_json(path, default={})
    merged = dict(DEFAULT_SETTINGS)
    merged.update(data or {})
    return merged


def save_settings(path: str | Path, settings: JSON) -> None:
    atomic_write(path, settings)


# --------------------------------------------------------------------------- #
# Export profiles
# --------------------------------------------------------------------------- #

def profile_to_dict(profile: ExportProfile) -> JSON:
    return {
        "name": profile.name,
        "width": profile.width,
        "height": profile.height,
        "fps": profile.fps,
        "codec": profile.codec,
        "bitrate": profile.bitrate,
        "audio_codec": profile.audio_codec,
        "audio_bitrate": profile.audio_bitrate,
        "reframing": profile.reframing,
    }


def profile_from_dict(data: JSON) -> ExportProfile:
    return ExportProfile(
        name=str(data["name"]),
        width=int(data["width"]),
        height=int(data["height"]),
        fps=int(data.get("fps", 30)),
        codec=str(data.get("codec", "h264_videotoolbox")),
        bitrate=str(data.get("bitrate", "12M")),
        audio_codec=str(data.get("audio_codec", "aac")),
        audio_bitrate=str(data.get("audio_bitrate", "192k")),
        reframing=str(data.get("reframing", "center-crop")),
    )


# --------------------------------------------------------------------------- #
# Clip analysis / selection (ADR-0004, T001)
# --------------------------------------------------------------------------- #

def clip_region_to_dict(region: ClipRegion) -> JSON:
    return {
        "start_sec": region.start_sec,
        "end_sec": region.end_sec,
        "visual_score": region.visual_score,
        "audio_score": region.audio_score,
        "stability_score": region.stability_score,
        "confidence": region.confidence,
        "reasons": list(region.reasons),
    }


def clip_region_from_dict(data: JSON) -> ClipRegion:
    return ClipRegion(
        start_sec=float(data["start_sec"]),
        end_sec=float(data["end_sec"]),
        visual_score=float(data.get("visual_score", 0.0)),
        audio_score=float(data.get("audio_score", 0.0)),
        stability_score=float(data.get("stability_score", 0.0)),
        confidence=float(data.get("confidence", 0.0)),
        reasons=tuple(data.get("reasons", ())),
    )


def clip_analysis_to_dict(analysis: ClipAnalysis) -> JSON:
    return {
        "source_fingerprint": analysis.source_fingerprint,
        "analyzer_version": analysis.analyzer_version,
        "duration_sec": analysis.duration_sec,
        "audible_start_sec": analysis.audible_start_sec,
        "audible_end_sec": analysis.audible_end_sec,
        "visual_start_sec": analysis.visual_start_sec,
        "visual_end_sec": analysis.visual_end_sec,
        "scene_boundaries_sec": list(analysis.scene_boundaries_sec),
        "motion_envelope": list(analysis.motion_envelope),
        "sharpness_envelope": list(analysis.sharpness_envelope),
        "luminance_envelope": list(analysis.luminance_envelope),
        "audio_energy_envelope": list(analysis.audio_energy_envelope),
        "regions": [clip_region_to_dict(r) for r in analysis.regions],
        "warnings": list(analysis.warnings),
        "sample_interval_sec": analysis.sample_interval_sec,
    }


def clip_analysis_from_dict(data: JSON) -> ClipAnalysis:
    return ClipAnalysis(
        source_fingerprint=str(data["source_fingerprint"]),
        analyzer_version=str(data.get("analyzer_version", "")),
        duration_sec=float(data.get("duration_sec", 0.0)),
        audible_start_sec=float(data.get("audible_start_sec", 0.0)),
        audible_end_sec=float(data.get("audible_end_sec", 0.0)),
        visual_start_sec=float(data.get("visual_start_sec", 0.0)),
        visual_end_sec=float(data.get("visual_end_sec", 0.0)),
        scene_boundaries_sec=tuple(float(x) for x in data.get("scene_boundaries_sec", ())),
        motion_envelope=tuple(float(x) for x in data.get("motion_envelope", ())),
        sharpness_envelope=tuple(float(x) for x in data.get("sharpness_envelope", ())),
        luminance_envelope=tuple(float(x) for x in data.get("luminance_envelope", ())),
        audio_energy_envelope=tuple(float(x) for x in data.get("audio_energy_envelope", ())),
        regions=tuple(clip_region_from_dict(r) for r in data.get("regions", ())),
        warnings=tuple(data.get("warnings", ())),
        sample_interval_sec=float(data.get("sample_interval_sec", 0.25)),
    )


def selected_clip_range_to_dict(range_: SelectedClipRange) -> JSON:
    return {
        "clip_index": range_.clip_index,
        "start_sec": range_.start_sec,
        "duration_sec": range_.duration_sec,
        "automatic": range_.automatic,
        "candidate_index": range_.candidate_index,
        "score": range_.score,
        "reasons": list(range_.reasons),
    }


def selected_clip_range_from_dict(data: JSON) -> SelectedClipRange:
    return SelectedClipRange(
        clip_index=int(data["clip_index"]),
        start_sec=float(data["start_sec"]),
        duration_sec=float(data["duration_sec"]),
        automatic=bool(data.get("automatic", False)),
        candidate_index=int(data.get("candidate_index", 0)),
        score=float(data.get("score", 0.0)),
        reasons=tuple(data.get("reasons", ())),
    )


# --------------------------------------------------------------------------- #
# Phase E — audio analysis + transition/mix plans (T018/T022)
# --------------------------------------------------------------------------- #
def key_estimate_to_dict(key: KeyEstimate) -> JSON:
    return {"tonic": key.tonic, "mode": key.mode, "confidence": key.confidence}


def key_estimate_from_dict(data: JSON) -> KeyEstimate:
    return KeyEstimate(tonic=data.get("tonic"),
                       mode=data.get("mode"),
                       confidence=float(data.get("confidence", 0.0)))


def audio_analysis_to_dict(analysis: AudioAnalysis) -> JSON:
    return {
        "duration_sec": analysis.duration_sec,
        "sample_rate": analysis.sample_rate,
        "bpm": analysis.bpm,
        "tempo_confidence": analysis.tempo_confidence,
        "beats_sec": list(analysis.beats_sec),
        "downbeats_sec": list(analysis.downbeats_sec),
        "onsets_sec": list(analysis.onsets_sec),
        "phrase_boundaries_sec": list(analysis.phrase_boundaries_sec),
        "waveform": list(analysis.waveform),
        "key": key_estimate_to_dict(analysis.key),
        "integrated_lufs": analysis.integrated_lufs,
        "true_peak_dbtp": analysis.true_peak_dbtp,
        "audible_start_sec": analysis.audible_start_sec,
        "audible_end_sec": analysis.audible_end_sec,
        "silence_intervals": [[s, e] for s, e in analysis.silence_intervals],
        "backend": analysis.backend,
        "backend_version": analysis.backend_version,
        "source_fingerprint": analysis.source_fingerprint,
        "analysis_version": analysis.analysis_version,
    }


def audio_analysis_from_dict(data: JSON) -> AudioAnalysis:
    return AudioAnalysis(
        duration_sec=float(data["duration_sec"]),
        sample_rate=int(data.get("sample_rate", 0)),
        bpm=data.get("bpm"),
        tempo_confidence=float(data.get("tempo_confidence", 0.0)),
        beats_sec=tuple(float(x) for x in data.get("beats_sec", ())),
        downbeats_sec=tuple(float(x) for x in data.get("downbeats_sec", ())),
        onsets_sec=tuple(float(x) for x in data.get("onsets_sec", ())),
        phrase_boundaries_sec=tuple(float(x)
                                    for x in data.get("phrase_boundaries_sec", ())),
        waveform=tuple(float(x) for x in data.get("waveform", ())),
        key=key_estimate_from_dict(data.get("key", {})),
        integrated_lufs=data.get("integrated_lufs"),
        true_peak_dbtp=data.get("true_peak_dbtp"),
        audible_start_sec=float(data.get("audible_start_sec", 0.0)),
        audible_end_sec=float(data.get("audible_end_sec", 0.0)),
        silence_intervals=tuple(
            (float(iv[0]), float(iv[1]))
            for iv in data.get("silence_intervals", ())),
        backend=str(data.get("backend", "")),
        backend_version=str(data.get("backend_version", "")),
        source_fingerprint=str(data.get("source_fingerprint", "")),
        analysis_version=str(data.get("analysis_version", "")),
    )


def _beat_anchor_to_dict(anchor) -> JSON:
    return {"source_beat_index": anchor.source_beat_index,
            "target_beat_index": anchor.target_beat_index,
            "source_sample": anchor.source_sample,
            "output_sample": anchor.output_sample,
            "is_downbeat": anchor.is_downbeat}


def _beat_anchor_from_dict(data: JSON):
    from .models import BeatAnchor

    return BeatAnchor(source_beat_index=int(data["source_beat_index"]),
                      target_beat_index=int(data["target_beat_index"]),
                      source_sample=int(data["source_sample"]),
                      output_sample=int(data["output_sample"]),
                      is_downbeat=bool(data.get("is_downbeat", False)))


def _tempo_segment_to_dict(seg) -> JSON:
    return {"source_start_sample": seg.source_start_sample,
            "source_end_sample": seg.source_end_sample,
            "output_start_sample": seg.output_start_sample,
            "output_end_sample": seg.output_end_sample,
            "playback_rate": seg.playback_rate}


def _tempo_segment_from_dict(data: JSON):
    from .models import TempoSegment

    return TempoSegment(source_start_sample=int(data["source_start_sample"]),
                        source_end_sample=int(data["source_end_sample"]),
                        output_start_sample=int(data["output_start_sample"]),
                        output_end_sample=int(data["output_end_sample"]),
                        playback_rate=float(data["playback_rate"]))


def tempo_match_to_dict(plan) -> JSON:
    return {"source_bpm": plan.source_bpm,
            "target_bpm": plan.target_bpm,
            "playback_rate": plan.playback_rate,
            "variable_tempo": plan.variable_tempo,
            "anchors": [_beat_anchor_to_dict(a) for a in plan.anchors],
            "segments": [_tempo_segment_to_dict(seg) for seg in plan.segments],
            "phase_error_ms": list(plan.phase_error_ms),
            "confidence": plan.confidence,
            "fallback_reason": plan.fallback_reason}


def tempo_match_from_dict(data: JSON):
    from .models import TempoMatchPlan

    return TempoMatchPlan(
        source_bpm=float(data["source_bpm"]),
        target_bpm=float(data["target_bpm"]),
        playback_rate=float(data["playback_rate"]),
        variable_tempo=bool(data.get("variable_tempo", False)),
        anchors=tuple(_beat_anchor_from_dict(a) for a in data.get("anchors", ())),
        segments=tuple(_tempo_segment_from_dict(seg)
                       for seg in data.get("segments", ())),
        phase_error_ms=tuple(float(e) for e in data.get("phase_error_ms", ())),
        confidence=float(data.get("confidence", 0.0)),
        fallback_reason=data.get("fallback_reason"),
    )


def transition_plan_to_dict(plan: TransitionPlan) -> JSON:
    return {
        "outgoing_index": plan.outgoing_index,
        "incoming_index": plan.incoming_index,
        "outgoing_start_sec": plan.outgoing_start_sec,
        "incoming_start_sec": plan.incoming_start_sec,
        "duration_sec": plan.duration_sec,
        "duration_bars": plan.duration_bars,
        "pitch_shift_semitones": plan.pitch_shift_semitones,
        "gain_out_db": plan.gain_out_db,
        "gain_in_db": plan.gain_in_db,
        "curve": plan.curve,
        "confidence": plan.confidence,
        "tempo_match": (tempo_match_to_dict(plan.tempo_match)
                        if plan.tempo_match is not None else None),
        "notes": list(plan.notes),
    }


def transition_plan_from_dict(data: JSON) -> TransitionPlan:
    return TransitionPlan(
        outgoing_index=int(data.get("outgoing_index", 0)),
        incoming_index=int(data.get("incoming_index", 0)),
        outgoing_start_sec=float(data.get("outgoing_start_sec", 0.0)),
        incoming_start_sec=float(data.get("incoming_start_sec", 0.0)),
        duration_sec=float(data.get("duration_sec", 0.5)),
        duration_bars=int(data.get("duration_bars", 0)),
        pitch_shift_semitones=float(data.get("pitch_shift_semitones", 0.0)),
        gain_out_db=float(data.get("gain_out_db", 0.0)),
        gain_in_db=float(data.get("gain_in_db", 0.0)),
        curve=str(data.get("curve", "equal-power")),
        confidence=float(data.get("confidence", 0.0)),
        tempo_match=(tempo_match_from_dict(data["tempo_match"])
                     if data.get("tempo_match") else None),
        notes=tuple(data.get("notes", ())),
    )


def _cut_to_dict(cut) -> JSON:
    return {
        "index": cut.index,
        "start_sec": cut.start_sec,
        "duration_sec": cut.duration_sec,
        "snapped": cut.snapped,
        "media_duration_sec": cut.media_duration_sec,
        "media_start_sec": getattr(cut, "media_start_sec", 0.0),
    }


def mix_plan_to_dict(plan) -> JSON:
    return {
        "project_name": plan.project_name,
        "cuts": [_cut_to_dict(c) for c in plan.cuts],
        "transition_kind": plan.transition_kind,
        "transition_duration_sec": plan.transition_duration_sec,
        "total_duration_sec": plan.total_duration_sec,
        "sync_source": plan.sync_source,
        "confidence": plan.confidence,
        "bpm": plan.bpm,
        "ranges": [selected_clip_range_to_dict(r) for r in plan.ranges],
        "transitions": [transition_plan_to_dict(t) for t in plan.transitions],
        "notes": list(plan.notes),
        "fade_in_sec": plan.fade_in_sec,
        "fade_out_sec": plan.fade_out_sec,
        "fps": plan.fps,
        "overlaps": list(getattr(plan, "overlaps", ()) or ()),
        "transition_kinds": list(getattr(plan, "transition_kinds", ()) or ()),
    }


def mix_plan_from_dict(data: JSON):
    from .mix_planner import MixPlan
    from .renderer import Cut  # lazy: persistence must not hard-depend on renderer

    return MixPlan(
        project_name=str(data.get("project_name", "")),
        cuts=tuple(Cut(index=int(c["index"]),
                       start_sec=float(c["start_sec"]),
                       duration_sec=float(c["duration_sec"]),
                       snapped=bool(c.get("snapped", False)),
                       media_duration_sec=c.get("media_duration_sec"),
                       media_start_sec=float(c.get("media_start_sec", 0.0)))
                   for c in data.get("cuts", ())),
        transition_kind=str(data.get("transition_kind", "cut")),
        transition_duration_sec=float(data.get("transition_duration_sec", 0.0)),
        total_duration_sec=float(data.get("total_duration_sec", 0.0)),
        sync_source=str(data.get("sync_source", "time-based")),
        confidence=float(data.get("confidence", 0.0)),
        bpm=data.get("bpm"),
        ranges=tuple(selected_clip_range_from_dict(r)
                     for r in data.get("ranges", ())),
        transitions=tuple(transition_plan_from_dict(t)
                          for t in data.get("transitions", ())),
        notes=tuple(data.get("notes", ())),
        fade_in_sec=float(data.get("fade_in_sec", 0.0)),
        fade_out_sec=float(data.get("fade_out_sec", 0.0)),
        fps=int(data.get("fps", 30)),
        overlaps=tuple(float(o) for o in data.get("overlaps", ())),
        transition_kinds=tuple(str(k) for k in data.get("transition_kinds", ())),
    )
