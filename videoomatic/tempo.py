"""Constant-tempo phase math and retiming plan (ADR-0005, T024b/T026).

Pure functions — no ffmpeg here (the atempo *executor* lives in `audio.py`,
T026). The canonical ratio is ALWAYS `playback_rate = target_bpm / source_bpm`
(ADR-0005 §3); callers never invert it. Sample-accurate anchors use the
canonical 48 kHz master clock (ADR-0003 §7).

MVP scope (ADR-0008): constant-tempo beatmatch within the 6% policy with every
overlap beat measured at `<= 10 ms` absolute phase error. Anything else is an
honest fallback (clean cut / very short fade) — never a labelled beatmatch.
"""

from __future__ import annotations

from .models import BeatAnchor, TempoMatchPlan, TempoSegment

SAMPLE_RATE = 48000
RATE_MIN = 0.94                      # ADR-0005 §3: 6% quality cap
RATE_MAX = 1.06
CONSTANT_VARIATION = 0.01           # normalized interval variation <= 1% → constant
MAX_PHASE_ERROR_MS = 10.0           # ADR-0005 §5: every overlap beat <= 10 ms
MIN_TEMPO_CONFIDENCE = 0.5


def playback_rate(target_bpm: float, source_bpm: float) -> float:
    """The single ratio convention: `target / source` (never inverted)."""
    return target_bpm / source_bpm


def is_constant_tempo(beats: tuple[float, ...],
                      tolerance: float | None = None,
                      quantization_sec: float = 128.0 / 22050.0) -> bool:
    """Normalized inter-beat interval variation → constant tempo.

    The gate is detection-aware (T026): beat timestamps are quantized to the
    analyzer hop (`quantization_sec`), which inflates the measured interval
    variation by up to `2 * quantization / interval`. A track is constant when
    the measured CV is within that detection floor — otherwise the 10 ms phase
    gate could never be met by any real (quantized) analysis.
    """
    if len(beats) < 3:
        return True
    intervals = [b - a for a, b in zip(beats, beats[1:])]
    mean = sum(intervals) / len(intervals)
    if mean <= 0:
        return True
    variance = sum((iv - mean) ** 2 for iv in intervals) / len(intervals)
    cv = (variance ** 0.5) / mean
    floor = (CONSTANT_VARIATION if tolerance is not None
             else max(CONSTANT_VARIATION, 2.0 * quantization_sec / mean))
    return cv <= floor


def map_beat(source_beat: float, source_anchor: float, output_anchor: float,
             rate: float) -> float:
    """ADR-0005 §3: `output = anchor + (source − anchor) / rate`."""
    return output_anchor + (source_beat - source_anchor) / rate


def phase_errors_ms(source_beats: tuple[float, ...],
                    target_beats: tuple[float, ...],
                    source_anchor: float, output_anchor: float, rate: float,
                    sr: int = SAMPLE_RATE) -> tuple[float, ...]:
    """Phase error of every (k-th) transformed source beat vs its target.

    `phase_error_ms[i] = 1000 * (mapped[i] − target[i]) / sr` (ADR-0005 §5).
    Errors are paired by index over the overlap window.
    """
    errors = []
    for k, beat in enumerate(source_beats):
        if k >= len(target_beats):
            break
        mapped = map_beat(beat, source_anchor, output_anchor, rate)
        errors.append(round(1000.0 * (mapped - target_beats[k]) / sr, 4))
    return tuple(errors)


def _fallback(source_bpm: float, target_bpm: float,
              reason: str) -> TempoMatchPlan:
    """Honest clean-cut fallback: rate 1.0, no anchors, reason recorded."""
    return TempoMatchPlan(
        source_bpm=source_bpm or 0.0, target_bpm=target_bpm or 0.0,
        playback_rate=1.0, variable_tempo=False, anchors=(),
        segments=(), phase_error_ms=(), confidence=0.0,
        fallback_reason=reason)


