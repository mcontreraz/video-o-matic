# ADR-0003: High-fidelity audio analysis and automatic mixing

- **Status**: Accepted with distribution license gate
- **Date**: 2026-08-21
- **Related**: ADR-0001 (shared Director and transactional render), ADR-0002
  (PySide6 preview), ADR-0005 (canonical BPM ratio and phase lock)
- **Refined by**: ADR-0005 defines `TempoMatchPlan`, target/source ratio,
  sample anchors and variable-tempo drift correction for sections 5–6
- **MVP applicability**: ADR-0007 includes float mixing, equal-power fades,
  loudness and single final encode; tempo/pitch/key DSP is post-MVP
- **Reference**: Mixxx analyser and key-lock architecture; no Mixxx source code
  is copied
- **Supersedes**: the `librosa.estimate_key`, audio-only BPM sync, peak-only
  normalization, and separate `atempo` / `librosa.pitch_shift` decisions in
  `specs/001-auto-mix-engine/`

## Context

video-o-matic needs cuts and audio transitions that sound intentional rather
than merely landing near a detected beat. The current feature spec proposes:

- a single constant `BeatInfo`;
- `librosa.estimate_key` (which is not a librosa API);
- FFmpeg `atempo` followed separately by `librosa.pitch_shift`;
- audio-only tempo changes for audio that may remain linked to video;
- normalization to a sample peak of -1 dBFS.

Those choices cannot provide a high-fidelity automix. They omit confidence,
variable tempo, downbeat/phrase alignment, integrated loudness and true peak;
they may process the signal twice; and audio-only time stretching can break A/V
sync.

Mixxx demonstrates the useful separation of responsibilities: streaming
analysers for beats, key, waveform, loudness and silence, followed by a playback
engine with independent tempo/pitch scaling. video-o-matic is an offline video
compiler, not a live DJ application, so it adopts those concepts without
embedding Mixxx or copying its GPL source.

In this ADR, **purity** means preserving the source signal as far as practical:
sample-accurate timing, the smallest justified tempo/key correction, float
processing, no lossy intermediate encoding, controlled loudness and a single
final lossy encode.

## Decision

### 1. Separate analysis, planning and rendering

The audio path has three layers:

1. `analysis.py` measures immutable facts and confidence from each audio asset.
2. `mix_planner.py` is a pure, deterministic function that produces a persisted
   `TransitionPlan`; it performs no decoding or DSP.
3. `audio.py` executes that plan. `renderer.Director` remains the sole
   orchestrator shared by preview and final render.

Analysis results are cached atomically using the source content fingerprint,
analysis schema version and backend version. A cache result from another
backend/version must not be silently reused.

### 2. Expand the frozen data contracts

Add these frozen dataclasses to `models.py`; use tuples, not mutable lists:

```python
@dataclass(frozen=True)
class KeyEstimate:
    tonic: str | None
    mode: str | None
    confidence: float


@dataclass(frozen=True)
class AudioAnalysis:
    duration_sec: float
    sample_rate: int
    bpm: float | None
    tempo_confidence: float
    beats_sec: tuple[float, ...]
    downbeats_sec: tuple[float, ...]
    onsets_sec: tuple[float, ...]
    phrase_boundaries_sec: tuple[float, ...]
    waveform: tuple[float, ...]
    key: KeyEstimate
    integrated_lufs: float | None
    true_peak_dbtp: float | None
    audible_start_sec: float
    audible_end_sec: float
    backend: str
    backend_version: str


@dataclass(frozen=True)
class TransitionPlan:
    outgoing_index: int
    incoming_index: int
    outgoing_start_sec: float
    incoming_start_sec: float
    duration_sec: float
    duration_bars: int
    tempo_match: "TempoMatchPlan"  # defined normatively by ADR-0005
    pitch_shift_semitones: float
    gain_out_db: float
    gain_in_db: float
    curve: str
    confidence: float
    notes: tuple[str, ...] = ()
```

`BeatInfo` may remain as a compatibility view, but new planning consumes
`AudioAnalysis`. Persisted project fields receive tolerant defaults and a
schema-version migration.

