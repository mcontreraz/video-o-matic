"""Per-source musical analysis (Phase E, T019–T024a; ADR-0008).

Each source track yields average BPM + real beat timestamps
+ confidence, waveform envelope, EBU R128 loudness (`ebur128`) and audible
bounds (`silencedetect`). Backend defaults to librosa, aubio as BPM fallback;
unavailable features are represented as low confidence — never fabricated.

librosa/aubio are imported lazily (AGENTS.md). Analysis is deterministic and
cached by content fingerprint + schema/backend version (FR-E19): a cache
entry from another backend or version is never reused.
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import re
import statistics
import subprocess
from pathlib import Path

from .bpm import DETECTION_HINT, detect_beat_info
from .models import AudioAnalysis, KeyEstimate, ValidationError
from .persistence import (
    atomic_write,
    audio_analysis_from_dict,
    audio_analysis_to_dict,
    read_json,
)

ANALYSIS_VERSION = "e-7"   # e-7: T074 silence_intervals stored for range-aware Auto Cue
                           # e-6: T074 conservative edge-silence (-55 dBFS / 0.5 s)
                           # e-5: BPM from beat intervals + half/double correction
                           # e-4: key (KS) + onsets + phrases + downbeats (P003a)
                           # e-3: beat hop 128 (10ms phase gate, ADR-0008)
                           # e-2: content-hash fingerprint (PR #13 review)
BEAT_HOP = 128             # librosa hop for beat timestamps (5.8ms @ 22050)

WAVEFORM_POINTS = 512      # envelope buckets for the UI

# FR-E39 / SC-E35 (T074): conservative edge-silence detection. A gap counts as
# silence only when it is quieter than SILENCE_NOISE_DB for at least
# SILENCE_MIN_DUR_SEC. -55 dBFS sits well below normal programme level, so a
# soft a-cappella intro at -50 dBFS is preserved (never trimmed as "silence");
# 0.5 s avoids clipping short breath/pause transients. Both are overridable.
SILENCE_NOISE_DB = -55.0
SILENCE_MIN_DUR_SEC = 0.5

# ebur128 summary block (last indented lines after processing).
_EBUR_I = re.compile(r"^\s*I:\s+(-?[\d.]+)\s+LUFS\s*$")
_EBUR_PEAK = re.compile(r"^\s*Peak:\s+(-?[\d.]+)\s+dBFS\s*$")
_SIL_START = re.compile(r"silence_start:\s+([\d.]+)")
_SIL_END = re.compile(r"silence_end:\s+([\d.]+)")


@functools.lru_cache(maxsize=1)
def backend_signature() -> tuple[str, str]:
    """(backend, version) that is **installed AND usable at runtime** (FR-E19).

    Not a shallow import (PR #13 review): a tiny real `librosa.load` smoke run
    (a self-generated 50 ms WAV resampled to 8 kHz) exercises the numba JIT
    path. On Python 3.14 an importable-but-broken librosa (numba "no locator
    available" cache failure) is therefore reported as unavailable and aubio
    becomes the fallback — availability is never announced from `import` alone.
    aubio is a C extension: a successful import is a sufficient check.
    """
    try:
        import tempfile
        import wave

        import numpy as np  # lazy: AGENTS.md import rule
        import librosa  # lazy: AGENTS.md import rule

        samples = np.zeros(int(0.05 * 22050), dtype=np.int16)
        with tempfile.TemporaryDirectory() as tmp:
            smoke_path = Path(tmp) / "backend-smoke.wav"
            with wave.open(str(smoke_path), "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(22050)
                handle.writeframes(samples.tobytes())
            librosa.load(str(smoke_path), sr=8000, mono=True)  # forces resample JIT
        return "librosa", str(getattr(librosa, "__version__", "?"))
    except Exception:
        pass
    try:
        import aubio  # lazy: AGENTS.md import rule

        return "aubio", str(getattr(aubio, "version", "?"))
    except ImportError:
        return "none", "?"


def backend_available() -> bool:
    return backend_signature()[0] != "none"


def _fast_fingerprint(path: Path) -> str:
    """Content fingerprint: streaming sha256 of the file bytes (FR-E19).

    Path/size/mtime are NOT identity (PR #13 review): an in-place replacement
    with the same size and restored mtime must invalidate the cache.
    """
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cache_path(cache_dir: Path, fingerprint: str) -> Path:
    backend, version = backend_signature()
    return cache_dir / (
        f"analysis-{fingerprint[:16]}-{ANALYSIS_VERSION}-{backend}-{version}.json")


def _load_cached(path: Path) -> AudioAnalysis | None:
    """Read + validate a cache entry; corrupt/mismatched → miss (never fails)."""
    data = read_json(path)
    if data is None:
        return None
    try:
        analysis = audio_analysis_from_dict(data)
        analysis.validate()
        return analysis
    except (KeyError, TypeError, ValueError, ValidationError):
        return None


# --------------------------------------------------------------------------- #
# FFmpeg probes (T020)
# --------------------------------------------------------------------------- #
def probe_audio_info(path: Path) -> tuple[float, int] | None:
    """(duration_sec, sample_rate) of the audio stream via ffprobe."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=duration,sample_rate", "-of", "json",
         str(path)],
        capture_output=True, text=True)
    try:
        stream = json.loads(proc.stdout)["streams"][0]
        duration = float(stream.get("duration", 0.0))
        rate = int(stream.get("sample_rate", 0))
        if duration > 0 and rate > 0:
            return round(duration, 3), rate
    except (KeyError, IndexError, ValueError, json.JSONDecodeError):
        pass
    return None


def probe_loudness(audio: Path) -> tuple[float | None, float | None]:
    """EBU R128 integrated loudness (LUFS) + true peak (dBTP) via `ebur128`.

    Returns (None, None) when ffmpeg fails or the summary cannot be parsed.
    """
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(audio),
         "-af", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True, text=True)
    if proc.returncode != 0:
        return None, None
    integrated = peak = None
    for line in proc.stderr.splitlines():
        match = _EBUR_I.match(line)
        if match:
            integrated = float(match.group(1))
        match = _EBUR_PEAK.match(line)
        if match:
            peak = float(match.group(1))
    return integrated, peak


