# ADR-0005: BPM detection, tempo ratio and phase-locked transitions

- **Status**: Accepted
- **Date**: 2026-08-21
- **Related**: ADR-0001 (deterministic Director), ADR-0003 (high-fidelity audio
  path), ADR-0004 (automatic usable clip regions)
- **Product constraint**: all synchronization is automatic; no decks, sync
  buttons or mandatory beat-grid editing
- **MVP applicability**: ADR-0008 requires constant-tempo matching, phase lock
  and linked-media retiming; variable-tempo warping remains post-MVP

## Context

Matching two displayed BPM values does not guarantee a clean musical
transition. Two tracks at 128 BPM still “gallop” or flam when their kicks are
out of phase, their first beats of the bar do not match, or one track drifts
because its tempo is not constant.

The existing design requires beat/downbeat phase error <= 10 ms and caps tempo
correction at 6%, but it does not define:

- the direction of the tempo-ratio calculation;
- which track owns the target tempo;
- the exact source-to-output time mapping;
- how downbeats are anchored at sample precision;
- how variable-tempo drift is corrected across the whole transition;
- what data must be persisted so preview and render cannot disagree.

This ADR closes those gaps while preserving the product's simple workflow:
ingest separate videos, create the automix, preview and render one complete
video.

## Decision

### 1. Detect a beat map, not only an average BPM

`analysis.py` produces ordered beat timestamps from decoded audio. The average
BPM is descriptive metadata; synchronization uses the timestamps and their
confidence.

For beat timestamps `b[0..n]`, local tempo is derived from consecutive
intervals:

```text
local_bpm[i] = 60 / (b[i + 1] - b[i])
```

The analyser also records:

- beat confidence;
- downbeat timestamps and downbeat confidence;
- whether tempo is considered constant or variable;
- the backend and backend version.

`beats[::4]` may be exposed only as a legacy 4/4 heuristic with zero downbeat
confidence. It must never be presented to the planner as a detected downbeat.
When true downbeat detection is unavailable, planning falls back to beat-phase
alignment and records the degradation.

### 2. Make the target tempo policy deterministic

The already-playing/master timeline is the anchor. The incoming segment adapts
to it; the outgoing track is not suddenly retimed at the transition.

- With project background music, its local beat map owns the target tempo.
- Between consecutive retained source-audio tracks, the outgoing track owns the
  target tempo during the overlap.
- A future multi-song soundtrack uses the same outgoing-anchor rule.

This policy minimizes audible processing and avoids a hidden midpoint tempo
that changes both tracks. A future “shared adjustment” strategy requires a new
ADR.

### 3. Define one ratio convention everywhere

The canonical ratio is named `playback_rate`:

```text
playback_rate = target_bpm / source_bpm
```

- `playback_rate > 1`: speed the incoming media up.
- `playback_rate < 1`: slow the incoming media down.
- `playback_rate == 1`: no tempo transformation.

Example:

```text
source = 124 BPM
target = 128 BPM
playback_rate = 128 / 124 = 1.032258...
```

The same value is passed to FFmpeg `atempo` and Pedalboard
`stretch_factor`. Adapter functions for any backend with an inverse convention
must invert internally; no caller may reinterpret the ratio.

The source-to-output mapping around an anchored beat is:

```text
output_time = output_anchor + (source_time - source_anchor) / playback_rate
```

The 6% quality cap therefore means:

```text
0.94 <= playback_rate <= 1.06
```

Ratios outside the cap do not get silently clamped: forcing a wrong tempo would
still drift and would misrepresent the requested correction. The planner uses a
clean downbeat cut or short fade instead.

### 4. Persist sample-accurate anchors and tempo segments

Add frozen contracts using tuples:

```python
@dataclass(frozen=True)
class BeatAnchor:
    source_beat_index: int
    target_beat_index: int
    source_sample: int
    output_sample: int
    is_downbeat: bool


@dataclass(frozen=True)
class TempoSegment:
    source_start_sample: int
    source_end_sample: int
    output_start_sample: int
    output_end_sample: int
    playback_rate: float


@dataclass(frozen=True)
class TempoMatchPlan:
    source_bpm: float
    target_bpm: float
    playback_rate: float
    variable_tempo: bool
    anchors: tuple[BeatAnchor, ...]
    segments: tuple[TempoSegment, ...]
    phase_error_ms: tuple[float, ...]
    confidence: float
    fallback_reason: str | None = None
```

`TransitionPlan` owns one `TempoMatchPlan`. Seconds remain a display/interchange
format; execution uses integer samples at the canonical 48 kHz rate. The same
plan controls audio DSP and linked-video source-time mapping.

### 5. Lock downbeat to downbeat, then verify every beat

For a high-confidence transition the planner:

1. chooses a phrase boundary in the outgoing track;
2. chooses a compatible phrase/downbeat in the incoming track;
3. maps the incoming downbeat sample exactly to the outgoing downbeat sample;
4. applies the tempo mapping;
5. measures every transformed incoming beat against its target beat throughout
   the overlap.

For constant tempo, one anchor and one ratio are sufficient only when the
normalized beat-interval variation is <= 1%. The planner still validates every
beat; it never assumes that equal average BPM implies phase lock.

