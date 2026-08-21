"""FFmpeg encoding (Phase 6): raw frame pipe → VideoToolbox / libx264.

chroma-tv Pattern C: preflight VideoToolbox, open an FFmpeg subprocess with a
rawvideo stdin pipe, write BGR numpy frames, retry with libx264 on failure.
Publish atomically: write to .tmp, fsync, rename.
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


def encode_frames(
    frames,
    audio_wav: str | None,
    out_path: str | Path,
    *,
    width: int,
    height: int,
    fps: int,
    codec: str = "h264_videotoolbox",
    bitrate: str = "12M",
    audio_codec: str = "aac",
    audio_bitrate: str = "192k",
) -> None:
    """Phase 6: stream frames (BGR numpy) + optional audio into `out_path`."""
    raise NotImplementedError("Phase 6 — encoder.encode_frames")
