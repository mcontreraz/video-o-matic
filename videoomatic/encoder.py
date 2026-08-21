"""FFmpeg encoding/decoding (Phase 6): raw frame pipe → VideoToolbox / libx264.

chroma-tv Pattern C, extended for Apple Silicon (ADR-0001):
- Sources decode with `-hwaccel videotoolbox` (M1 hardware decode engine).
- Final render encodes with `h264_videotoolbox` (`-prio_speed 0`,
  `-allow_sw 1`), retrying with libx264 when the hardware encoder is
  unavailable.
- Publish atomically: write to .tmp, fsync, rename.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

FFMPEG_TIMEOUT_SEC = 30


def preflight_videotoolbox() -> bool:
    """True when this machine's FFmpeg can encode with h264_videotoolbox."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SEC,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0 and "h264_videotoolbox" in result.stdout


def preflight_hw_decode() -> bool:
    """True when FFmpeg exposes the videotoolbox hardware decoder (Apple Silicon)."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-hwaccels"],
            capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SEC,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0 and "videotoolbox" in result.stdout


def encode_frames(
    frames,
    audio_wav: str | None,
    out_path: str | Path,
    *,
    width: int,
    height: int,
    fps: int,
    codec: str | None = None,
    bitrate: str = "12M",
    audio_codec: str = "aac",
    audio_bitrate: str = "192k",
    hwaccel: str | None = None,
) -> None:
    """Phase 6: stream frames (BGR numpy) + optional audio into `out_path`.

    `codec` / `hwaccel` default to the host's detected capabilities
    (hardware.detect — per-platform: videotoolbox / nvenc / amf / qsv / vaapi,
    software fallback). Pass None explicitly or a concrete ffmpeg name.
    """
    from .hardware import detect

    caps = detect()
    codec = codec or caps.encode_codec
    hwaccel = hwaccel if hwaccel is not None else caps.hwaccel
    raise NotImplementedError(
        f"Phase 6 — encoder.encode_frames (codec={codec!r}, hwaccel={hwaccel!r})"
    )
