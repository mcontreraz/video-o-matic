"""Clip extraction (Phase 2): extract N-second segments from source videos.

`probe()` is implemented (ffprobe JSON) because validation and the GUI both
need media metadata. Segment extraction itself lands in Phase 2.

**API cerrada (spec 001-auto-mix-engine)**: `extract_segment` es un generador
de frames BGR streaming — sin archivo intermedio. La salida (encode/preview)
es responsabilidad del `FrameWriter`, nunca del trimmer.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

FFPROBE_TIMEOUT_SEC = 30


@dataclass(frozen=True)
class MediaInfo:
    """Probed metadata for a source video (None-safe when ffprobe is missing)."""

    path: str
    width: int = 0
    height: int = 0
    fps: float = 0.0
    duration_sec: float = 0.0
    has_audio: bool = False
    variable_fps: bool = False


def probe(path: str | Path) -> MediaInfo | None:
    """Probe a media file with ffprobe; None when ffprobe is unavailable."""
    cmd = [
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=FFPROBE_TIMEOUT_SEC)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None

    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    if video is None:
        return None

    width = int(video.get("width", 0))
    height = int(video.get("height", 0))
    fps = 0.0
    if (rate := video.get("avg_frame_rate", "0/0")) and "/" in rate:
        num, den = rate.split("/")
        fps = float(num) / float(den) if float(den) else 0.0
    duration = float(video.get("duration") or data.get("format", {}).get("duration", 0.0) or 0.0)
    return MediaInfo(
        path=str(path),
        width=width,
        height=height,
        fps=round(fps, 3),
        duration_sec=round(duration, 3),
        has_audio=audio is not None,
        variable_fps=bool(video.get("r_frame_rate") != video.get("avg_frame_rate")),
    )


def extract_segment(source: str | Path, start_sec: float, duration_sec: float,
                    *, fps: int = 30) -> Iterator["np.ndarray"]:
    """Yield BGR frames for [start, start+duration], normalized to `fps`.

    Decodes with the hwaccel detected by `hardware.py` (videotoolbox /
    d3d11va / vaapi) with automatic software fallback. Frames stream — memory
    is bounded regardless of the source size. Validates that the requested
    segment fits inside the source (raises ValueError otherwise).
    """
    raise NotImplementedError("Phase 2 — trimmer.extract_segment (generator)")
