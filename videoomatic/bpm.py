"""Automatic BPM / beat detection — the core of the music-video focus.

librosa is preferred; aubio is the fallback. Neither is a hard import at
module load, so the package (and its tests) work without them until BPM
analysis is actually requested.

Returns a `BeatInfo` (BPM + beat/downbeat times in seconds) that drives the
composer's cut grid and the GUI's beat ruler.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from .models import BeatInfo

DETECTION_HINT = (
    "BPM detection requires `librosa` or `aubio`. Install one of:\n"
    "    pip install librosa        # preferred\n"
    "    pip install aubio          # lighter fallback"
)


def decode_audio_to_wav(audio_path: Path, sr: int) -> Path:
    """Decode any ffmpeg-readable container to a mono 16-bit PCM WAV.

    librosa/soundfile cannot open mp4/mov directly (the user's video
    container); ffmpeg decodes the audio track once so BPM detection works on
    real footage (T036 E2E acceptance).
    """
    tmp = Path(tempfile.mkdtemp(prefix="vom-audio-"))
    out = tmp / "decoded.wav"
    proc = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(audio_path),
         "-vn", "-ac", "1", "-ar", str(sr), "-c:a", "pcm_s16le",
         str(out)],
        capture_output=True, text=True)
    if proc.returncode != 0 or not out.is_file():
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError(
            f"cannot decode audio track: {proc.stderr[-400:]}")
    return out


def _load_librosa_audio(audio_path: Path, sr: int | None):
    """`librosa.load` with an ffmpeg decode fallback for video containers."""
    import librosa  # local import: optional dependency

    try:
        return librosa.load(str(audio_path), sr=sr, mono=True)
    except Exception:
        # soundfile cannot read mp4/mov; decode the audio track to WAV first.
        target_sr = sr or 22050
        wav = decode_audio_to_wav(audio_path, target_sr)
        try:
            return librosa.load(str(wav), sr=sr, mono=True)
        finally:
            shutil.rmtree(wav.parent, ignore_errors=True)


def _detect_librosa(audio_path: Path, sr: int | None, start_bpm: float,
                   end_bpm: float, hop_length: int = 512) -> BeatInfo:
    import librosa  # local import: optional dependency

    y, sr = _load_librosa_audio(audio_path, sr)
    try:
        tempo, beat_frames = librosa.beat.beat_track(
            y=y, sr=sr, start_bpm=start_bpm, max_tempo=end_bpm,
            hop_length=hop_length,
        )
    except TypeError:  # librosa >= 1.0 dropped max_tempo
        tempo, beat_frames = librosa.beat.beat_track(
            y=y, sr=sr, start_bpm=start_bpm, hop_length=hop_length)
    tempo = float(tempo[0] if hasattr(tempo, "__len__") else tempo)
    beats = [round(float(t), 4)
             for t in librosa.frames_to_time(beat_frames, sr=sr,
                                             hop_length=hop_length)]
    # Heuristic downbeats: assume 4/4 and treat the first beat as bar start.
    downbeats = beats[0::4]
    return BeatInfo(bpm=round(tempo, 2), beats_sec=tuple(beats), downbeats_sec=tuple(downbeats))


def _detect_aubio(audio_path: Path, hop: int = 512) -> BeatInfo:
    import aubio  # local import: optional dependency

    src = aubio.source(str(audio_path))
    tempo = aubio.tempo("default", 1024, hop, src.samplerate)
    beats: list[float] = []
    while True:
        samples, read = src()
        if tempo(samples):
            beats.append(round(tempo.get_last_s(), 4))
        if read < hop:
            break
    if len(beats) < 2:
        return BeatInfo(bpm=0.0, beats_sec=tuple(beats), downbeats_sec=tuple(beats[:1]))
    bpm = round(60.0 / (beats[1] - beats[0]), 2)
    return BeatInfo(bpm=bpm, beats_sec=tuple(beats), downbeats_sec=tuple(beats[0::4]))


def detect_beat_info(
    audio_path: str | Path,
    sr: int | None = None,
    *,
    start_bpm: float = 60.0,
    end_bpm: float = 200.0,
    backend: str | None = None,
    hop_length: int = 512,
) -> BeatInfo:
    """Detect BPM and beat times for an audio file.

    Raises FileNotFoundError when the file is missing and RuntimeError when
    neither librosa nor aubio is installed.
    """
    path = Path(audio_path)
    if not path.is_file():
        raise FileNotFoundError(f"audio file not found: {path}")

    if backend not in (None, "librosa", "aubio"):
        raise ValueError(f"unknown BPM backend: {backend!r}")

    try:
        if backend in (None, "librosa"):
            return _detect_librosa(path, sr, start_bpm, end_bpm,
                                    hop_length=hop_length)
    except Exception:
        if backend == "librosa":
            raise
        # Any backend failure — ImportError, or a runtime error from an
        # importable-but-broken librosa (e.g. numba JIT cache failures on
        # Python 3.14) — falls through to aubio (PR #13 review).
        pass

    try:
        if backend in (None, "aubio"):
            return _detect_aubio(path)
    except ImportError:
        raise RuntimeError(DETECTION_HINT) from None


def snap_to_beat(t: float, beats: tuple[float, ...] | list[float]) -> float:
    """Round a time in seconds to the nearest detected beat."""
    if not beats:
        return t
    return min(beats, key=lambda b: abs(b - t))
