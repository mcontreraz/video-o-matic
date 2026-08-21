# ADR-0004: Automatic selection of usable clip regions

- **Status**: Accepted
- **Date**: 2026-08-21
- **Related**: ADR-0001 (Director and deterministic render), ADR-0003
  (analysis/planning separation)
- **Product constraint**: ingest separate videos → automix → render one complete
  video; no editor expertise required
- **Applied by**: `specs/001-auto-mix-engine/` Phase A, FR-E23..E26 and
  SC-E20..E24
- **MVP applicability**: ADR-0007 requires one usable range per source and fixed
  override; multiple alternatives and “another moment” are post-MVP

## Context

The current product model takes `duration_sec` from each source beginning at
`start_offset_sec`, whose default is zero. This makes the simplest workflow
produce weak results when a video begins with black frames, silence, a frozen
camera, a fade-in or an unrepresentative shot. Requiring the user to scrub and
set an offset for every input would improve output but would turn video-o-matic
into a manual editor.

The highest-impact improvement with the smallest user-facing cost is to analyse
each ingested video and select a strong, safe range automatically. The feature
must remain invisible by default: the user adds videos and asks for an automix.
Manual offsets remain an explicit override, not a required step.

This decision adds lightweight signal analysis and deterministic range
selection. It does not add semantic video understanding, generative AI, face
recognition, subject tracking or a manual NLE timeline.

## Decision

### 1. Add facts, candidates and decisions as separate contracts

Add frozen dataclasses to `models.py`. All collections use tuples so the
contracts are deeply immutable.

```python
@dataclass(frozen=True)
class ClipRegion:
    start_sec: float
    end_sec: float
    visual_score: float
    audio_score: float
    stability_score: float
    confidence: float
    reasons: tuple[str, ...] = ()

    @property
    def duration_sec(self) -> float:
        return self.end_sec - self.start_sec


@dataclass(frozen=True)
class ClipAnalysis:
    source_fingerprint: str
    analyzer_version: str
    duration_sec: float
    audible_start_sec: float
    audible_end_sec: float
    visual_start_sec: float
    visual_end_sec: float
    scene_boundaries_sec: tuple[float, ...]
    motion_envelope: tuple[float, ...]
    sharpness_envelope: tuple[float, ...]
    luminance_envelope: tuple[float, ...]
    audio_energy_envelope: tuple[float, ...]
    regions: tuple[ClipRegion, ...]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class SelectedClipRange:
    clip_index: int
    start_sec: float
    duration_sec: float
    automatic: bool
    candidate_index: int
    score: float
    reasons: tuple[str, ...] = ()
```

`ClipAnalysis` stores observations and ranked candidates; it does not decide the
timeline. `mix_planner.py` chooses `SelectedClipRange` values and stores them in
the deterministic automix plan consumed by `Director`.

### 2. Preserve a simple and backward-compatible project model

`ClipConfig.start_offset_sec` remains a float to avoid a sentinel with ambiguous
persistence semantics. Add:

```python
selection_mode: str = "auto"  # auto | fixed
```

Rules:

- New projects created by the CLI/GUI use `selection_mode="auto"`.
- Setting an offset explicitly in the GUI or project JSON sets `fixed`.
- Version-1 projects without `selection_mode` migrate to `fixed`, preserving
  their existing offsets and output.
- `fixed` always wins over automatic analysis.
- `duration_sec` remains the requested output duration; automatic selection
  changes only the source range.

The normal GUI does not expose scores or analysis controls. It may show the
selected thumbnail and an optional “choose another moment” action after preview.
Advanced users retain an offset field under details.

### 3. Analyse sparsely and cheaply at ingest time

Create `clip_analysis.py`. It probes metadata once, then samples low-resolution
frames and mono audio without decoding the full-resolution video into memory.
Optional/heavy dependencies (`cv2`, optional audio libraries) are imported
inside functions only. **numpy is a core dependency** (requirements.txt) and is
imported at module level — explicit decision recorded in PR #2.

The first implementation uses explainable signals:

- **black/near-black rejection**: mean luminance and dark-pixel ratio;
- **overexposure rejection**: clipped highlight ratio;
- **freeze/static rejection**: frame-difference motion energy;
- **blur penalty**: variance of the Laplacian on sampled frames;
- **scene boundaries**: histogram or structural frame difference;
- **audio activity**: RMS/onset envelope when source audio exists;
- **audible/visual bounds**: earliest and latest sustained usable samples;
- **decode health**: missing/corrupt samples become warnings and reduce
  confidence.

Defaults:

- analysis video size: at most 320 pixels on the long edge;
- regular sampling interval: 250 ms;
- denser sampling within 500 ms of a possible boundary;
- mono audio analysis at a reduced analysis sample rate;
- bounded arrays proportional to media duration, never full video frames.

FFmpeg remains the portable decoder/probe. OpenCV is used only for per-sample
metrics and remains a lazy dependency. No model download or network request is
permitted.

### 4. Generate only ranges that can satisfy the requested duration

For a requested duration `D`, a candidate range must:

- fit completely inside the source;
- stay inside sustained visual bounds;
- avoid known corrupt spans;
- contain at most a configurable fraction of black/frozen samples;
- leave enough decode margin to extract exactly `D` at the target FPS.

Candidate starts come from:

1. strong scene boundaries;
2. sustained motion/activity rises;
3. audio onsets when clip audio matters;
4. a regular fallback grid.

The range end is `start + D`; selection must not silently shorten a clip. If the
source cannot fit `D`, normal project validation fails before planning, as it
does for a fixed range.

### 5. Use deterministic, conservative scoring

Each candidate receives normalized scores in `[0, 1]`. The default total score
is:

