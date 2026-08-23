"""FFmpeg encoding (Phase G, T030/T031; spec E5, FR-E08, ADR-0001).

Streams BGR numpy frames through an FFmpeg rawvideo pipe into the host's
best encoder (hardware.detect: h264_videotoolbox / nvenc / amf / qsv / vaapi,
software fallback) and muxes the master audio as AAC exactly once.

- **FrameWriter** is the `FrameWriter` protocol target (data-model): write /
  close / cancel / publish. It writes to a `.tmp` sibling and publishes
  atomically (fsync → rename) — an interrupted render never truncates a
  previous output and never leaves partial files.
- **encode_frames** wraps FrameWriter and retries with the software encoder
  (libx264) when the preferred hardware encoder fails (T031).
"""

from __future__ import annotations

import os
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


def preflight_encoder(codec: str) -> bool:
    """True when FFmpeg exposes the named encoder (T031 preflight)."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SEC,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0 and f" {codec} " in f" {result.stdout} "


def _ffmpeg_command(out_tmp: Path, *, width: int, height: int, fps: int,
                    codec: str, bitrate: str, audio_wav: str | None,
                    audio_codec: str, audio_bitrate: str) -> list[str]:
    """Rawvideo pipe (+ optional master WAV) → `out_tmp` (H.264/AAC)."""
    cmd = ["ffmpeg", "-y", "-v", "error", "-hide_banner"]
    if audio_wav is not None:
        cmd += ["-i", audio_wav]
    cmd += ["-f", "rawvideo", "-pix_fmt", "bgr24",
            "-s", f"{width}x{height}", "-r", str(fps), "-i", "-"]
    cmd += ["-c:v", codec, "-b:v", bitrate, "-pix_fmt", "yuv420p"]
    if audio_wav is not None:
        # Video is the render clock. Pad short audio and trim long audio so the
        # muxed file never ends before/after the generated frame sequence.
        cmd += ["-c:a", audio_codec, "-b:a", audio_bitrate,
                "-af", "apad", "-shortest"]
    # -f mp4 is explicit: the .tmp sibling has no mp4 extension, so ffmpeg
    # must not guess the muxer from the filename (it would exit instantly).
    cmd += ["-movflags", "+faststart", "-f", "mp4", str(out_tmp)]
    return cmd


class FrameWriter:
    """Stream BGR frames into FFmpeg; publish atomically (data-model protocol).

    Writes to `<out_path>.tmp`, fsyncs, and `publish()` renames it over the
    destination — a failed/cancelled run leaves the previous output untouched
    and no `.tmp` behind (E5-3).
    """

    def __init__(self, out_path: str | Path, *, width: int, height: int,
                 fps: int, codec: str, bitrate: str = "12M",
                 audio_wav: str | None = None, audio_codec: str = "aac",
                 audio_bitrate: str = "192k"):
        if width <= 0 or height <= 0 or width % 2 or height % 2:
            raise ValueError("width and height must be positive even integers")
        if fps <= 0:
            raise ValueError("fps must be a positive integer")
        self.out_path = Path(out_path)
        self.tmp_path = self.out_path.with_suffix(self.out_path.suffix + ".tmp")
        self.width, self.height, self.fps = width, height, fps
        self.codec = codec
        cmd = _ffmpeg_command(self.tmp_path, width=width, height=height, fps=fps,
                              codec=codec, bitrate=bitrate, audio_wav=audio_wav,
                              audio_codec=audio_codec, audio_bitrate=audio_bitrate)
        self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                      stdout=subprocess.DEVNULL,
                                      stderr=subprocess.PIPE)
        self._closed = False
        self._succeeded = False
        self._cancelled = False
        self._error: str | None = None
        self._published = False

    def write(self, frame) -> None:
        """Feed one BGR uint8 frame (exact profile size) to the encoder."""
        if self._closed:
            raise RuntimeError("FrameWriter.write after close")
        import numpy as np

        array = np.asarray(frame)
        expected_shape = (self.height, self.width, 3)
        if array.shape != expected_shape or array.dtype != np.uint8:
            raise ValueError(
                f"frame must be uint8 BGR with shape {expected_shape}; "
                f"got shape={array.shape}, dtype={array.dtype}")
        data = array.tobytes()
        self._proc.stdin.write(data)  # type: ignore[union-attr]

    def close(self) -> None:
        """Finish the pipe and wait for FFmpeg; raises on encode failure."""
        if self._closed:
            if self._error is not None:
                raise RuntimeError(self._error)
            return
        self._closed = True
        try:
            if self._proc.stdin is not None:
                self._proc.stdin.close()
                self._proc.stdin = None
            try:
                _, stderr_bytes = self._proc.communicate(
                    timeout=FFMPEG_TIMEOUT_SEC)
            except subprocess.TimeoutExpired as exc:
                self._proc.kill()
                _, stderr_bytes = self._proc.communicate()
                stderr = stderr_bytes.decode("utf-8", "replace")
                raise RuntimeError(
                    f"ffmpeg encode timed out: {stderr[-800:]}") from exc
            stderr = stderr_bytes.decode("utf-8", "replace")
            if self._proc.returncode != 0:
                raise RuntimeError(
                    f"ffmpeg encode failed ({self._proc.returncode}): "
                    f"{stderr[-800:]}")
            if not self.tmp_path.is_file() or self.tmp_path.stat().st_size == 0:
                raise RuntimeError("ffmpeg completed without producing media")
            with open(self.tmp_path, "rb") as handle:
                os.fsync(handle.fileno())
            self._succeeded = True
        except Exception as exc:
            self._error = str(exc)
            self.tmp_path.unlink(missing_ok=True)
            raise

    def cancel(self) -> None:
        """Best-effort abort: kill FFmpeg and remove the `.tmp` (E5-3)."""
        self._closed = True
        self._cancelled = True
        if self._proc.poll() is None:
            self._proc.kill()
            try:
                self._proc.communicate(timeout=FFMPEG_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:  # pragma: no cover
                pass
        for stream in (self._proc.stdin, self._proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):  # pragma: no cover
                    pass
        self.tmp_path.unlink(missing_ok=True)

    def publish(self) -> str | None:
        """Atomically move the `.tmp` over the destination; returns the path."""
        if self._published:
            return str(self.out_path)
        if not self._closed:
            raise RuntimeError("FrameWriter.publish before close")
        if not self._succeeded:
            return None
        if not self.tmp_path.exists():
            raise RuntimeError("completed encode has no temporary media")
        self.tmp_path.replace(self.out_path)   # atomic on POSIX/NTFS
        self._published = True
        return str(self.out_path)

    def __enter__(self) -> "FrameWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            try:
                self.close()
            except Exception:
                self.cancel()
                raise
        else:
            self.cancel()


def _software_fallback(codec: str) -> str:
    """Return the software encoder in the same codec family."""
    lowered = codec.lower()
    return "libx265" if "hevc" in lowered or "265" in lowered else "libx264"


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
) -> str:
    """Encode BGR frames + optional audio into `out_path`; returns the path.

    `frames` is a **callable returning a fresh frame iterator per pass** (or a
    re-iterable sequence) — required for the software-fallback retry (T031):
    if the preferred encoder fails, the whole pass is re-run with libx264.
    `codec` defaults to the host's detected encoder (hardware.detect); the
    software fallback is `software_fallback` (libx264 for H.264). `hwaccel`
    is accepted for API parity but only applies to *decoding* media inputs
    (trimmer's domain) — the rawvideo pipe is encoded by the chosen encoder,
    which is itself the hardware path.

    Publishes atomically (`.tmp` → rename): a failed run leaves no `.tmp` and
    the previous output untouched (E5-3).
    """
    from .hardware import detect, ffmpeg_encoders, resolve_codec

    if audio_wav is not None and not Path(audio_wav).is_file():
        raise FileNotFoundError(audio_wav)
    if not callable(frames) and iter(frames) is frames:
        raise TypeError(
            "frames must be a callable or re-iterable sequence for retry")

    caps = detect()
    requested_codec = codec or caps.encode_codec
    codec = resolve_codec(requested_codec, caps.platform, ffmpeg_encoders())
    software = _software_fallback(requested_codec)
    attempt = 0

    while True:
        attempt += 1
        active_codec = codec if attempt == 1 else software
        try:
            frame_iter = frames() if callable(frames) else iter(frames)
            writer = FrameWriter(out_path, width=width, height=height, fps=fps,
                                 codec=active_codec, bitrate=bitrate,
                                 audio_wav=audio_wav, audio_codec=audio_codec,
                                 audio_bitrate=audio_bitrate)
            try:
                for frame in frame_iter:
                    writer.write(frame)
                writer.close()
            except Exception:
                writer.cancel()
                raise
            return writer.publish() or str(out_path)
        except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
            if attempt >= 2 or active_codec == software:
                raise RuntimeError(
                    f"encode failed with {active_codec!r}: {exc}"
                ) from exc
            # hw → software fallback (T031): re-run the full pass with libx264.
            if not preflight_encoder(software):
                raise RuntimeError(
                    f"software fallback {software!r} unavailable too"
                ) from exc