def silence_intervals(audio: Path, duration_sec: float,
                      noise_db: float = SILENCE_NOISE_DB,
                      min_dur_sec: float = SILENCE_MIN_DUR_SEC
                      ) -> tuple[tuple[float, float], ...]:
    """All sustained silent spans via `silencedetect` (absolute timestamps).

    Only gaps lasting at least `min_dur_sec` (the filter's `d` parameter) are
    reported; interior pauses shorter than that are intentionally excluded so
    they are preserved (FR-E39 / SC-E35).
    """
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(audio),
         "-af", f"silencedetect=noise={noise_db}dB:d={min_dur_sec}",
         "-f", "null", "-"],
        capture_output=True, text=True)
    starts = [float(m) for m in _SIL_START.findall(proc.stderr)]
    ends = [float(m) for m in _SIL_END.findall(proc.stderr)]
    out: list[tuple[float, float]] = []
    for s, e in zip(starts, ends):
        if s < 0.0 or e <= s or s >= duration_sec:
            continue
        out.append((round(max(0.0, s), 3), round(min(e, duration_sec), 3)))
    return tuple(out)


def _bounds_from_intervals(intervals: tuple[tuple[float, float], ...],
                           duration_sec: float) -> tuple[float, float]:
    """First/last audible moment from leading/trailing gaps (full file)."""
    start, end = 0.0, duration_sec
    edge_tolerance = 0.01   # 10 ms — tighter than a frame; decay tails are audio
    for s, e in intervals:
        if s <= edge_tolerance:
            start = max(start, e)
        if e >= duration_sec - edge_tolerance:
            end = min(end, s)
    if start > end:
        return 0.0, duration_sec
    return round(start, 3), round(end, 3)


def _windowed_bounds(intervals: tuple[tuple[float, float], ...],
                     start_sec: float, end_sec: float) -> tuple[float, float]:
    """Audible bounds *inside* [start_sec, end_sec] from silence spans.

    A silence that touches the window's start shifts the audible start past it;
    a silence at the window's end pulls the audible end in. Silences fully
    interior to the window (including short pauses) are left untouched, so they
    are preserved. A window entirely inside silence falls back to the full
    window (caller keeps the full selected range).
    """
    a, b = start_sec, end_sec
    edge = 0.01
    for s, e in intervals:
        if s <= a + edge:
            a = max(a, min(e, b))
        if e >= b - edge:
            b = min(b, max(s, a))
    if a > b:
        return start_sec, end_sec
    return a, b