```text
0.35 visual activity
+ 0.20 sharpness/exposure quality
+ 0.15 scene-boundary quality
+ 0.15 audio activity (redistributed when no audio)
+ 0.15 temporal stability
- hard exclusion penalties
```

“Temporal stability” rewards a range whose quality persists for the entire
requested duration; it does not reward a static image. Exact weights and
thresholds are versioned constants, not hidden mutable preferences.

Tie-breaking is stable:

1. higher total score;
2. higher confidence;
3. earlier start time.

There is no randomness in the default automix. A future “regenerate” action may
choose the next ranked non-overlapping region, but it must record that candidate
index in the plan so preview and render remain identical.

### 6. Treat the soundtrack as the timeline anchor, not a selection burden

`ClipAnalysis` finds good content inside each source independently. The automix
planner then places the selected ranges on the master music beat/phrase grid
from ADR-0003.

- Video selection never requires the source clip to have BPM or musical key.
- When source audio is muted, audio metrics are advisory and their weight is
  redistributed to visual metrics.
- When source audio is retained, onset/activity can influence selection, but
  linked A/V transformations still follow ADR-0003.
- Beat snapping changes the master timeline placement, not the selected source
  range, unless a new planning pass explicitly selects another ranked region.

This separation keeps silent phone footage, dialogue and music-video footage
usable in the same project.

### 7. Cache analysis atomically and invalidate it correctly

Cache `ClipAnalysis` by:

- canonical source identity plus size and modification time for the fast key;
- a content fingerprint for confirmation;
- analyser schema/version;
- sampling configuration version.

Writes use the existing atomic JSON persistence pattern. Cache corruption is a
miss, never a project-load failure. Moving a file without changing its content
may reuse confirmed analysis. Changing the file or analyser version forces a
new analysis.

Ingest may analyse clips in parallel using `hardware.detect().parallel_workers`,
but results are ordered by original clip index. Progress reports
`probing → analysing → planning → ready` without exposing DSP terminology.

### 8. Always provide a safe fallback

Automatic selection must not make simple projects fragile:

- If analysis is unavailable, choose the earliest range that passes metadata
  and duration validation.
- If every candidate has low confidence, choose the earliest non-black usable
  range and add a plan warning.
- If even that cannot be established, fall back to `0.0` only when the source
  can fit the requested duration.
- Strict analysis mode may fail on low confidence for tests or professional
  workflows; normal GUI/CLI automix uses best effort.

The fallback and its reason are persisted in `SelectedClipRange`. There is no
silent divergence between preview and render.

## User experience

The default workflow remains:

```text
Add videos → Create automix → Preview → Render
```

During ingest, each clip shows only a small progress state and then its selected
thumbnail. After preview the user may:

- accept the automatic selection;
- choose “another moment”, which advances to the next ranked region;
- open details and set a fixed offset.

There are no mandatory waveform, BPM, key, scene-score or threshold controls.

## Agent implementation order

An implementing agent must execute one SDD task per turn and leave the suite
green after every task:

1. Amend the active feature spec, data model, research, plan, tasks and
   quickstart to reference this ADR and distinguish analysis from selection.
2. Add the frozen contracts, `selection_mode`, schema migration and persistence
   tests; existing v1 projects must remain fixed-offset.
3. Add pure metric/scoring functions with synthetic numpy-frame tests; keep all
   heavy imports lazy.
4. Add sparse FFmpeg sampling and `ClipAnalysis` cache with synthetic media
   tests for black lead-in, freeze, blur, motion and missing audio.
5. Add deterministic candidate generation/ranking and fallback tests.
6. Integrate `SelectedClipRange` into the automix plan and Director source-time
   mapping; verify preview equals render.
7. Add background ingest progress to CLI/GUI without exposing analysis controls.
8. Run acceptance on a small, redistributable corpus and document threshold
   tuning without changing product defaults ad hoc.

Do not combine analysis implementation and Director integration in one task.
Do not introduce ML models during these steps.

## Acceptance criteria

- New projects automatically select ranges; migrated v1 projects retain their
  exact offsets.
- A source with a black or frozen lead-in selects a later usable region when one
  can fit the requested duration.
- A manual fixed offset always overrides analysis.
- Selected ranges fit completely inside the source and retain the requested
  duration within one output frame.
- Same file, configuration and analyser version produce byte-equivalent JSON
  analysis and the same selected range.
- Analysis memory is bounded and never retains full-resolution video frames.
- Corrupt/missing caches recover by reanalysis.
- Analysis failure still produces a valid fallback plan when the source fits.
- Preview and render use the identical persisted `SelectedClipRange`.
- Module imports remain safe without OpenCV or audio-analysis packages (numpy
  is a core dependency — PR #2).

## Consequences

### Positive

- Default automixes avoid dead, black, frozen or low-quality openings.
- Output quality improves without adding mandatory user decisions.
- Ranked alternatives support a simple “another moment” action.
- Explainable metrics, deterministic scoring and cache versioning make the
  result testable and reproducible.

### Trade-offs

- Ingest takes longer on first use, although sparse analysis and caching bound
  the cost.
- Heuristic visual quality is not semantic importance; an active shot is not
  necessarily the story's most meaningful shot.
- Thresholds require a representative licensed test corpus and versioned
  tuning.

## Revisit when

- Users consistently reject technically good but semantically irrelevant
  ranges; evaluate an optional on-device semantic scorer behind the same
  protocol.
- Smart subject reframing becomes a requirement.
- Multiple highlights per long source are required instead of one selected
  range per `ClipConfig`.
- Analysis time exceeds the ingest UX budget on target hardware.
