"""Audio mixing (Phase F, T025/T029; FR-E07/E18, ADR-0003/0007).

Master = interleaved PCM float32 at 48 kHz. MVP policy (ADR-0007):

- **With BGM**: source-video audio is MUTED (BGM is the only musical anchor);
  master = BGM at reduced volume (ducked during VO) + intro/outro voice-over.
- **Without BGM**: source audio is concatenated in clip order **unchanged**
  (no tempo/pitch transformation) with an **equal-power audio crossfade**
  centered on each transition window (FR-E18, ADR-0003 §7) + VO with ducking.
  `ClipConfig.mute_source` and the persisted ADR-0004 `SelectedClipRange`
  (start_sec/duration) drive which fragment is extracted — video and audio
  always belong to the same moment (FR-E26/SC-E24).
- **Normalization**: gain from integrated loudness (never per-track peak) to
  `target_lufs` (-14 default) with a `true_peak_dbtp` ceiling (-1 default),
  via ffmpeg `loudnorm` two-pass linear mode (preserves dynamics). A fully
  silent master skips normalization (measured −inf) and keeps its PCM.
- **Lossless + atomic**: writes float32 PCM WAV; the normalized file lands in a
  sibling `.tmp`, is validated/fsynced, then replaces the destination —
  a failure never truncates a previous master. AAC is encoded exactly once at
  the final mux (Phase G). Zero lossy encodes in the mix chain (T029).

ffmpeg/ffprobe are shelled out; no heavy Python audio deps (AGENTS.md).
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Sequence

from .models import Project, SelectedClipRange

BGM_VOLUME_DB = -6.0     # BGM sits under the voice-over (E4-2: "volumen reducido")
SAMPLE_RATE = 48000      # canonical master rate (ADR-0003 §7)

_LOUDNORM_JSON = re.compile(r"\{.*\}", re.DOTALL)


def db_to_linear(db: float) -> float:
    return 10.0 ** (db / 20.0)


def linear_to_db(linear: float) -> float:
    if linear <= 0:
        raise ValueError(f"linear gain must be > 0, got {linear!r}")
    return 20.0 * math.log10(linear)


def duck_gain_db(duck_source_db: float, active: bool) -> float:
    """Gain in dB applied to the bed (source or BGM) while VO is active."""
    return duck_source_db if active else 0.0


def _probe_audio(path: Path) -> float | None:
    """Duration in seconds of the first audio stream, else None (no audio)."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=duration", "-of", "json", str(path)],
        capture_output=True, text=True)
    try:
        return float(json.loads(proc.stdout)["streams"][0]["duration"])
    except (KeyError, IndexError, ValueError, json.JSONDecodeError):
        return None


def _probe_any_duration(path: Path) -> float:
    """Duration of the file (audio or video stream)."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True)
    try:
        return float(json.loads(proc.stdout)["format"]["duration"])
    except (KeyError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"cannot probe duration of {path}") from exc


def _probe_wav(path: Path) -> float | None:
    """Duration of the first audio stream, or None when not decodable."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=duration", "-of", "json", str(path)],
        capture_output=True, text=True)
    try:
        return float(json.loads(proc.stdout)["streams"][0]["duration"])
    except (KeyError, IndexError, ValueError, json.JSONDecodeError):
        return None


def _exact_segment(src: str, span_start: float, span_len: float, label: str) -> str:
    """Extract a source audio segment of EXACTLY `span_len` seconds.

    `atrim` (source window, caps a longer source) → `apad=whole_dur` (fills a
    source whose audio is shorter than the segment) — the output is exactly
    `span_len` either way, so following clips keep their timeline positions
    (PR #14 review: short-audio repro). A trailing `atrim=0:span_len` would be
    wrong: it matches on PTS, which still starts at the segment offset.
    """
    return (
        f"{src}atrim=start={span_start:.6f}:end={span_start + span_len:.6f},"
        f"apad=whole_dur={span_len:.6f},"
        f"asetpts=PTS-STARTPTS,aresample={SAMPLE_RATE},"
        f"aformat=channel_layouts=stereo[{label}]")


def _silence(duration_sec: float, label: str) -> str:
    """Filter chain producing `duration_sec` of stereo silence at 48 kHz."""
    return (f"anullsrc=r={SAMPLE_RATE}:cl=stereo,"
            f"atrim=0:{duration_sec:.6f},asetpts=PTS-STARTPTS[{label}]")


