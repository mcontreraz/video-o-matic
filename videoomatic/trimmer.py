"""Clip extraction (Phase 2): extract N-second segments from source videos.

`probe()` is implemented (ffprobe JSON) because validation and the GUI both
need media metadata. Segment extraction itself lands in Phase 2.

**API cerrada (spec 001-auto-mix-engine)**: `extract_segment` es un generador
de frames BGR streaming — sin archivo intermedio. La salida (encode/preview)
es responsabilidad del `FrameWriter`, nunca del trimmer.
"""

from __future__ import annotations

import json
import math
import subprocess
import tempfile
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
    """Yield BGR frames for [start, start+duration], normalized to `fps` (T007).

    - **FR-E02 software fallback**: the run is retried without `-hwaccel` when
      the accelerated decode fails before producing any frame (hardware
      availability is only *announced*, not guaranteed to initialize).
    - **FR-E01 fps normalization**: the `fps` filter is applied when the source
      is VFR **or** its rate differs from the target (a VFR source whose
      average happens to equal the target still gets normalized).
    - **Geometry**: `-noautorotate` keeps the coded dimensions reported by
      `probe()` — Display-Matrix rotation is left for a common later stage
      (PR #7 review).
    - Streams one frame at a time (bounded memory); validates the segment fits
      (ValueError) and the inputs are finite (ValueError).
    """
    import numpy as np  # lazy: AGENTS.md import rule

    src = Path(source)
    if not (math.isfinite(start_sec) and math.isfinite(duration_sec)):
        raise ValueError("start_sec and duration_sec must be finite")
    if duration_sec <= 0:
        raise ValueError("duration_sec must be > 0")
    if start_sec < 0:
        raise ValueError("start_sec must be >= 0")
    if not isinstance(fps, int) or isinstance(fps, bool) or fps <= 0:
        raise ValueError("fps must be a positive integer")

    info = probe(src)
    if info is None:
        raise FileNotFoundError(f"cannot probe source (ffprobe unavailable?): {src}")
    if start_sec + duration_sec > info.duration_sec + 1e-6:
        raise ValueError(
            f"segment [{start_sec:.3f}, {start_sec + duration_sec:.3f}) does not fit "
            f"source duration {info.duration_sec:.3f}s"
        )

    from .hardware import detect  # lazy: AGENTS.md import rule

    hwaccel = detect().hwaccel
    normalize = info.variable_fps or abs(info.fps - fps) > 1e-6

    def _build_cmd(use_hw: bool) -> list[str]:
        cmd = ["ffmpeg", "-v", "error", "-noautorotate"]
        if use_hw and hwaccel:
            cmd += ["-hwaccel", hwaccel]
        cmd += ["-i", str(src), "-ss", f"{start_sec:.6f}", "-t", f"{duration_sec:.6f}"]
        if normalize:
            cmd += ["-vf", f"fps={fps}"]
        cmd += ["-pix_fmt", "bgr24", "-f", "rawvideo", "-"]
        return cmd

    frame_bytes = info.width * info.height * 3
    shape = (info.height, info.width, 3)

    def gen():
        use_hw = hwaccel is not None
        frames_yielded = 0
        while True:
            errf = tempfile.TemporaryFile()  # stderr to file → no pipe deadlock
            proc = subprocess.Popen(_build_cmd(use_hw), stdout=subprocess.PIPE, stderr=errf)
            err = ""
            try:
                while True:
                    buf = proc.stdout.read(frame_bytes)
                    if len(buf) < frame_bytes:
                        break
                    frames_yielded += 1
                    yield np.frombuffer(buf, dtype=np.uint8).reshape(*shape)
                proc.wait()
                errf.seek(0)
                err = errf.read().decode(errors="replace").strip()
            except GeneratorExit:
                # early close (caller stopped iterating): reap ffmpeg + release fds
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:  # pragma: no cover - defensive
                        proc.kill()
                        proc.wait()
                raise
            finally:
                proc.stdout.close()
                errf.close()
            if proc.returncode == 0:
                return
            if use_hw and frames_yielded == 0:
                use_hw = False  # FR-E02: hw failed before frames → retry software
                frames_yielded = 0
                continue
            raise RuntimeError(f"ffmpeg segment extraction failed: {err[:300]}")

    return gen()