The phase error for beat `i` is:

```text
phase_error_ms[i] =
    1000 * (mapped_incoming_beat[i] - target_beat[i]) / sample_rate
```

High-confidence beatmatching requires absolute error <= 10 ms for every
validated beat in the overlap. Failed validation selects a safe fallback before
rendering.

### 6. Correct variable tempo with a beat-to-beat time map

If beat intervals vary by more than 1%, a single ratio is not used. For each
paired interval:

```text
playback_rate[i] =
    source_interval_samples[i] / target_interval_samples[i]
```

This is equivalent to local `target_bpm / source_bpm`. Each interval becomes a
`TempoSegment` whose endpoints share exact beat anchors. Adjacent ratios may be
smoothed, but smoothing must preserve the anchored endpoints and the <= 10 ms
phase requirement.

Pedalboard/Rubber Band is the preferred executor for the variable rate curve.
If the selected backend can apply only constant `atempo`, variable-tempo sync is
unsupported: strict mode fails preflight and normal mode uses a cut/fade. It
must not approximate a drifting track with its average BPM.

### 7. Preserve linked A/V synchronization

When incoming audio belongs to a video, the Director applies the same
piecewise source-to-output mapping to video frames:

```text
source_time_for_frame(output_time) = inverse(tempo_map, output_time)
```

Audio is authoritative at sample precision. Video selects the nearest source
frame after applying the inverse map. The resulting A/V error must remain within
one output video frame. Users who require untouched video speed must mute source
audio or disable tempo sync for that clip.

### 8. Prevent low-frequency flamming during overlap

Phase lock prevents timing flams but does not prevent two aligned kicks/basses
from summing. ADR-0003's equal-power crossfade and complementary low-frequency
EQ remain mandatory:

- outgoing low band starts present and fades down;
- incoming low band starts reduced and fades up;
- the exchange crosses once near the musical midpoint;
- final true peak remains <= -1 dBTP.

These envelopes share the same sample clock and `TransitionPlan`; they are not
user-facing DJ controls.

### 9. Fail safely and invisibly

The normal automix exposes no BPM or ratio controls. The planner selects:

- phase-locked beatmatch when beat/downbeat confidence and backend capability
  are sufficient;
- beat-aligned cut when tempo correction exceeds 6%;
- short equal-power fade when beat confidence is low;
- no source-audio mix when the clip is configured mute.

The preview may show a simple warning such as “clean transition used”, never a
requirement to repair the beat grid. Technical details remain available in the
persisted plan and CLI JSON output.

## Agent implementation order

An implementing agent must execute one SDD task per turn and leave the suite
green after every task:

1. Add `BeatAnchor`, `TempoSegment` and `TempoMatchPlan` contracts, persistence
   and validation tests.
2. Extend analysis with local tempo, constant/variable classification and
   honest downbeat confidence; remove heuristic downbeats from new planning.
3. Implement pure ratio, anchor, mapping and phase-error functions with exact
   reciprocal-direction tests.
4. Implement constant-tempo planning and the 6%/confidence fallback policy.
5. Implement beat-to-beat variable-tempo segments and endpoint validation.
6. Add backend capability checks: constant `atempo` versus variable
   Pedalboard/Rubber Band execution.
7. Apply the same inverse tempo map to linked video in the Director.
8. Integrate low-frequency exchange and end-to-end phase/A/V verification.

Do not implement downbeat heuristics, DSP execution and Director mapping in one
task. Do not add manual DJ controls.

## Acceptance criteria

- A 124 BPM source targeting 128 BPM produces `playback_rate` 1.032258 within
  floating-point tolerance, never its reciprocal.
- A 128 BPM source targeting 124 BPM produces `playback_rate` 0.96875.
- Ratios outside `[0.94, 1.06]` select a documented fallback and are not
  clamped.
- High-confidence constant-tempo transitions keep every validated beat within
  10 ms of its target.
- Variable-tempo fixtures use multiple `TempoSegment` values and keep segment
  endpoints phase locked.
- A heuristic `beats[::4]` grid has zero downbeat confidence and cannot claim
  downbeat alignment.
- Repeated planning produces byte-equivalent persisted tempo plans.
- Linked A/V remains synchronized within one output frame.
- Preview and render consume the same `TempoMatchPlan`.
- Low-confidence or unsupported transformations degrade to a clean cut/fade
  without failing the normal automix workflow.

## Consequences

### Positive

- Eliminates reciprocal-ratio bugs and single-anchor drift.
- Transitions align musical phase, not merely displayed BPM values.
- Variable-tempo songs can remain locked throughout the overlap.
- All complexity stays behind the existing one-click automix experience.

### Trade-offs

- Variable-tempo mapping requires a high-quality Rubber Band-capable backend.
- Honest downbeat confidence may produce more conservative fades than the old
  every-fourth-beat heuristic.
- Persisted plans and tests become larger because mappings are sample-accurate.

## Revisit when

- A reliable downbeat/phrase detector changes the confidence model.
- Listening tests justify a genre-specific tempo cap instead of 6%.
- The product adds an explicit multi-song soundtrack model.
- A future mode intentionally retimes both outgoing and incoming tracks toward
  a shared target tempo.