def _duck_volume_expr(windows: list[tuple[float, float]], gain_linear: float) -> str:
    """ffmpeg volume expression: `gain_linear` inside VO windows, **1 outside**.

    The fallback is 1 (full level) — with a single VO window the bed drops
    only inside it and returns afterwards (E4-1; PR #14 review).
    """
    if not windows:
        return "1"
    expr = "1"
    for start, end in windows:
        expr = f"if(between(t,{start:.6f},{end:.6f}),{gain_linear:.6f},{expr})"
    return expr


def _crossfade_gain_expr(lead_window: tuple[float, float] | None,
                         tail_window: tuple[float, float] | None,
                         td: float) -> str:
    """Equal-power gain envelope for one clip's segment (FR-E18, ADR-0003 §7).

    Outside the transition windows the gain is 1. Inside a **lead** window the
    clip fades IN with `sin(p·π/2)`; inside a **tail** window it fades OUT with
    `cos(p·π/2)` — overlapping neighbors satisfy cos² + sin² = 1 (equal power,
    no level dip at the cut). Windows are centered on each boundary
    [C − td/2, C + td/2], coherent with Director.resolve_segment.
    """
    expr = "1"
    if lead_window is not None:
        ws, we = lead_window
        expr = (f"if(between(t,{ws:.6f},{we:.6f}),"
                f"sin(PI/2*(t-{ws:.6f})/{td:.6f}),{expr})")
    if tail_window is not None:
        ws, we = tail_window
        expr = (f"if(between(t,{ws:.6f},{we:.6f}),"
                f"cos(PI/2*(t-{ws:.6f})/{td:.6f}),{expr})")
    return expr


def _bounded_vo_fades(duration_sec: float, fade_in_sec: float,
                      fade_out_sec: float) -> tuple[float, float]:
    """Fit both VO edge fades inside the clip without overlapping them."""
    fade_in = min(max(fade_in_sec, 0.0), duration_sec)
    fade_out = min(max(fade_out_sec, 0.0), duration_sec)
    combined = fade_in + fade_out
    if combined > duration_sec and combined > 0:
        scale = duration_sec / combined
        fade_in *= scale
        fade_out *= scale
    return fade_in, fade_out


