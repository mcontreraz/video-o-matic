"""T046: persistent preview decoder — one ffmpeg pipe per source file.

The ADR-0002 amendment (2026-08-25) requires a continuous preview: launching
ffmpeg once per displayed frame is prohibited. `PersistentFrameDecoder` keeps
ONE long-lived ffmpeg process streaming BGR rawvideo per source file:

- sequential frames are read straight from the pipe (no relaunch);
- a backward jump or a far-forward jump re-seeks by relaunching with input
  `-ss` (fast keyframe seek, matching what media players do on scrub);
- decode is intentionally software-only: hardware decoders (videotoolbox)
  both fail sporadically on rawvideo pipes (forcing a fallback relaunch) and
  ignore SIGTERM, turning every mid-stream `close()` into a ~10s wait —
  neither is acceptable for a persistent preview pipe. 30 fps software decode
  is well within reach for a preview.

The worker holds a tiny LRU of decoders (`PreviewDecoderCache`): during a
transition both the outgoing and incoming clips may be decoded for one
composed frame, so two pipes stay open without relaunching per frame.
Director's preview path composes the frames exactly like the render (FR-E11);
only the raw-frame source differs (persistent pipe vs per-frame extraction).

Import-safe without heavy deps (AGENTS.md): numpy is imported lazily.
"""

from __future__ import annotations

import math
import subprocess
import tempfile
from pathlib import Path

from .trimmer import probe

# Reseek when the request has fallen this far behind the pipe's emitted
# position (a few frames at 30 fps: preview may be one frame off, but a
# deliberate backward scrub must not drain the pipe backwards).
RELAUNCH_BACKWARD_SEC = 0.10
# Far-forward jump: input-seek instead of draining many frames.
RELAUNCH_FORWARD_SEC = 2.0


