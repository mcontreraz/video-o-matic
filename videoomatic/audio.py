"""N-track audio mixing (Phase F, T025a/T029a; ADR-0003/0008).

Master = interleaved PCM float32 at 48 kHz. Every source contributes its own
musical audio. Qualified boundaries are tempo-matched; BPM fallback preserves
the transition chosen in Controls and never claims synchronization. VO and
ducking remain optional.
- `ClipConfig.mute_source` and the persisted ADR-0004 `SelectedClipRange`
  (start_sec/duration) drive which fragment is extracted — video and audio
  always belong to the same moment (FR-E26/SC-E24).
- Normalization uses integrated loudness (never per-track peak) to
  `target_lufs` (-14 default) with a `true_peak_dbtp` ceiling (-1 default),
  via ffmpeg `loudnorm` two-pass linear mode (preserves dynamics). A fully
  silent master skips normalization (measured −inf) and keeps its PCM.
- Lossless + atomic publication writes float32 PCM WAV; the file lands in a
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

SAMPLE_RATE = 48000      # canonical master rate (ADR-0003 §7)

_LOUDNORM_JSON = re.compile(r"\{.*\}", re.DOTALL)


def db_to_linear(db: float) -> float:
    return 10.0 ** (db / 20.0)


def linear_to_db(linear: float) -> float:
    if linear <= 0:
        raise ValueError(f"linear gain must be > 0, got {linear!r}")
    return 20.0 * math.log10(linear)


def duck_gain_db(duck_source_db: float, active: bool) -> float:
    """Gain in dB applied to the source bed while VO is active."""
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

    The source window is rebased before padding. This matters for Opus/AAC
    priming: decoded audio may start tens of samples late even though its media
    duration is exact. Padding after `asetpts` and a final trim produce exactly
    `span_len` on the 48 kHz output clock.
    """
    samples = max(1, int(round(span_len * SAMPLE_RATE)))
    return (
        f"{src}atrim=start={span_start:.6f}:end={span_start + span_len:.6f},"
        f"asetpts=PTS-STARTPTS,aresample={SAMPLE_RATE},"
        f"aformat=channel_layouts=stereo,"
        f"apad,atrim=end_sample={samples}[{label}]")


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
                         tail_window: tuple[float, float] | None) -> str:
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
                f"sin(PI/2*(t-{ws:.6f})/{we - ws:.6f}),{expr})")
    if tail_window is not None:
        ws, we = tail_window
        expr = (f"if(between(t,{ws:.6f},{we:.6f}),"
                f"cos(PI/2*(t-{ws:.6f})/{we - ws:.6f}),{expr})")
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
                   ranges: Sequence[SelectedClipRange], *,
                   mix_plan=None, tmp_dir: str | Path | None = None) -> None:
    """Render the pre-normalization mix to a temp float32 PCM WAV.

    ADR-0008/T025a: all N source tracks are present in the master; an incoming
    track with a QUALIFIED TempoMatchPlan is retimed (rubberband/atempo) and
    placed so its anchor lands on the outgoing grid (executor latency
    compensated at placement). T063 consumes the plan's Auto Cue media bounds
    so detected intro/outro silence cannot sit inside a musical crossfade.
    """
    inputs: list[str] = []
    filters: list[str] = []
    vo_windows: list[tuple[float, float]] = []
    ranges_by_index = {r.clip_index: r for r in ranges}

    def segment_for(i: int, clip) -> tuple[float, float]:
        """(start, duration) from the authoritative plan, range, or clip."""
        if mix_plan is not None and i < len(mix_plan.cuts):
            cut = mix_plan.cuts[i]
            return cut.media_start_sec, cut.media_duration_sec
        chosen = ranges_by_index.get(i)
        if chosen is not None:
            return chosen.start_sec, chosen.duration_sec
        return clip.start_offset_sec, clip.duration_sec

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

    # Bed: the N source tracks (ADR-0008) — crossfaded segments. The BGM-only
    # routing of ADR-0007 was removed (T024a); retiming per TempoMatchPlan
    # lands in T025a.
    td = (project.transition.duration_sec
          if project.transition.kind != "cut" else 0.0)
    # Phase J (T071, FR-E33/E34): per-boundary windows — the single
    # authoritative window shared by visual composition, this crossfade and
    # the total duration. The window sits INSIDE both clips' content
    # ([boundary − overlap, boundary]), so segments need no source
    # extension beyond their content span. Legacy projects keep the
    # historical centered windows and the td/2 span extension.
    phase_j = project.timeline is not None or bool(
        getattr(mix_plan, "overlaps", ()))
    if phase_j:
        from .timeline import resolve_boundary_overlaps

        if project.timeline is not None:
            resolved = resolve_boundary_overlaps(
                project.timeline, len(project.sources), project.transition)
        else:
            kinds = (getattr(mix_plan, "transition_kinds", ())
                     or ("crossfade",) * len(mix_plan.overlaps))
            resolved = tuple((kinds[i], o)
                             for i, o in enumerate(mix_plan.overlaps))
        boundary_fades = [o for _, o in resolved]
        crossfade = any(o > 0 for _, o in resolved)
    else:
        crossfade = td > 0 and len(project.sources) > 1
        boundary_fades = [td if crossfade else 0.0
                          for _ in range(max(0, len(project.sources) - 1))]
    # A persisted automix plan controls the real master timeline. T061: BPM
    # qualification decides retiming/phase-lock only; it must not silently
    # override the transition selected in Controls. Every non-cut transition
    # keeps its configured equal-power audio overlap, even on honest fallback.
    if mix_plan is not None:
        starts = [cut.start_sec for cut in mix_plan.cuts]
    else:
        starts = []
        acc = 0.0
        for i, clip in enumerate(project.sources):
            _, dur = segment_for(i, clip)
            starts.append(acc)
            acc += dur
        if phase_j:
            # Without a persisted plan the content starts are sequential;
            # shift each incoming start back by its boundary overlap so the
            # shared window [start[i+1], end[i]] matches the Director's.
            for i in range(1, len(starts)):
                starts[i] = round(starts[i] - boundary_fades[i - 1], 6)
    n = len(project.sources)
    seg_labels: list[str] = []
    _retime_meta: dict[int, tuple] = {}
    for i, clip in enumerate(project.sources):
        path = Path(clip.source_path)
        if not path.is_file():
            raise FileNotFoundError(f"source clip not found: {path}")
        src = add_input(path)
        start, dur = segment_for(i, clip)
        # Equal-power crossfade (FR-E18). Legacy: each segment is extended
        # by td/2 on its overlapping side and the centered window [C−td/2,
        # C+td/2] matches the Director's (no level dip). Phase J: the window
        # [boundary − overlap, boundary] sits inside both contents, so the
        # span is the content span itself (no extension).
        lead = (0.0 if phase_j else
                boundary_fades[i - 1] / 2.0 if i > 0 else 0.0)
        tail = (0.0 if phase_j else
                boundary_fades[i] / 2.0 if i < n - 1 else 0.0)
        span_len = dur + lead + tail
        if clip.mute_source or _probe_audio(path) is None:
            # mute_source or silent clip (E4-3): placeholder silence of the
            # exact (extended) length keeps the timeline (PR #14 review).
            filters.append(_silence(span_len, f"s{i}"))
            seg_labels.append(f"[s{i}]")
            continue
        span_start = max(0.0, start - lead)
        tempo = _qualified_tempo(mix_plan, i)
        if tempo is not None and tmp_dir is not None:
            # Retimed tracks use the clip CONTENT segment (anchor-relative);
            # the equal-power envelope still handles the fade on the output
            # timeline (ADR-0008/T025a).
            retimed, latency, anchor_in_seg = _retime_segment(
                path, start, dur, tempo, tmp_dir, i)
            add_input(retimed)
            filters.append(
                f"[{len(inputs) - 1}:a]aresample={SAMPLE_RATE},"
                f"aformat=channel_layouts=stereo[r{i}]")
            seg_labels.append(f"[r{i}]")
            _retime_meta[i] = (tempo, latency, anchor_in_seg)
        else:
            filters.append(_exact_segment(src, span_start, span_len, f"c{i}"))
            seg_labels.append(f"[c{i}]")
    if any(boundary_fades):
        voiced: list[str] = []
        for i, label in enumerate(seg_labels):
            start = starts[i]
            lead_win = None
            tail_win = None
            if phase_j:
                # The window is inside the content: the incoming clip's head
                # fades in over [start, start+overlap) while the outgoing
                # clip's tail fades out over [end−overlap, end].
                if i > 0 and boundary_fades[i - 1] > 0:
                    lead_win = (start, start + boundary_fades[i - 1])
                if i < n - 1 and boundary_fades[i] > 0:
                    _, dur_i = segment_for(i, project.sources[i])
                    end = start + dur_i
                    tail_win = (end - boundary_fades[i], end)
                delay_ms = int(round(start * 1000))
            else:
                if i > 0 and boundary_fades[i - 1] > 0:
                    half = boundary_fades[i - 1] / 2.0
                    lead_win = (start - half, start + half)
                if i < n - 1 and boundary_fades[i] > 0:
                    half = boundary_fades[i] / 2.0
                    end = starts[i + 1]
                    tail_win = (end - half, end + half)
                delay_ms = int(round(
                    (start - (boundary_fades[i - 1] / 2.0 if i > 0 else 0.0))
                    * 1000))
            gain = _crossfade_gain_expr(lead_win, tail_win)
            if i in _retime_meta:
                # ADR-0008/T025a: the retimed track is placed so its anchor
                # lands on the outgoing grid; the executor's constant latency
                # is compensated here (T026).
                tempo, latency, anchor_in_seg = _retime_meta[i]
                anchor_sec = tempo.anchors[0].output_sample / SAMPLE_RATE
                placed = anchor_sec - latency - anchor_in_seg / tempo.playback_rate
                delay_ms = max(0, int(round(placed * 1000)))
            # place the extended segment at its absolute timeline offset
            # and apply its equal-power envelope (volume `t` is absolute).
            filters.append(
                f"{label}adelay={delay_ms}|{delay_ms},"
                f"volume='{gain}':eval=frame[v{i}]")
            voiced.append(f"[v{i}]")
        filters.append(f"{''.join(voiced)}amix=inputs={len(voiced)}:"
                       f"normalize=0[bed];"
                       f"[bed]apad=whole_dur={total_sec:.6f}[bedp]")
    elif len(seg_labels) == 1:
        filters.append(f"{seg_labels[0]}apad=whole_dur={total_sec:.6f}[bedp]")
    else:
        # Clean-cut placement. This also handles a mixture of qualified and
        # fallback boundaries where all fades happened to be disabled.
        placed = []
        for i, label in enumerate(seg_labels):
            delay_ms = int(round(starts[i] * 1000))
            filters.append(f"{label}adelay={delay_ms}|{delay_ms}[p{i}]")
            placed.append(f"[p{i}]")
        filters.append(f"{''.join(placed)}amix=inputs={len(placed)}:"
                       f"normalize=0,apad=whole_dur={total_sec:.6f}[bedp]")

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
    filters.append(f"[bedp]volume='{_duck_volume_expr(vo_windows, duck)}':eval=frame[music]")

    mix_inputs = "[music]" + "".join(vo_inputs)
    # T059: compressed inputs can carry priming/discard padding (the observed
    # Opus source was 48 samples short). Rebase, pad and trim the final master
    # on the output sample clock so validation and A/V muxing are exact.
    total_samples = max(1, int(round(total_sec * SAMPLE_RATE)))
    filters.append(
        f"{mix_inputs}amix=inputs={1 + len(vo_inputs)}:normalize=0,"
        f"asetpts=PTS-STARTPTS,apad,"
        f"atrim=end_sample={total_samples}[mix]")

    cmd = ["ffmpeg", "-y", "-v", "error", "-hide_banner"]
    for path in inputs:
        cmd += ["-i", str(path)]
    cmd += ["-filter_complex", ";".join(filters),
            "-map", "[mix]",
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
                     ranges: Sequence[SelectedClipRange] | None = None,
                     mix_plan=None) -> str:
    """Build the full audio mix and write `out_wav` (float32 PCM 48 kHz).

    ADR-0008/T025a: the master mixes ALL N source tracks (equal-power
    crossfades on the transition windows; a qualified TempoMatchPlan retimes
    the incoming track so its anchor lands on the outgoing grid — executor
    latency compensated). VO with ducking stays optional. `ranges` (persisted
    ADR-0004 selections) decide which source fragment each clip contributes
    (FR-E26/SC-E24); `mute_source` clips contribute silence.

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
    if total_sec is None and mix_plan is not None:
        total = float(mix_plan.total_duration_sec)
    elif total_sec is None:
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
            _build_raw_mix(project, total, raw, ranges,
                           mix_plan=mix_plan, tmp_dir=tmp)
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


# --------------------------------------------------------------------------- #
# Constant-tempo retime executor (ADR-0008, T026)
# --------------------------------------------------------------------------- #
def _ffmpeg_has_filter(name: str) -> bool:
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-filters"],
                          capture_output=True, text=True)
    return proc.returncode == 0 and name in proc.stdout


def phase_lock_backend_available() -> bool:
    """Whether this host has an executor proven to keep beats within 10 ms."""
    return _ffmpeg_has_filter("rubberband")


def retime_track(in_wav: str | Path, out_wav: str | Path,
                 playback_rate: float) -> tuple[str, str, float]:
    """Retime a WAV by `playback_rate` (tempo change, pitch preserved).

    ADR-0005 §3: `playback_rate = target_bpm / source_bpm`, passed verbatim.

    Executor selection (T026): `rubberband` preserves transients (a *constant*
    processing latency, compensated at placement time by the mixer) and is the
    preferred backend for phase-qualified beatmatch; `atempo` (WSOLA) jitters
    transients by ~20 ms and is the fallback — the phase validation decides
    qualification honestly.

    Returns (out_path, executor, latency_sec) where `latency_sec` is the
    measured constant offset of the retimed audio (0 for atempo: it does not
    expose a compensable constant).
    """
    if not 0.5 <= playback_rate <= 2.0:
        raise ValueError(
            f"tempo executors support 0.5..2.0, got {playback_rate!r} — use "
            "the clean-cut fallback instead of clamping")
    out = Path(out_wav)
    executor = "rubberband" if _ffmpeg_has_filter("rubberband") else "atempo"
    if executor == "rubberband":
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(in_wav),
               "-af", f"rubberband=tempo={playback_rate:.6f}",
               "-c:a", "pcm_f32le", "-ar", str(SAMPLE_RATE), str(out)]
    else:
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(in_wav),
               "-af", f"atempo={playback_rate:.6f}",
               "-c:a", "pcm_f32le", "-ar", str(SAMPLE_RATE), str(out)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not out.is_file():
        raise RuntimeError(f"{executor} retime failed: {proc.stderr[-800:]}")
    latency = (_measure_rubberband_latency(in_wav, out, playback_rate)
               if executor == "rubberband" else 0.0)
    return str(out), executor, latency


def _click_peaks(path: Path, sr: int = SAMPLE_RATE) -> list[float]:
    """First local-max onset per transient (sub-frame)."""
    proc = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1",
                           "-ar", str(sr), "-f", "f32le", "-"],
                          capture_output=True)
    import numpy as np

    y = np.frombuffer(proc.stdout, dtype=np.float32)
    env = np.abs(y)
    threshold = env.max() * 0.5
    peaks, i, n = [], 0, len(env)
    while i < n:
        if env[i] > threshold:
            j = i
            while j + 1 < n and env[j + 1] >= env[j]:
                j += 1
            peaks.append(j / sr)
            i = j + int(0.06 * sr)
        else:
            i += 1
    return peaks


def _measure_rubberband_latency(in_wav: Path, out_wav: Path, rate: float) -> float:
    """Constant latency of the rubberband retime, measured on transients.

    rubberband preserves timing (spacing) exactly but delays the whole output;
    the mixer compensates this constant at placement (adelay), so the residual
    phase error after compensation is what the 10 ms gate measures.
    """
    src = _click_peaks(in_wav)
    dst = _click_peaks(out_wav)
    if len(src) < 2 or len(dst) < 2:
        return 0.0                       # not transient-rich: no measure
    # Expected dst spacing = src spacing / rate; the delay = dst[0] shifted so
    # the median mapped delta is zero.
    deltas = [dst[k] - src[k] / rate for k in range(min(len(src), len(dst)))]
    return float(sorted(deltas)[len(deltas) // 2])


def measure_overlap_phase_ms(outgoing_analysis, incoming_analysis,
                             boundary_sec: float, td_sec: float,
                             *, sr: int = SAMPLE_RATE) -> tuple[float, ...]:
    """Real-beat phase measurement of a planned overlap (T026).

    Re-implements tempo.phase_errors_ms against the persisted plan's anchors so
    preview and render cannot disagree (ADR-0005 §7). Returns the per-beat
    absolute phase error in milliseconds.
    """
    from .tempo import phase_errors_ms

    window_start = boundary_sec - td_sec / 2.0
    window_end = boundary_sec + td_sec / 2.0
    incoming_window = [b for b in incoming_analysis.beats_sec
                       if window_start <= b <= window_end]
    outgoing_window = [b for b in outgoing_analysis.beats_sec
                       if window_start <= b <= window_end]
    if not incoming_window or not outgoing_window:
        return ()
    source_anchor, output_anchor = incoming_window[0], outgoing_window[0]
    rate = outgoing_analysis.bpm / incoming_analysis.bpm
    return phase_errors_ms(tuple(incoming_window), tuple(outgoing_window),
                           source_anchor, output_anchor, rate, sr)


def _qualified_tempo(mix_plan, clip_index: int):
    """TempoMatchPlan for the transition INTO clip `clip_index`, or None.

    None when there is no plan, no tempo plan, or the plan is an honest
    fallback (clean cut / short fade — no retiming, ADR-0008).
    """
    if mix_plan is None or clip_index == 0:
        return None
    transitions = mix_plan.transitions
    if clip_index - 1 >= len(transitions):
        return None
    tempo = transitions[clip_index - 1].tempo_match
    if (tempo is None or tempo.fallback_reason is not None
            or not phase_lock_backend_available()):
        return None
    return tempo


def _retime_segment(source: Path, span_start: float, span_len: float,
                    tempo, tmp_dir: Path, index: int
                    ) -> tuple[Path, float, float]:
    """Extract + retime one incoming segment (ADR-0008/T025a, T026).

    Returns (retimed_wav, executor_latency, anchor_in_segment_sec) so the
    mixer can place the retimed track with the anchor on the outgoing grid.
    """
    segment = Path(tmp_dir) / f"seg-{index}.wav"
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{span_start:.6f}",
           "-t", f"{span_len:.6f}", "-i", str(source),
           "-ac", "2", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_f32le",
           str(segment)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not segment.is_file():
        raise RuntimeError(f"segment extraction failed: {proc.stderr[-800:]}")
    retimed = Path(tmp_dir) / f"retimed-{index}.wav"
    _, _, latency = retime_track(segment, retimed, tempo.playback_rate)
    anchor_in_seg = tempo.anchors[0].source_sample / SAMPLE_RATE
    return retimed, latency, anchor_in_seg