def audible_bounds(audio: Path, duration_sec: float,
                   noise_db: float = SILENCE_NOISE_DB,
                   min_dur_sec: float = SILENCE_MIN_DUR_SEC
                   ) -> tuple[float, float]:
    """First/last audible moment via `silencedetect` (leading/trailing gaps).

    Interior silences do not affect the bounds; a fully silent file falls back
    to the full range (conservative, never fabricated).
    """
    intervals = silence_intervals(audio, duration_sec, noise_db=noise_db,
                                  min_dur_sec=min_dur_sec)
    return _bounds_from_intervals(intervals, duration_sec)


def audible_bounds_in_range(analysis: "AudioAnalysis", start_sec: float,
                            end_sec: float) -> tuple[float, float]:
    """Audible bounds *within a selected sub-range* of the source (FR-E39/P1).

    Trims silence that begins the selected range, not only silence at the file's
    edges, so an interior fragment whose cue-in lands in silence is cleaned.
    Falls back to the file-global audible bounds when no per-file silence spans
    were captured (e.g. a degraded analysis).
    """
    if analysis.silence_intervals:
        a, b = _windowed_bounds(analysis.silence_intervals, start_sec, end_sec)
    else:
        a, b = analysis.audible_start_sec, analysis.audible_end_sec
    a = max(start_sec, min(a, end_sec))
    b = min(end_sec, max(b, start_sec))
    if a > b:
        return start_sec, end_sec
    return round(a, 3), round(b, 3)


# --------------------------------------------------------------------------- #
# Pure metrics (T019)
# --------------------------------------------------------------------------- #
def bpm_from_beats(beats: tuple[float, ...], *, floor: float = 90.0,
                   ceiling: float = 180.0) -> float | None:
    """Calculate BPM from the robust median inter-beat interval.

    ``BPM = 60 / seconds_per_beat``. Beat trackers commonly lock to half or
    double tempo, so octave-equivalent candidates are folded into the declared
    musical working range. This keeps 66.26 as 132.52 and 69.84 as 139.68
    instead of displaying the library's half-tempo hypothesis verbatim.
    """
    if floor <= 0 or ceiling <= floor:
        raise ValueError("BPM range must satisfy 0 < floor < ceiling")
    intervals = [b - a for a, b in zip(beats, beats[1:])
                 if math.isfinite(a) and math.isfinite(b) and b > a]
    if not intervals:
        return None
    seconds_per_beat = statistics.median(intervals)
    bpm = 60.0 / seconds_per_beat
    while bpm < floor:
        bpm *= 2.0
    while bpm > ceiling:
        bpm /= 2.0
    return round(bpm, 2)


def normalize_beat_grid(beats: tuple[float, ...], bpm: float
                        ) -> tuple[float, ...]:
    """Expand/decimate a detected grid to agree with its normalized BPM."""
    if len(beats) < 2:
        return beats
    raw = 60.0 / statistics.median(
        b - a for a, b in zip(beats, beats[1:]) if b > a)
    ratio = bpm / raw
    multiplier = round(ratio)
    if multiplier >= 2 and abs(ratio - multiplier) < 0.05:
        expanded: list[float] = []
        for start, end in zip(beats, beats[1:]):
            step = (end - start) / multiplier
            expanded.extend(round(start + step * j, 6)
                            for j in range(multiplier))
        expanded.append(beats[-1])
        return tuple(expanded)
    divisor = round(1.0 / ratio) if ratio > 0 else 1
    if divisor >= 2 and abs(ratio - 1.0 / divisor) < 0.05:
        return tuple(beats[::divisor])
    return beats


def tempo_confidence(beats: tuple[float, ...]) -> float:
    """Beat-grid regularity in [0, 1] — CV of inter-beat intervals.

    A metronomic grid (CV ≈ 0) scores ≈ 1; irregular/sparse beats score low.
    Deterministic heuristic; never fabricated (no beats → 0).
    """
    if len(beats) < 4:
        return 0.0
    intervals = [b - a for a, b in zip(beats, beats[1:])]
    mean = sum(intervals) / len(intervals)
    if mean <= 0:
        return 0.0
    variance = sum((iv - mean) ** 2 for iv in intervals) / len(intervals)
    cv = variance ** 0.5 / mean
    return round(max(0.0, min(1.0, 1.0 - cv * 2.5)), 4)


