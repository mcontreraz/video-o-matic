"""Automatic BPM / beat detection — the core of the music-video focus.

librosa is preferred; aubio is the fallback. Neither is a hard import at
module load, so the package (and its tests) work without them until BPM
analysis is actually requested.

Returns a `BeatInfo` (BPM + beat/downbeat times in seconds) that drives the
composer's cut grid and the GUI's beat ruler.
"""

from __future__ import annotations

from pathlib import Path

from .models import BeatInfo

DETECTION_HINT = (
    "BPM detection requires `librosa` or `aubio`. Install one of:\n"
    "    pip install librosa        # preferred\n"
    "    pip install aubio          # lighter fallback"
)


def _detect_librosa(audio_path: Path, sr: int | None, start_bpm: float,
                   end_bpm: float, hop_length: int = 512) -> BeatInfo:
    import librosa  # local import: optional dependency

    y, sr = librosa.load(str(audio_path), sr=sr, mono=True)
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