def build_tempo_match(source, target, in_start: float, boundary_sec: float,
                      td_sec: float, *, sr: int = SAMPLE_RATE) -> TempoMatchPlan:
    """Plan the incoming→outgoing retiming for one transition (T024b).

    ADR-0005 §5: anchor the first incoming beat inside the overlap window to
    the first outgoing beat there, then validate EVERY transformed beat in the
    window (`<= 10 ms`). Any failure — missing BPM, ratio outside 6%, low
    confidence, variable tempo, phase error — produces an honest fallback.

    `in_start` is the incoming clip's media offset (range/clip start); beats
    are file-timeline seconds. For sources whose file timeline maps 1:1 onto
    the master (offset 0), the mapping is exact; otherwise the phase validation
    is the guard and falls back when misaligned.
    """
    source_bpm = source.bpm
    target_bpm = target.bpm
    if not source_bpm or not target_bpm:
        return _fallback(source_bpm, target_bpm, "missing source or target BPM")
    rate = playback_rate(target_bpm, source_bpm)
    if not (RATE_MIN <= rate <= RATE_MAX):
        return _fallback(
            source_bpm, target_bpm,
            f"ratio {rate:.4f} outside the 6% policy ({RATE_MIN}..{RATE_MAX})")
    if (source.tempo_confidence < MIN_TEMPO_CONFIDENCE
            or target.tempo_confidence < MIN_TEMPO_CONFIDENCE):
        return _fallback(source_bpm, target_bpm, "low tempo confidence")
    if not is_constant_tempo(source.beats_sec, quantization_sec=128.0 / 22050.0):
        return _fallback(source_bpm, target_bpm,
                         "incoming tempo not constant (variable-tempo unsupported)")

    window_start = boundary_sec - td_sec / 2.0
    window_end = boundary_sec + td_sec / 2.0
    # Incoming beats whose OUTPUT position falls inside the window:
    # file_beat b lands at output `boundary + (b − in_start)`.
    def in_window(b: float) -> bool:
        out = boundary_sec + (b - in_start)
        return window_start <= out <= window_end

    source_window = [b for b in source.beats_sec if in_window(b)]
    target_window = [b for b in target.beats_sec
                     if window_start <= b <= window_end]
    if not source_window or not target_window:
        return _fallback(source_bpm, target_bpm, "no beats in the overlap window")

    source_anchor = source_window[0]
    output_anchor = target_window[0]
    errors = phase_errors_ms(tuple(source_window), tuple(target_window),
                             source_anchor, output_anchor, rate, sr)
    if any(abs(e) > MAX_PHASE_ERROR_MS for e in errors):
        return _fallback(
            source_bpm, target_bpm,
            f"phase error > {MAX_PHASE_ERROR_MS:.0f} ms "
            f"(worst {max(abs(e) for e in errors):.1f} ms)")

    anchors = (BeatAnchor(
        source_beat_index=0, target_beat_index=0,
        source_sample=int(round((source_anchor - in_start) * sr)),
        output_sample=int(round(output_anchor * sr)),
        is_downbeat=False),)
    segments = (TempoSegment(
        source_start_sample=0,
        source_end_sample=int(round(max(source.duration_sec - in_start, 0.0)
                                    * sr)),
        output_start_sample=int(round(window_start * sr)),
        output_end_sample=int(round(window_end * sr)),
        playback_rate=rate),)
    return TempoMatchPlan(
        source_bpm=source_bpm, target_bpm=target_bpm, playback_rate=rate,
        variable_tempo=False, anchors=anchors, segments=segments,
        phase_error_ms=errors,
        confidence=round(min(source.tempo_confidence, target.tempo_confidence),
                         4),
        fallback_reason=None)


# --------------------------------------------------------------------------- #
# Linked A/V mapping (ADR-0005 §7, T027)
# --------------------------------------------------------------------------- #
def source_time_for_frame(output_time: float, tempo_match: TempoMatchPlan,
                          sr: int = SAMPLE_RATE) -> float:
    """Inverse tempo map: the source media time for an output frame time.

    Audio is authoritative at sample precision; video picks the nearest source
    frame through this map (ADR-0005 §7). A fallback plan (no anchors) returns
    the identity — no retiming.
    """
    if not tempo_match.anchors or tempo_match.playback_rate == 1.0:
        return output_time
    anchor = tempo_match.anchors[0]
    out_anchor_sec = anchor.output_sample / sr
    src_anchor_sec = anchor.source_sample / sr
    return src_anchor_sec + (output_time - out_anchor_sec) * tempo_match.playback_rate


def nearest_frame_time(source_time_sec: float, fps: float) -> float:
    """Timestamp of the video frame closest to `source_time_sec`."""
    return round(source_time_sec * fps) / fps


def av_error_frames(output_time: float, tempo_match: TempoMatchPlan,
                    fps: float, sr: int = SAMPLE_RATE) -> float:
    """A/V error in output frames after nearest-frame selection (T027)."""
    source = source_time_for_frame(output_time, tempo_match, sr)
    return abs(source - nearest_frame_time(source, fps)) * fps
