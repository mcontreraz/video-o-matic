"""Export profile definitions (YouTube 16:9, TikTok 9:16).

Profiles load from `config/export_profiles.json` when present and fall back to
the built-in defaults, so operators can tweak codec/bitrate without code.
"""

from __future__ import annotations

from pathlib import Path

from .models import ExportProfile
from .persistence import profile_from_dict, read_json

DEFAULT_EXPORT_PROFILES = [
    ExportProfile(name="youtube", width=1920, height=1080, fps=30, reframing="pillarbox"),
    ExportProfile(name="tiktok", width=1080, height=1920, fps=30, reframing="center-crop"),
]

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "export_profiles.json"


def default_profiles() -> list[ExportProfile]:
    return list(DEFAULT_EXPORT_PROFILES)


def load_profiles(path: str | Path | None = None) -> list[ExportProfile]:
    """Load profiles from a JSON file, falling back to built-ins on any problem."""
    config_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    data = read_json(config_path, default={})
    raw = data.get("profiles") if isinstance(data, dict) else None
    if not isinstance(raw, list) or not raw:
        return default_profiles()
    profiles: list[ExportProfile] = []
    for item in raw:
        try:
            profiles.append(profile_from_dict(item))
        except (KeyError, TypeError, ValueError):
            continue
    return profiles or default_profiles()


def profile_by_name(name: str, profiles: list[ExportProfile] | None = None) -> ExportProfile:
    """Look up a profile by name; raises KeyError listing the available names."""
    pool = profiles if profiles is not None else load_profiles()
    for profile in pool:
        if profile.name == name:
            return profile
    raise KeyError(
        f"unknown export profile {name!r}; available: "
        f"{[p.name for p in pool]}"
    )
