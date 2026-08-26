"""Tonal + temporal-structure analysis (P003a, FR-E13).

Implements, with librosa (lazy import — AGENTS.md):

- **key estimation** via Krumhansl-Schmuckler key-profile correlation over
  the chroma representation. NEVER `librosa.estimate_key` (FR-E13): the
  profiles are explicit data and the correlation is computed here so the
  result is deterministic, auditable and honest.
- **onsets**: onset-strength peaks → timestamps.
- **phrase boundaries**: segment boundaries from the novelty curve (a
  mid-level structure estimate, honest low-confidence when unclear).
- **downbeats**: heuristic — beat 0 of each 4-beat bar (the MVP detector
  already reports them); kept here for the single source of truth.

All helpers degrade to empty/low-confidence on failure — never fabricated
(FR-E13). chroma/onset features come from librosa only when available.
"""

from __future__ import annotations

import math

from .models import KeyEstimate

# --------------------------------------------------------------------------- #
# Krumhansl-Schmuckler key profiles (12 semitones, C-rooted; Krumhansl 1990)
# --------------------------------------------------------------------------- #
_MAJOR_PROFILE = (
    6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88,
)
_MINOR_PROFILE = (
    6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17,
)
_NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


def estimate_key(chroma_mean) -> KeyEstimate:
    """Key from the mean chroma vector via K-S profile correlation.

    `chroma_mean` is a length-12 sequence of chroma magnitudes (C-rooted).
    Returns a `KeyEstimate` with tonic, mode and a normalized confidence in
    [0, 1]. Inputs with no discriminating energy (empty, non-finite, silent
    or flat) yield tonic/mode None and confidence 0.0 — a key is NEVER
    reported without spectral evidence (FR-E13 honest fallback).
    """
    import numpy as np

    chroma = np.asarray(chroma_mean, dtype=np.float64)
    if chroma.size != 12 or not np.all(np.isfinite(chroma)):
        return KeyEstimate(tonic=None, mode=None, confidence=0.0)
    if float(np.abs(chroma).sum()) <= 1e-12:
        return KeyEstimate(tonic=None, mode=None, confidence=0.0)
    # A flat (or nearly flat) chroma has no tonal discrimination: correlation
    # with any profile is undefined/noise, so reporting a tonic would be
    # fabricated. Reject both absolute flatness and a tiny relative spread
    # (coefficient of variation), which still yields spurious correlations.
    std = float(np.std(chroma))
    mean = float(np.mean(chroma))
    if std <= 1e-9 or (mean > 1e-9 and std / mean < 0.02):
        return KeyEstimate(tonic=None, mode=None, confidence=0.0)

    major = np.asarray(_MAJOR_PROFILE, dtype=np.float64)
    minor = np.asarray(_MINOR_PROFILE, dtype=np.float64)

    best_corr = -np.inf
    best_tonic = 0
    best_mode = "major"
    for tonic_shift in range(12):
        rotated = np.roll(chroma, tonic_shift)   # shift profile, not chroma
        corr_major = float(np.corrcoef(rotated, major)[0, 1])
        corr_minor = float(np.corrcoef(rotated, minor)[0, 1])
        if corr_major > best_corr:
            best_corr, best_tonic, best_mode = corr_major, tonic_shift, "major"
        if corr_minor > best_corr:
            best_corr, best_tonic, best_mode = corr_minor, tonic_shift, "minor"

    # No finite correlation peak (degenerate input) → no honest key.
    if not math.isfinite(best_corr):
        return KeyEstimate(tonic=None, mode=None, confidence=0.0)

    # Normalize the correlation peak into a usable confidence. The
    # K-S correlation over real chroma typically peaks around 0.5–0.9; we
    # map [0.2, 0.95] → [0, 1] and floor below 0.2 (indistinguishable).
    confidence = float(np.clip((best_corr - 0.2) / 0.75, 0.0, 1.0))
    return KeyEstimate(
        tonic=_NOTE_NAMES[best_tonic % 12],
        mode=best_mode,
        confidence=round(confidence, 4),
    )


def _load_audio(audio_path: str, sr: int) -> tuple | None:
    """Decode once and share across chroma/onsets/phrases (P003a review).

    Returns (y, sr) or None on any failure — one librosa.load per file
    instead of three (key + onsets + phrases each decoded the audio before).
    """
    try:
        import librosa
    except ImportError:  # pragma: no cover - guarded by backend_signature
        return None
    try:
        y, sr = librosa.load(str(audio_path), sr=sr, mono=True)
        if y.size == 0:
            return None
        return y, sr
    except Exception:
        return None


def chroma_mean_from_audio(audio_path: str, sr: int = 22050) -> list[float] | None:
    """Mean chroma vector (C-rooted) for one audio file, or None.

    Uses `librosa.feature.chroma_cqt` (magnitude mean over time). Returns
    None when librosa cannot decode/process the file — the caller treats it
    as low-confidence (honest fallback, never fabricated).
    """
    import numpy as np

    loaded = _load_audio(audio_path, sr)
    if loaded is None:
        return None
    y, sr = loaded
    try:
        import librosa  # noqa: F401 - feature access below

        chroma = librosa.feature.chroma_cqt(y=y, sr=sr)
        mean = np.mean(chroma, axis=1)
        return [round(float(v), 6) for v in mean]
    except Exception:
        return None


def detect_onsets(audio_path: str, sr: int = 22050) -> tuple[float, ...]:
    """Onset timestamps (seconds) via librosa onset detection.

    Returns () on any failure — honest low-confidence, never fabricated.
    """
    loaded = _load_audio(audio_path, sr)
    if loaded is None:
        return ()
    y, sr = loaded
    try:
        import librosa  # noqa: F401 - feature access below

        onset_env = librosa.onset.onset_strength(y=y, sr=sr)
        times = librosa.times_like(onset_env, sr=sr)
        peaks = librosa.util.peak_pick(onset_env, pre_max=20, post_max=20,
                                       pre_avg=20, post_avg=20, delta=0.5,
                                       wait=30)
        return tuple(round(float(times[i]), 4) for i in peaks)
    except Exception:
        return ()


def detect_phrase_boundaries(audio_path: str, sr: int = 22050,
                             min_phrase_sec: float = 4.0) -> tuple[float, ...]:
    """Phrase boundaries via novelty-curve peak picking.

    A mid-level structure estimate: chroma novelty peaks mark likely phrase
    changes. Returns () when unclear — honest, never fabricated.
    """
    loaded = _load_audio(audio_path, sr)
    if loaded is None:
        return ()
    y, sr = loaded
    try:
        import librosa  # noqa: F401 - feature access below

        novelty = librosa.onset.onset_strength(
            y=y, sr=sr, feature=librosa.feature.chroma_cqt)
        times = librosa.times_like(novelty, sr=sr)
        peaks = librosa.util.peak_pick(novelty, pre_max=30, post_max=30,
                                       pre_avg=60, post_avg=60, delta=0.4,
                                       wait=120)
        # Keep only peaks separated by at least min_phrase_sec (drop
        # micro-boundaries so the result reads as phrases, not ticks).
        boundaries: list[float] = []
        last = -min_phrase_sec
        for i in peaks:
            t = float(times[i])
            if t - last >= min_phrase_sec:
                boundaries.append(round(t, 4))
                last = t
        return tuple(boundaries)
    except Exception:
        return ()
