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
    rotation_deg: int = 0

    @property
    def display_width(self) -> int:
        """Width after FFmpeg applies the stream Display Matrix."""
        return self.height if self.rotation_deg in (90, 270) else self.width

    @property
    def display_height(self) -> int:
        """Height after FFmpeg applies the stream Display Matrix."""
        return self.width if self.rotation_deg in (90, 270) else self.height


def _display_rotation(video: dict) -> int:
    """Return a canonical quarter-turn rotation from ffprobe stream data."""
    raw_rotation = None
    for side_data in video.get("side_data_list", ()):
        if side_data.get("side_data_type") == "Display Matrix" \
                and side_data.get("rotation") is not None:
            raw_rotation = side_data["rotation"]
            break
    if raw_rotation is None:
        raw_rotation = video.get("tags", {}).get("rotate", 0)
    try:
        rotation = float(raw_rotation)
    except (TypeError, ValueError):
        return 0
    canonical = int(round(rotation / 90.0) * 90) % 360
    return canonical if abs(rotation - round(rotation / 90.0) * 90) <= 0.5 else 0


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
        rotation_deg=_display_rotation(video),
    )


def extract_segment(source: str | Path, start_sec: float, duration_sec: float,
                    *, fps: int = 30, scale: float | None = None) -> Iterator["np.ndarray"]:
    """Yield BGR frames for [start, start+duration], normalized to `fps` (T007).

    - **FR-E02 software fallback**: the run is retried without `-hwaccel` when
      the accelerated decode fails before producing any frame (hardware
      availability is only *announced*, not guaranteed to initialize).
    - **FR-E01 fps normalization**: the `fps` filter is applied when the source
      is VFR **or** its rate differs from the target (a VFR source whose
      average happens to equal the target still gets normalized).
    - **`scale` (T050)**: a preview-resolution fraction (e.g. 0.5 halves every
      side) applied through the same `-vf` chain — the preview decodes small
      frames instead of the full source resolution. The GUI composes at that
      scale with a matching `font_scale`; the render never scales.
    - **Geometry**: FFmpeg applies the source Display Matrix; `probe()` exposes
      the canonical rotation so the raw-frame reader uses the resulting visual
      dimensions. Phone videos therefore arrive upright without losing
      orientation metadata between pipeline stages.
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
    if scale is not None and not (math.isfinite(scale) and 0 < scale <= 1.0):
        raise ValueError("scale must be in (0, 1]")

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
    output_width = info.display_width
    output_height = info.display_height
    if scale is not None:
        output_width = max(1, int(round(output_width * scale)))
        output_height = max(1, int(round(output_height * scale)))
    frame_bytes = output_width * output_height * 3
    shape = (output_height, output_width, 3)

    def _vf_chain() -> str:
        filters = []
        if normalize:
            filters.append(f"fps={fps}")
        if scale is not None:
            filters.append(f"scale={output_width}:{output_height}")
        return ",".join(filters)

    def _build_cmd(use_hw: bool) -> list[str]:
        cmd = ["ffmpeg", "-v", "error"]
        if use_hw and hwaccel:
            cmd += ["-hwaccel", hwaccel]
        cmd += ["-i", str(src), "-ss", f"{start_sec:.6f}", "-t", f"{duration_sec:.6f}"]
        if chain := _vf_chain():
            cmd += ["-vf", chain]
        cmd += ["-pix_fmt", "bgr24", "-f", "rawvideo", "-"]
        return cmd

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
