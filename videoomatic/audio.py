"""Audio mixing (Phase F, T025/T029; FR-E07/E18, ADR-0003/0007).

Master = interleaved PCM float32 at 48 kHz. MVP policy (ADR-0007):

- **With BGM**: source-video audio is MUTED (BGM is the only musical anchor);
  master = BGM at reduced volume (ducked during VO) + intro/outro voice-over.
- **Without BGM**: source audio is concatenated in clip order **unchanged**
  (no tempo/pitch transformation) + VO with ducking of the source.
- **Normalization**: gain from integrated loudness (never per-track peak) to
  `target_lufs` (-14 default) with a `true_peak_dbtp` ceiling (-1 default),
  via ffmpeg `loudnorm` two-pass linear mode (preserves dynamics; one pass
  measures, the second applies linear gain + true-peak limiting).
- **Lossless**: writes float32 PCM WAV — AAC is encoded exactly once at the
  final mux (Phase G). Zero lossy encodes in the mix chain (T029).

ffmpeg/ffprobe are shelled out; no heavy Python audio deps (AGENTS.md).
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import tempfile
from pathlib import Path

from .models import Project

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


def _silence(duration_sec: float, label: str) -> str:
    """Filter chain producing `duration_sec` of stereo silence at 48 kHz."""
    return (f"anullsrc=r={SAMPLE_RATE}:cl=stereo,"
            f"atrim=0:{duration_sec:.6f},asetpts=PTS-STARTPTS[{label}]")


def _duck_volume_expr(windows: list[tuple[float, float]], gain_linear: float) -> str:
    """ffmpeg volume expression: `gain_linear` inside VO windows, else 1.

    Ducking is deterministic: the bed (source or BGM) drops by the configured
    dB during every VO window and returns afterwards (SC-E4 scenario 1).
    """
    if not windows:
        return "1"
    expr = f"{gain_linear:.6f}"
    for start, end in windows:
        expr = f"if(between(t,{start:.6f},{end:.6f}),{gain_linear:.6f},{expr})"
    return expr


def _build_raw_mix(project: Project, total_sec: float, out_raw: Path) -> None:
    """Render the pre-normalization mix to a temp float32 PCM WAV."""
    inputs: list[str] = []
    filters: list[str] = []
    vo_windows: list[tuple[float, float]] = []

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

    # Bed: BGM (reduced volume) or concatenated source audio (unchanged).
    if with_bgm:
        src = add_input(bgm_path)
        filters.append(
            f"{src}volume={db_to_linear(BGM_VOLUME_DB):.6f},"
            f"aresample={SAMPLE_RATE},aformat=channel_layouts=stereo,"
            f"atrim=0:{total_sec:.6f},asetpts=PTS-STARTPTS,"
            f"apad=whole_dur={total_sec:.6f}[bed]")
    else:
        concat_inputs: list[str] = []
        for i, clip in enumerate(project.sources):
            path = Path(clip.source_path)
            if not path.is_file():
                raise FileNotFoundError(f"source clip not found: {path}")
            src = add_input(path)
            if _probe_audio(path) is None:
                # Silent clip (E4-3): placeholder silence keeps the timeline.
                filters.append(_silence(clip.duration_sec, f"s{i}"))
                concat_inputs.append(f"[s{i}]")
                continue
            start = clip.start_offset_sec
            end = start + clip.duration_sec
            filters.append(
                f"{src}atrim=start={start:.6f}:end={end:.6f},"
                f"asetpts=PTS-STARTPTS,aresample={SAMPLE_RATE},"
                f"aformat=channel_layouts=stereo[c{i}]")
            concat_inputs.append(f"[c{i}]")
        if len(concat_inputs) == 1:
            filters.append(f"{concat_inputs[0]}apad=whole_dur={total_sec:.6f}[bed]")
        else:
            chain = "".join(concat_inputs)
            filters.append(f"{chain}concat=n={len(concat_inputs)}:v=0:a=1,"
                           f"apad=whole_dur={total_sec:.6f}[bed]")

    # Voice-overs: intro at 0, outro at total − duration.
    vo_inputs: list[str] = []
    if intro_path is not None:
        dur = _probe_any_duration(intro_path)
        src = add_input(intro_path)
        filters.append(f"{src}aresample={SAMPLE_RATE},"
                       f"aformat=channel_layouts=stereo[vo0]")
        vo_inputs.append("[vo0]")
        vo_windows.append((0.0, dur))
    if outro_path is not None:
        dur = _probe_any_duration(outro_path)
        src = add_input(outro_path)
        delay_ms = max(0, int(round((total_sec - dur) * 1000)))
        filters.append(f"{src}aresample={SAMPLE_RATE},"
                       f"aformat=channel_layouts=stereo,"
                       f"adelay={delay_ms}|{delay_ms}[vo1]")
        vo_inputs.append("[vo1]")
        vo_windows.append((max(0.0, total_sec - dur), total_sec))

    # Duck the bed during VO windows (deterministic volume expression).
    duck = db_to_linear(duck_gain_db(project.voice_over.duck_source_db, True))
    filters.append(f"[bed]volume='{_duck_volume_expr(vo_windows, duck)}'[music]")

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
    return None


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
           "-c:a", "pcm_f32le", "-ar", str(SAMPLE_RATE), str(dst)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not dst.is_file():
        raise RuntimeError(f"loudnorm apply failed: {proc.stderr[-800:]}")


def mix_master_audio(project: Project, out_wav: str = "master.wav",
                     *, total_sec: float | None = None,
                     target_lufs: float = -14.0,
                     true_peak_dbtp: float = -1.0) -> str:
    """Build the full audio mix and write `out_wav` (float32 PCM 48 kHz).

    MVP policy (ADR-0007): with BGM the source audio is muted and the master is
    BGM (reduced, ducked during VO) + VO; without BGM the source audio is
    concatenated unchanged + VO with ducking. The mix is normalized from
    integrated loudness to `target_lufs` (-14 default) with a true-peak ceiling
    of `true_peak_dbtp` (-1 default) — dynamics preserved, zero lossy encodes.

    `total_sec` defaults to the sum of clip durations; the VO outro is placed
    at `total_sec − outro_duration`. Returns `out_wav`.
    """
    total = (float(sum(c.duration_sec for c in project.sources))
             if total_sec is None else float(total_sec))
    if total <= 0:
        raise ValueError("total mix duration must be > 0")

    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "raw.wav"
        _build_raw_mix(project, total, raw)
        measured = _loudnorm_measure(raw, target_lufs, true_peak_dbtp)
        _loudnorm_apply(raw, Path(out_wav), measured, target_lufs, true_peak_dbtp)
    return out_wav