### 3. Use librosa as the default analyser; Essentia is optional

The default, redistributable analysis backend uses lazy imports of librosa and
numpy. It computes:

- onset envelope, BPM and beat positions;
- a beat map from actual timestamps rather than assuming constant tempo;
- downbeats/phrases with an explicit confidence value;
- chroma followed by an in-project, unit-tested major/minor key-profile
  correlation algorithm; never call `librosa.estimate_key`;
- a downsampled waveform envelope;
- audible start/end and silence regions.

Essentia may be added behind the same analyser protocol for installations whose
license permits it. It is never a mandatory import or silent runtime
requirement. Aubio remains a BPM-only last fallback; missing key/downbeat data
must be represented as unavailable with low confidence, not fabricated.

Loudness and true peak are measured with FFmpeg `ebur128`/`loudnorm` or an
equivalent tested EBU R128 implementation. Sample peak dBFS and true peak dBTP
must not be treated as interchangeable.

### 4. Use Pedalboard/Rubber Band for the preferred DSP path

The preferred offline transformation is
`pedalboard.time_stretch(..., high_quality=True)` because it exposes independent
tempo and pitch controls backed by Rubber Band. Tempo and pitch correction are
combined in **one call**:

```python
result = time_stretch(
    audio_float32,
    samplerate=48_000,
    stretch_factor=plan.tempo_match.playback_rate,
    pitch_shift_in_semitones=plan.pitch_shift_semitones,
    high_quality=True,
    transient_mode="crisp",
    retain_phase_continuity=True,
    preserve_formants=True,
)
```

The import occurs inside the executing function. `pedalboard`, Essentia,
librosa, numpy and all other heavy/optional packages remain absent from module
top level, preserving import-safe CLI/model usage.

Backend selection is explicit and observable:

1. Pedalboard/Rubber Band high quality.
2. FFmpeg `rubberband` filter when detected.
3. FFmpeg `atempo` for tempo-only correction.
4. No transformation, with a warning, when no backend can satisfy the plan.

Pitch correction must never silently fall back to a duration-changing
`asetrate` operation. Strict render mode fails before rendering if the selected
quality cannot be honored; best-effort mode records the degradation in the
render result.

### 5. Keep separate sample and frame clocks

Audio timing uses integer sample positions at a canonical 48 kHz processing
rate. Video timing uses integer frame positions at the export profile FPS.
Seconds are an interchange representation, not the internal authority.

- Beat/downbeat alignment and audio fades are rounded once to sample indices.
- Visual cuts are rounded independently to the nearest video frame.
- The planner records the rounding decisions so preview and render reproduce
  them exactly.

When source audio is linked to a video clip, `tempo_match.playback_rate` and its
piecewise map apply to the
**linked media segment**, not only its audio. The Director maps output time back
to source video time with the same ratio. `harmonize_to_key` may change pitch
without changing duration. A user who wants untouched video timing must mute
the clip audio or disable tempo sync for that clip.

### 6. Plan conservative, phrase-aware transitions

For each transition, the planner evaluates candidates in this order:

1. intro/outro audible regions;
2. phrase boundary alignment, preferring 8/16/32-bar sections;
3. downbeat-to-downbeat alignment;
4. minimum beat-phase error;
5. compatible key with sufficient confidence;
6. continuous loudness/energy;
7. minimum DSP cost.

Tempo correction is capped at 6% by default. Pitch correction is capped at two
semitones and is disabled when key confidence is below the configured threshold.
An uncertain analysis chooses a clean cut or short equal-power fade rather than
forcing a false beatmatch. Planning is deterministic: identical inputs,
settings and backend versions produce the same plan.

The ratio convention, master-target policy, downbeat anchoring and beat-to-beat
variable-tempo mapping are normative in ADR-0005; this ADR does not define a
second tempo convention.

### 7. Mix in float and encode lossily once

The internal master is interleaved PCM float32 at 48 kHz. The audio engine:

- decodes each source once;
- performs at most one combined tempo/pitch transformation per segment;
- applies an equal-power audio crossfade by default;
- uses complementary low-frequency EQ envelopes during overlapping musical
  tracks to avoid bass/kick summation;