def waveform_envelope(y, points: int = WAVEFORM_POINTS) -> tuple[float, ...]:
    """Downsampled |amplitude| envelope normalized to [0, 1] (UI waveform).

    Always returns **exactly `min(n, points)`** buckets (PR #13 review): when
    the signal has more samples than `points`, they are packed into `points`
    max-|amplitude| buckets; a shorter signal yields one bucket per sample.
    """
    import numpy as np  # lazy: AGENTS.md import rule

    y = np.asarray(y, dtype=np.float32)
    n = len(y)
    if n == 0:
        return ()
    if n <= points:
        envelope = np.abs(y)
    else:
        # `array_split` distributes the remainder instead of dropping the tail;
        # a transient in the final samples must remain visible in the UI.
        envelope = np.asarray(
            [chunk.max() for chunk in np.array_split(np.abs(y), points)],
            dtype=np.float32,
        )
    peak = envelope.max() if len(envelope) else 0.0
    if peak > 0:
        envelope = envelope / peak
    return tuple(round(float(v), 6) for v in envelope)


def _load_wave(path: Path, sr: int | None) -> "list[float]":
    """Mono float waveform via librosa (aubio fallback for the aubio-only case).

    Any runtime backend failure (e.g. numba JIT errors on Python 3.14) falls
    back instead of crashing — the waveform is best-effort (PR #13 review).
    Video containers (mp4/mov) that soundfile cannot open are decoded to WAV
    via ffmpeg first (T036 E2E).
    """
    from .bpm import _load_librosa_audio  # lazy: optional-dependency chain

    try:
        y, _ = _load_librosa_audio(path, sr)
        return list(y)
    except Exception:
        pass
    try:
        import aubio  # lazy: AGENTS.md import rule

        src = aubio.source(str(path))
        samples: list[float] = []
        while True:
            chunk, read = src()
            samples.extend(float(v) for v in chunk)
            if read < src.hop_size:
                break
        return samples
    except Exception:
        # aubio is a C extension that only decodes WAV/AIFF-style containers:
        # an mp4/mov source raises at open. The waveform is best-effort — a
        # non-decodable container degrades to [] instead of failing the whole
        # per-source analysis (ADR-0008, PR #13 review).
        return []


# --------------------------------------------------------------------------- #
# Main entry (T019 + T021)
# --------------------------------------------------------------------------- #
def _fallback_analysis(path: Path, fingerprint: str, *,
                       duration_sec: float = 0.0,
                       sample_rate: int = 0) -> "AudioAnalysis":
    """FR-E39: on ffprobe/backend failure keep the full range (low confidence)
    instead of raising. The auto cue then uses the selected range as-is, and
    analyze_sources treats a zero-duration result as a non-decodable track.
    """
    return AudioAnalysis(
        duration_sec=duration_sec,
        sample_rate=sample_rate,
        audible_start_sec=0.0,
        audible_end_sec=duration_sec,
        silence_intervals=(),
        backend="none",
        backend_version="",
        source_fingerprint=fingerprint,
        analysis_version=f"{ANALYSIS_VERSION}-none",
    )