class PersistentFrameDecoder:
    """Sequential BGR frame source over a single long-lived ffmpeg pipe."""

    def __init__(self, path, *, fps: int | None = None,
                 scale: float | None = None, canvas: tuple[int, int] | None = None,
                 smooth_fps: int | None = None):
        if scale is not None and not (math.isfinite(scale) and 0 < scale <= 1.0):
            raise ValueError("scale must be in (0, 1]")
        self._path = str(path)
        info = probe(self._path)
        if info is None or info.width <= 0 or info.height <= 0:
            raise ValueError(
                f"cannot probe source for persistent preview: {self._path}")
        self._src_width = info.display_width
        self._src_height = info.display_height
        self._width = self._src_width
        self._height = self._src_height
        self._scale = scale
        self._canvas = canvas
        if scale is not None:
            self._width = max(1, int(round(self._width * scale)))
            self._height = max(1, int(round(self._height * scale)))
        if canvas is not None:
            cw, ch = canvas
            if cw <= 0 or ch <= 0 or cw % 2 or ch % 2:
                raise ValueError("canvas must be positive even dimensions")
            self._width, self._height = cw, ch
        self._frame_bytes = self._width * self._height * 3
        self._shape = (self._height, self._width, 3)
        # T055: a target `fps` normalizes the pipe with `-vf fps=N` (FR-E01) —
        # the old per-frame path did this, and without it a 24fps source
        # feeding a 30fps render/preview plays slow + jerky and hits EOF.
        # T057: `smooth_fps` (render) interpolates low-fps sources up to the
        # target with ffmpeg's motion-compensated minterpolate — a 24fps
        # source becomes genuinely fluid at 60fps.
        if smooth_fps is not None:
            self._smooth_fps = int(smooth_fps)
            self._target_fps = float(self._smooth_fps)
        else:
            self._smooth_fps = None
            self._target_fps = float(fps) if fps else None
        self._src_fps = (float(info.fps) if info.fps > 0
                         else (self._target_fps or 30.0))
        self._step = 1.0 / (self._target_fps or self._src_fps)
        self._proc: subprocess.Popen | None = None
        self._errf = None
        self._emitted_to = 0.0     # media sec of the last frame handed out
        self._frames_this_process = 0
        self._last_frame = None    # T055: hold for behind-the-pipe requests

    # ------------------------------------------------------------------ #
    # process lifecycle
    # ------------------------------------------------------------------ #
    def _build_cmd(self, seek_sec: float) -> list[str]:
        filters: list[str] = []
        if self._smooth_fps is not None:
            # T057: motion-compensated interpolation FIRST (at source res,
            # cheapest), then scale/pad to the canvas. 24fps → genuinely
            # fluid 60fps output.
            filters.append(
                f"minterpolate=fps={self._smooth_fps}:mi_mode=mci:"
                f"mc_mode=aobmc:me_mode=bidir:vsbmc=1")
        elif self._target_fps is not None:
            filters.append(f"fps={int(round(self._target_fps))}")
        if self._canvas is not None:
            from .geometry import contain_scale
            cw, ch = self._canvas
            _, off_x, off_y = contain_scale(
                self._src_width, self._src_height, cw, ch)
            scale = min(cw / self._src_width, ch / self._src_height)
            out_w = max(1, int(self._src_width * scale))
            out_h = max(1, int(self._src_height * scale))
            filters.append(f"scale={out_w}:{out_h}")
            filters.append(f"pad={cw}:{ch}:{off_x}:{off_y}")
        elif self._scale is not None:
            filters.append(f"scale={self._width}:{self._height}")
        cmd = ["ffmpeg", "-v", "error",
               "-ss", f"{seek_sec:.6f}", "-i", self._path]
        if filters:
            cmd += ["-vf", ",".join(filters)]
        cmd += ["-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
        return cmd

    def _launch(self, seek_sec: float):
        self.close()
        errf = tempfile.TemporaryFile()   # stderr to file → no pipe deadlock
        self._errf = errf
        self._proc = subprocess.Popen(
            self._build_cmd(seek_sec),
            stdout=subprocess.PIPE, stderr=errf)
        self._frames_this_process = 0
        # The first emitted frame corresponds to ≈ seek_sec; stepping starts
        # one frame before so `_emitted_to` stays the timestamp of the last
        # frame handed to the caller.
        self._emitted_to = seek_sec - self._step

    def _err_read(self) -> str:
        if self._errf is None:
            return ""
        try:
            self._errf.seek(0)
            return self._errf.read().decode(errors="replace").strip()
        except (OSError, ValueError):  # pragma: no cover - defensive
            return ""

    def _read_next(self):
        """One BGR ndarray, or None at a clean end-of-source."""
        import numpy as np  # lazy: AGENTS.md import rule

        proc = self._proc
        if proc is None:
            return None
        buf = proc.stdout.read(self._frame_bytes)
        if len(buf) == self._frame_bytes:
            return np.frombuffer(buf, dtype=np.uint8).reshape(self._shape)
        # EOF or short read: reap the process before deciding what happened.
        proc.wait()
        err = self._err_read()
        code = proc.returncode
        proc.stdout.close()
        if self._errf is not None:
            self._errf.close()
            self._errf = None
        self._proc = None
        if code != 0:
            raise RuntimeError(
                f"ffmpeg preview decode failed: {err[:300]}")
        return None                        # clean EOF at end of source

    def close(self):
        """Terminate ffmpeg and release the pipe + stderr file."""
        proc, self._proc = self._proc, None
        errf, self._errf = self._errf, None
        if proc is not None:
            if proc.poll() is None:
                # Close the read end BEFORE terminating: ffmpeg blocked writing
                # into a full pipe hangs in its SIGTERM graceful shutdown
                # (flush of a pipe that never drains). Closing our end makes it
                # exit immediately with SIGPIPE/EPIPE.
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:  # pragma: no cover - defensive
                        pass
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:  # pragma: no cover - defensive
                    proc.kill()
                    proc.wait()
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:  # pragma: no cover - defensive
                    pass
        if errf is not None:
            errf.close()

    def __del__(self):  # pragma: no cover - defensive teardown
        try:
            self.close()
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # frame access
    # ------------------------------------------------------------------ #
    def frame_at(self, media_sec: float) -> "np.ndarray":
        """The BGR frame nearest `media_sec`, streaming when sequential.

        Sequential requests reuse the open pipe; a backward jump (scrub) or a
        far-forward jump relaunches with an input `-ss` seek. Returns the raw
        frame at the pipe's cadence (normalized to the target fps when given).
        A request that lands BEHIND the pipe (e.g. the transition's outgoing
        clip clamps to its last decodable frame) reuses the most recent frame
        — a hold, never a read past EOF.
        """
        if not (math.isfinite(media_sec) and media_sec >= 0.0):
            raise ValueError("media_sec must be finite and >= 0")
        if self._proc is None:
            # A clean EOF already reaped the pipe: a request at/behind the
            # last emitted frame is a hold; a genuinely new position relaunches
            # with an input seek (backward jump or a later source section).
            if (self._last_frame is not None
                    and media_sec >= self._emitted_to - self._step - 1e-9):
                return self._last_frame
            self._launch(media_sec)
            return self._emit_first(media_sec)
        if media_sec < self._emitted_to - RELAUNCH_BACKWARD_SEC:
            self._launch(media_sec)
            return self._emit_first(media_sec)
        if media_sec > self._emitted_to + RELAUNCH_FORWARD_SEC:
            self._launch(media_sec)
            return self._emit_first(media_sec)
        # The request is at or behind the pipe's position (within tolerance):
        # the closest frame is the last one handed out — hold semantics (T055).
        # This includes the exact-equality case (the transition's outgoing clip
        # clamps to its last decodable frame and repeats that timestamp).
        if media_sec < self._emitted_to + 1e-9:
            if self._last_frame is None:
                raise RuntimeError(f"no frame decoded at {media_sec:.3f}s")
            return self._last_frame
        # Sequential: drain frames until we have passed the request, then hand
        # out the frame whose timestamp is closest to it. A clean EOF means the
        # request is at/past the source end (e.g. the transition's outgoing
        # clamps to its last decodable frame) — hold the most recent frame.
        last = None
        while self._emitted_to < media_sec - 1e-9:
            last = self._read_next()
            self._frames_this_process += 1
            if last is None:
                if self._last_frame is not None:
                    return self._last_frame
                raise RuntimeError(
                    f"source ended at {self._emitted_to:.3f}s "
                    f"before {media_sec:.3f}s")
            self._emitted_to += self._step
        if last is None:
            last = self._read_next()
            self._frames_this_process += 1
            if last is None:
                if self._last_frame is not None:
                    return self._last_frame
                raise RuntimeError(
                    f"source ended at {self._emitted_to:.3f}s")
            self._emitted_to += self._step
        self._last_frame = last
        return last

    def _emit_first(self, media_sec: float) -> "np.ndarray":
        frame = self._read_next()
        self._frames_this_process += 1
        if frame is None:
            raise RuntimeError(f"no frame decoded at {media_sec:.3f}s")
        self._emitted_to = media_sec
        self._last_frame = frame
        return frame

    @property
    def path(self) -> str:
        return self._path


class PreviewDecoderCache:
    """Facade for `Director.preview_frame`: ≤2 persistent decoders.

    Incoming + outgoing clips during a transition may both be decoded for a
    single composed frame, so a tiny LRU keeps both pipes open without
    relaunching per frame. Sources not in the cache open on first use; the
    least-recently-used decoder closes when the cache is full.
    """

    def __init__(self, max_open: int = 2, scale: float | None = None,
                 canvas: tuple[int, int] | None = None,
                 fps: int | None = None, smooth_fps: int | None = None):
        self._decoders: dict[str, PersistentFrameDecoder] = {}
        self._order: list[str] = []
        self._max_open = max(1, max_open)
        self._scale = scale
        self._canvas = canvas
        self._fps = fps
        self._smooth_fps = smooth_fps

    def frame_at(self, path: str, media_sec: float) -> "np.ndarray":
        decoder = self._decoders.get(path)
        if decoder is None:
            if len(self._order) >= self._max_open:
                oldest = self._order.pop(0)
                self._decoders.pop(oldest, None).close()
            decoder = PersistentFrameDecoder(
                path, scale=self._scale, canvas=self._canvas, fps=self._fps,
                smooth_fps=self._smooth_fps)
            self._decoders[path] = decoder
            self._order.append(path)
        else:
            # LRU: a hit refreshes recency so the least-recently-used pipe is
            # evicted when a third source arrives.
            self._order.remove(path)
            self._order.append(path)
        return decoder.frame_at(media_sec)

    def close(self):
        for decoder in self._decoders.values():
            decoder.close()
        self._decoders.clear()
        self._order.clear()