- applies gain from integrated loudness, not per-track peak normalization;
- preserves dynamics and applies a final true-peak ceiling of -1 dBTP;
- targets -14 LUFS integrated by default, configurable per export profile;
- writes lossless PCM only when an intermediate file is unavoidable;
- encodes AAC exactly once during the final FFmpeg mux.

Visual transition curves remain independent from audio curves, but both are
owned by the same `TransitionPlan` and Director timeline.

### 8. License gate

Pedalboard is GPLv3 and bundles GPL components including JUCE, Rubber Band and
FFTW. Essentia is AGPLv3 unless separately licensed. Therefore:

- development and tests may use these backends;
- packaging or distribution must not include them until the project's chosen
  license is confirmed compatible or the necessary commercial licenses exist;
- `python -m videoomatic doctor` reports backend availability and license mode;
- a distributable non-GPL build must keep these backends optional and select a
  legally compatible implementation;
- this ADR is architectural guidance, not legal advice; the release owner must
  approve the dependency set.

No Mixxx implementation code is copied. Its GPLv2-or-later repository is used
only as an architectural reference.

## Agent implementation order

An implementing agent must keep one executable SDD task per turn and leave the
suite green after every task:

1. Amend `spec.md`, `data-model.md`, `research.md`, `plan.md`, `tasks.md` and
   `quickstart.md` to reference this ADR and remove superseded behavior.
2. Add the frozen analysis/plan contracts plus tolerant persistence and tests.
3. Add the analyser protocol, deterministic librosa backend, key-profile
   estimator, EBU R128 probe and synthetic tests.
4. Add audio-backend capability detection and expose it through `doctor`.
5. Add `mix_planner.py` with conservative phrase/downbeat/key scoring and pure
   unit tests.
6. Add the Pedalboard combined transform and explicit fallback chain, with
   tempo, pitch, duration, phase-continuity and failure-mode tests.
7. Implement float32 equal-power/EQ/loudness mixing and true-peak verification.
8. Integrate the persisted plan into `Director.preview_frame` and render,
   including linked A/V time mapping.
9. Run end-to-end acceptance with synthetic clicks/tones and a small licensed
   music corpus; inspect the final files with `ffprobe` and EBU R128 analysis.

Do not fold these steps into one change. Do not start DSP implementation while
the timeline and data-contract amendments are incomplete.

## Acceptance criteria

- Heavy dependencies are imported only inside functions.
- Repeated analysis and planning are deterministic and cache-versioned.
- Beat/downbeat transition phase error is <= 10 ms when confidence is high.
- Requested tempo is within 1%; pitch drift is <= 10 cents when pitch is held.
- Requested pitch shift is within 10 cents; duration drift is <= one audio
  block when tempo is held.
- Linked A/V remains synchronized within one output video frame.
- No intermediate lossy audio encode occurs.
- Final integrated loudness is within 0.5 LU of target and true peak does not
  exceed -1 dBTP.
- Strict mode never silently degrades the selected DSP backend.
- Preview and final render consume the same persisted `TransitionPlan`.

## Consequences

### Positive

- Higher-quality tempo/key correction with fewer signal-processing passes.
- Musical transitions become phrase-, phase-, key- and loudness-aware.
- Sample-accurate audio no longer depends on video FPS rounding.
- Analysis and planning remain deterministic, testable and reusable by CLI and
  GUI.

### Trade-offs

- Analysis and offline high-quality stretching cost more CPU and startup time.
- The analysis cache and schema migrations add implementation complexity.
- Pedalboard and Essentia introduce material licensing constraints.
- True phrase/downbeat detection is probabilistic; confidence and safe fallback
  behavior become part of the product contract.

## Revisit when

- A compatible, measurably better beat/downbeat/key backend becomes available.
- The product requires real-time live DJ mixing rather than offline compilation.
- Distribution licensing excludes all Rubber Band/Pedalboard paths.
- Listening tests show that the default 6% tempo or two-semitone pitch limits
  should be genre-specific.
