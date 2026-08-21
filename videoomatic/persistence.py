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

from .models import (
    SCHEMA_VERSION,
    BeatInfo,
    ClipConfig,
    ExportProfile,
    OverlayConfig,
    Project,
    TransitionConfig,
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

def project_to_dict(project: Project) -> JSON:
    return {
        "name": project.name,
        "sources": [
            {
                "source_path": c.source_path,
                "duration_sec": c.duration_sec,
                "start_offset_sec": c.start_offset_sec,
                "mute_source": c.mute_source,
            }
            for c in project.sources
        ],
        "transition": {
            "kind": project.transition.kind,
            "duration_sec": project.transition.duration_sec,
        },
        "overlays": {
            "text": project.overlays.text,
            "text_position": project.overlays.text_position,
            "text_font_size": project.overlays.text_font_size,
            "text_color": project.overlays.text_color,
            "text_duration_sec": project.overlays.text_duration_sec,
            "logo_path": project.overlays.logo_path,
            "logo_position": project.overlays.logo_position,
            "logo_scale": project.overlays.logo_scale,
        },
        "voice_over": {
            "intro_path": project.voice_over.intro_path,
            "outro_path": project.voice_over.outro_path,
            "duck_source_db": project.voice_over.duck_source_db,
            "fade_in_ms": project.voice_over.fade_in_ms,
            "fade_out_ms": project.voice_over.fade_out_ms,
        },
        "background_music": project.background_music,
        "output_dir": project.output_dir,
        "sync_to_bpm": project.sync_to_bpm,
        "version": project.version,
    }


def project_from_dict(data: JSON) -> Project:
    """Build a Project tolerantly: missing optional fields fall back to defaults.

    Future schema versions can add migration branches keyed on `data["version"]`.
    """
    sources = tuple(
        ClipConfig(
            source_path=s["source_path"],
            duration_sec=float(s["duration_sec"]),
            start_offset_sec=float(s.get("start_offset_sec", 0.0)),
            mute_source=bool(s.get("mute_source", False)),
        )
        for s in data.get("sources", [])
    )
    transition = TransitionConfig(
        kind=data.get("transition", {}).get("kind", "crossfade"),
        duration_sec=float(data.get("transition", {}).get("duration_sec", 0.5)),
    )
    ov = data.get("overlays", {})
    overlays = OverlayConfig(
        text=ov.get("text"),
        text_position=ov.get("text_position", "bottom-center"),
        text_font_size=int(ov.get("text_font_size", 48)),
        text_color=ov.get("text_color", "#FFFFFF"),
        text_duration_sec=ov.get("text_duration_sec"),
        logo_path=ov.get("logo_path"),
        logo_position=ov.get("logo_position", "top-right"),
        logo_scale=float(ov.get("logo_scale", 1.0)),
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
        background_music=data.get("background_music"),
        output_dir=str(data.get("output_dir", "output")),
        sync_to_bpm=bool(data.get("sync_to_bpm", False)),
        version=int(data.get("version", SCHEMA_VERSION)),
    )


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