def _build_raw_mix(project: Project, total_sec: float, out_raw: Path,
                   ranges: Sequence[SelectedClipRange]) -> None:
    """Render the pre-normalization mix to a temp float32 PCM WAV."""
    inputs: list[str] = []
    filters: list[str] = []
    vo_windows: list[tuple[float, float]] = []
    ranges_by_index = {r.clip_index: r for r in ranges}

    def segment_for(i: int, clip) -> tuple[float, float]:
        """(start_sec, duration_sec) of clip i — persisted range wins (FR-E26)."""
        chosen = ranges_by_index.get(i)
        if chosen is not None:
            return chosen.start_sec, chosen.duration_sec
        return clip.start_offset_sec, clip.duration_sec

    with_bgm = bool(project.background_music)
    bgm_path = Path(project.background_music) if with_bgm else None
    if bgm_path is not None and not bgm_path.is_file():
        raise FileNotFoundError(f"background music not found: {bgm_path}")
    intro_path = (Path(project.voice_over.intro_path)
                  if project.voice_over.intro_path else None)
    outro_path = (Path(project.voice_over.outro_path)
                  if project.voice_over.outro_path else None)
    for label, path in (("intro", intro_path), ("outro", outro_path)):
        if path is not None and not path.is_file():
            raise FileNotFoundError(f"voice-over {label} not found: {path}")

    def add_input(path: Path) -> str:
        inputs.append(str(path))
        return f"[{len(inputs) - 1}:a]"

    # Bed: BGM (reduced volume) or the source-clip bed (crossfaded segments).
    if with_bgm:
        src = add_input(bgm_path)
        filters.append(
            f"{src}volume={db_to_linear(BGM_VOLUME_DB):.6f},"
            f"aresample={SAMPLE_RATE},aformat=channel_layouts=stereo,"
            f"atrim=0:{total_sec:.6f},asetpts=PTS-STARTPTS,"
            f"apad=whole_dur={total_sec:.6f}[bed]")
    else:
        td = (project.transition.duration_sec
              if project.transition.kind != "cut" else 0.0)
        crossfade = td > 0 and len(project.sources) > 1
        half = td / 2.0
        # Sequential boundaries (no BPM snapping here): start of each clip.
        starts: list[float] = []
        acc = 0.0
        for i, clip in enumerate(project.sources):
            _, dur = segment_for(i, clip)
            starts.append(acc)
            acc += dur
        n = len(project.sources)
        seg_labels: list[str] = []
        for i, clip in enumerate(project.sources):
            path = Path(clip.source_path)
            if not path.is_file():
                raise FileNotFoundError(f"source clip not found: {path}")
            src = add_input(path)
            start, dur = segment_for(i, clip)
            # Equal-power crossfade (FR-E18): each segment is extended by td/2
            # on its overlapping side and gains a sin/cos envelope; the segments
            # overlap by td at each boundary and are summed with amix — the
            # window [C−td/2, C+td/2] matches the Director's (no level dip).
            lead = half if (crossfade and i > 0) else 0.0
            tail = half if (crossfade and i < n - 1) else 0.0
            span_len = dur + lead + tail
            if clip.mute_source or _probe_audio(path) is None:
                # mute_source or silent clip (E4-3): placeholder silence of the
                # exact (extended) length keeps the timeline (PR #14 review).
                filters.append(_silence(span_len, f"s{i}"))
                seg_labels.append(f"[s{i}]")
                continue
            span_start = max(0.0, start - lead)
            filters.append(_exact_segment(src, span_start, span_len, f"c{i}"))
            seg_labels.append(f"[c{i}]")
        if crossfade:
            voiced: list[str] = []
            for i, label in enumerate(seg_labels):
                start = starts[i]
                lead_win = None
                tail_win = None
                if i > 0:
                    lead_win = (start - half, start + half)
                if i < n - 1:
                    end = start + segment_for(i, project.sources[i])[1]
                    tail_win = (end - half, end + half)
                gain = _crossfade_gain_expr(lead_win, tail_win, td)
                delay_ms = int(round((start - (half if i > 0 else 0.0)) * 1000))
                # place the extended segment at its absolute timeline offset
                # and apply its equal-power envelope (volume `t` is absolute).
                filters.append(
                    f"{label}adelay={delay_ms}|{delay_ms},"
                    f"volume='{gain}':eval=frame[v{i}]")
                voiced.append(f"[v{i}]")
            filters.append(f"{''.join(voiced)}amix=inputs={len(voiced)}:"
                           f"normalize=0[bed]")
        elif len(seg_labels) == 1:
            filters.append(f"{seg_labels[0]}apad=whole_dur={total_sec:.6f}[bed]")
        else:
            chain = "".join(seg_labels)
            filters.append(f"{chain}concat=n={len(seg_labels)}:v=0:a=1,"
                           f"apad=whole_dur={total_sec:.6f}[bed]")

    # Voice-overs: intro at 0, outro at total − duration, with the configured
    # fades bounded to the VO duration (PR #14 review).
    vo_inputs: list[str] = []
    fade_in = project.voice_over.fade_in_ms / 1000.0
    fade_out = project.voice_over.fade_out_ms / 1000.0
    if intro_path is not None:
        dur = _probe_any_duration(intro_path)
        src = add_input(intro_path)
        d_in, d_out = _bounded_vo_fades(dur, fade_in, fade_out)
        filters.append(f"{src}aresample={SAMPLE_RATE},"
                       f"aformat=channel_layouts=stereo,"
                       f"afade=t=in:st=0:d={d_in:.6f},"
                       f"afade=t=out:st={dur - d_out:.6f}:d={d_out:.6f}[vo0]")
        vo_inputs.append("[vo0]")
        vo_windows.append((0.0, dur))
    if outro_path is not None:
        dur = _probe_any_duration(outro_path)
        src = add_input(outro_path)
        delay_ms = max(0, int(round((total_sec - dur) * 1000)))
        d_in, d_out = _bounded_vo_fades(dur, fade_in, fade_out)
        filters.append(f"{src}aresample={SAMPLE_RATE},"
                       f"aformat=channel_layouts=stereo,"
                       f"afade=t=in:st=0:d={d_in:.6f},"
                       f"afade=t=out:st={dur - d_out:.6f}:d={d_out:.6f},"
                       f"adelay={delay_ms}|{delay_ms}[vo1]")
        vo_inputs.append("[vo1]")
        vo_windows.append((max(0.0, total_sec - dur), total_sec))

    # Duck the bed during VO windows (deterministic volume expression).
    duck = db_to_linear(duck_gain_db(project.voice_over.duck_source_db, True))
    filters.append(f"[bed]volume='{_duck_volume_expr(vo_windows, duck)}':eval=frame[music]")

    mix_inputs = "[music]" + "".join(vo_inputs)
    filters.append(f"{mix_inputs}amix=inputs={1 + len(vo_inputs)}:normalize=0[mix]")

    cmd = ["ffmpeg", "-y", "-v", "error", "-hide_banner"]
    for path in inputs:
        cmd += ["-i", str(path)]
    cmd += ["-filter_complex", ";".join(filters),
            "-map", "[mix]", "-t", f"{total_sec:.6f}",
            "-c:a", "pcm_f32le", "-ar", str(SAMPLE_RATE), str(out_raw)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not out_raw.is_file():
        raise RuntimeError(f"ffmpeg mix failed: {proc.stderr[-800:]}")


def _loudnorm_measure(path: Path, target_lufs: float, true_peak: float) -> dict:
    """Pass A: measure integrated loudness / true peak / LRA / threshold."""
    cmd = ["ffmpeg", "-v", "info", "-i", str(path),
           "-af", f"loudnorm=I={target_lufs}:TP={true_peak}:LRA=11:print_format=json",
           "-f", "null", "-"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    match = _LOUDNORM_JSON.search(proc.stderr)
    if match is None:
        raise RuntimeError(f"loudnorm measurement failed: {proc.stderr[-800:]}")
    data = json.loads(match.group(0))
    return {
        "measured_I": float(data["input_i"]),
        "measured_TP": float(data["input_tp"]),
        "measured_LRA": float(data["input_lra"]),
        "measured_thresh": float(data["input_thresh"]),
    }


def _loudnorm_apply(src: Path, dst: Path, measured: dict,
                    target_lufs: float, true_peak: float) -> None:
    """Pass B: linear gain from measured loudness + true-peak ceiling."""
    params = "".join(f"{k}={v}:"
                     for k, v in measured.items())
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src),
           "-af", f"loudnorm=I={target_lufs}:TP={true_peak}:LRA=11:"
                  f"{params}linear=true",
           "-c:a", "pcm_f32le", "-ar", str(SAMPLE_RATE),
           "-f", "wav", str(dst)]   # explicit: dst is a .tmp sibling
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not dst.is_file():
        raise RuntimeError(f"loudnorm apply failed: {proc.stderr[-800:]}")