def analyze_audio(audio: str | Path, *, cache_dir: str | Path | None = None,
                  sr: int | None = None, start_bpm: float = 90.0,
                  end_bpm: float = 180.0) -> AudioAnalysis:
    """Analyze one source track: deterministic + cached (FR-E19).

    The default BPM prior (90–160, typical music tempo) avoids the
    half/double-tempo lock that a wide 60–200 window invites on metronomic
    click tracks. Raises FileNotFoundError only when the source path itself is
    missing; a failed ffprobe or absent BPM backend degrades to a low-confidence
    full-range analysis (FR-E39) instead of propagating an exception.
    """
    path = Path(audio)
    if not path.is_file():
        raise FileNotFoundError(f"audio file not found: {path}")

    fingerprint = _fast_fingerprint(path)
    if cache_dir is not None:
        cache_path = _cache_path(Path(cache_dir), fingerprint)
        cached = _load_cached(cache_path)
        if cached is not None:
            return cached

    info = probe_audio_info(path)
    if info is None:
        # ffprobe unavailable / unreadable container → keep full range (FR-E39)
        return _fallback_analysis(path, fingerprint)
    duration_sec, sample_rate = info

    backend, backend_version = backend_signature()
    if backend == "none":
        # No BPM backend installed → keep full range, low confidence (FR-E39)
        return _fallback_analysis(path, fingerprint,
                                  duration_sec=duration_sec,
                                  sample_rate=sample_rate)

    # BPM + real beat timestamps (librosa preferred; aubio fallback inside
    # detect_beat_info). A backend that is importable but fails at runtime
    # (e.g. numba JIT errors on Python 3.14) degrades to low confidence —
    # never fabricated, never a hard crash (PR #13 review).
    bpm = None
    beats: tuple[float, ...] = ()
    confidence = 0.0
    beat_info = None
    try:
        beat_info = detect_beat_info(path, sr, start_bpm=start_bpm,
                                     end_bpm=end_bpm, backend=backend)
        if len(beat_info.beats_sec) >= 2:
            bpm = bpm_from_beats(beat_info.beats_sec, floor=start_bpm,
                                 ceiling=end_bpm)
            beats = normalize_beat_grid(beat_info.beats_sec, bpm)
            confidence = tempo_confidence(beats)
    except Exception:
        pass   # backend importable but unusable → low-confidence analysis

    waveform = waveform_envelope(_load_wave(path, sr))
    integrated_lufs, true_peak_dbtp = probe_loudness(path)
    audible_start, audible_end = audible_bounds(path, duration_sec)
    intervals = silence_intervals(path, duration_sec)

    # P003a (FR-E13): key (Krumhansl-Schmuckler over chroma — never
    # librosa.estimate_key), onsets, phrase boundaries and downbeats. Each
    # helper degrades honestly to empty/low-confidence on failure.
    key = KeyEstimate(tonic=None, mode=None, confidence=0.0)
    onsets: tuple[float, ...] = ()
    phrase_boundaries: tuple[float, ...] = ()
    # Rebuild 4/4 downbeats from the normalized grid: if half-tempo detection
    # was expanded, the original every-fourth marker would be two bars apart.
    downbeats: tuple[float, ...] = tuple(
        t for t in beats[::4] if t <= duration_sec + 1e-6)
    if backend == "librosa":
        from .tonal import (
            chroma_mean_from_audio, detect_onsets, detect_phrase_boundaries,
            estimate_key,
        )

        try:
            chroma = chroma_mean_from_audio(path, sr or 22050)
            if chroma is not None:
                key = estimate_key(chroma)
        except Exception:
            pass                      # low-confidence key, never fabricated
        try:
            onsets = tuple(
                t for t in detect_onsets(path, sr or 22050)
                if t <= duration_sec + 1e-6)
        except Exception:
            pass
        try:
            phrase_boundaries = tuple(
                t for t in detect_phrase_boundaries(path, sr or 22050)
                if t <= duration_sec + 1e-6)
        except Exception:
            pass

    analysis = AudioAnalysis(
        duration_sec=duration_sec,
        sample_rate=sample_rate,
        bpm=bpm,
        tempo_confidence=confidence,
        beats_sec=beats,
        downbeats_sec=downbeats,
        onsets_sec=onsets,
        phrase_boundaries_sec=phrase_boundaries,
        waveform=waveform,
        key=key,
        integrated_lufs=integrated_lufs,
        true_peak_dbtp=true_peak_dbtp,
        audible_start_sec=audible_start,
        audible_end_sec=audible_end,
        silence_intervals=intervals,
        backend=backend,
        backend_version=backend_version,
        source_fingerprint=fingerprint,
        analysis_version=f"{ANALYSIS_VERSION}-{backend}-{backend_version}",
    )
    analysis.validate()

    if cache_dir is not None:
        atomic_write(cache_path, audio_analysis_to_dict(analysis))
    return analysis


# --------------------------------------------------------------------------- #
# N-track coordinator (ADR-0008, T024a)
# --------------------------------------------------------------------------- #
def analyze_sources(project: "Project", *,
                    cache_dir: str | Path | None = None
                    ) -> tuple[AudioAnalysis, ...]:
    """Analyze every source track once, cached by content fingerprint.

    ADR-0008/T024a: the MVP mixes the musical audio of N sources — there is no
    separate BGM. Each source is analyzed independently (reusing the cached
    single-file analysis) and the results are aggregated by source identity.

    Raises ValueError when fewer than two sources contain decodable audio.
    """
    from .models import Project as _Project  # local: avoid a heavy import chain

    analyses = []
    for clip in project.sources:
        try:
            analyses.append(analyze_audio(clip.source_path, cache_dir=cache_dir))
        except FileNotFoundError:
            raise
        except (RuntimeError, ValueError):
            # Not decodable as a musical track (no backend, no audio): record a
            # low-confidence placeholder so the ≥2-track check stays honest.
            analyses.append(AudioAnalysis(
                duration_sec=0.0, sample_rate=0, backend="none"))
    decodable = [a for a in analyses
                 if a.duration_sec > 0 and a.sample_rate > 0]
    if len(decodable) < 2:
        raise ValueError(
            "ADR-0008: the automix needs at least two sources with decodable "
            f"musical audio, got {len(decodable)}")
    return tuple(analyses)