def _validate_published(path: Path, expected_sec: float) -> None:
    """ffprobe the candidate output and fsync before the atomic replace."""
    duration = _probe_wav(path)
    tolerance = 1.0 / SAMPLE_RATE
    if (duration is None or duration <= 0
            or abs(duration - expected_sec) > tolerance):
        raise RuntimeError(
            f"master validation failed: duration={duration!r}, "
            f"expected={expected_sec:.6f}: {path}")
    with open(path, "rb") as handle:
        os.fsync(handle.fileno())


def mix_master_audio(project: Project, out_wav: str = "master.wav",
                     *, total_sec: float | None = None,
                     target_lufs: float = -14.0,
                     true_peak_dbtp: float = -1.0,
                     ranges: Sequence[SelectedClipRange] | None = None) -> str:
    """Build the full audio mix and write `out_wav` (float32 PCM 48 kHz).

    MVP policy (ADR-0007): with BGM the source audio is muted and the master is
    BGM (reduced, ducked during VO) + VO; without BGM the source audio is
    concatenated unchanged (with equal-power crossfades on the transition
    windows) + VO with ducking. `ranges` (persisted ADR-0004 selections) decide
    which source fragment each clip contributes — video and audio always share
    the same moment (FR-E26/SC-E24). `mute_source` clips contribute silence.

    The mix is normalized from integrated loudness to `target_lufs` (-14
    default) with a true-peak ceiling of `true_peak_dbtp` (-1 default); a
    fully silent master (measured −inf) skips normalization and keeps its
    lossless PCM. The final file is written to a sibling `.tmp`, validated and
    fsynced, then atomically replaces `out_wav` — a failure never truncates a
    previous master (PR #14 review).

    `total_sec` defaults to the sum of the effective durations (ranges win);
    the VO outro is placed at `total_sec − outro_duration`. Returns `out_wav`.
    """
    ranges = tuple(ranges or ())
    ranges_by_index = {r.clip_index: r for r in ranges}
    if total_sec is None:
        total = sum(
            (ranges_by_index[i].duration_sec if i in ranges_by_index
             else c.duration_sec)
            for i, c in enumerate(project.sources))
    else:
        total = float(total_sec)
    if total <= 0:
        raise ValueError("total mix duration must be > 0")

    destination = Path(out_wav)
    candidate = destination.with_suffix(destination.suffix + ".tmp")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "raw.wav"
            _build_raw_mix(project, total, raw, ranges)
            measured = _loudnorm_measure(raw, target_lufs, true_peak_dbtp)
            if all(math.isfinite(v) for v in measured.values()):
                _loudnorm_apply(raw, candidate, measured, target_lufs,
                                true_peak_dbtp)
            else:
                # Fully silent master (input_i = −inf): loudnorm cannot apply;
                # keep the silent lossless PCM of the exact duration.
                shutil.copyfile(raw, candidate)
            _validate_published(candidate, total)
        candidate.replace(destination)   # atomic publish
    except Exception:
        candidate.unlink(missing_ok=True)
        raise
    return out_wav
