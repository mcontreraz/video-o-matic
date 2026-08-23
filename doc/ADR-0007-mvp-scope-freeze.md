# ADR-0007: MVP scope freeze — one-click automatic music video

- **Status**: Superseded by ADR-0008 for the MVP audio/product contract
- **Date**: 2026-08-21
- **Related**: ADR-0001 (core), ADR-0002 (GUI), ADR-0003 (audio quality),
  ADR-0004 (usable clip regions), ADR-0005 (tempo/phase lock), ADR-0006 (overlays)
- **Release gate**: only items explicitly marked MVP in this ADR and the active
  task list block the first usable release

> Historical decision: the single-BGM policy below is no longer active. ADR-0008
> restores N-track musical automix as the defining MVP and removes BGM from the
> product flow. The still-valid visual/GUI/output constraints are carried forward
> by the active spec and task list.

## Context

The architecture now covers high-fidelity DJ-style synchronization, automatic
clip-region selection, variable-tempo mapping, key analysis and multiple DSP
backends. Those decisions make the engine scalable, but implementing all of them
before producing one complete video would turn the MVP into a research program.

The product essence is narrower:

```text
ingest separate videos → automatic mix → preview → render one complete video
```

The user must not need to understand BPM, key, decks, pitch, phase or codec
settings. This ADR freezes the smallest release that demonstrates that essence
without invalidating the later architecture.

## MVP user contract

### Required inputs

- Two or more local video files.
- Optional single background-music file.
- Optional text, logo and intro/outro voice-over.
- Optional total-duration choice; `auto` is the default.
- Output selection: horizontal, vertical or both; both is the default.

### Default duration policy

The UI never requires per-clip durations. Internally `ClipConfig.duration_sec`
remains available, but the project builder assigns it automatically.

- Default shot duration is 5 seconds, adjusted to a nearby BGM beat when safe.
- `auto` target duration is the lesser of:
  - usable BGM duration when BGM exists; and
  - the sum of one usable selected range per source.
- An explicit total-duration request is capped by available one-range-per-source
  footage and BGM duration. The MVP does not repeat clips or select multiple
  highlights from one source.
- Without BGM, total duration is the sum of the automatically assigned shots.

This policy keeps one `SelectedClipRange` per `ClipConfig`. Full-song filling,
clip repetition and multiple highlights are post-MVP.

### Default audio policy

- With BGM: BGM is the only musical/timing anchor; source-video audio is muted
  by default. VO may be mixed with ducking.
- Without BGM: source audio is retained in clip order without tempo or pitch
  transformation.
- A clip's incidental audio must never become the BPM anchor when BGM exists.
- Final audio targets -14 LUFS integrated and <= -1 dBTP; AAC is encoded once.

## In scope for MVP

### Ingest and selection

- Validate and probe all local sources.
- Sparse, deterministic clip analysis using black/exposure, freeze/motion and
  basic sharpness.
- Select one complete usable range per source.
- Manual fixed offset remains an optional override.
- Atomic analysis cache and safe earliest-usable→0 fallback.

Scene semantics, audio-driven highlight scoring and “choose another moment” are
not release gates.

### Music analysis and planning

- One BGM file maximum.
- Detect average BPM and real beat timestamps with confidence.
- Use BGM beats to place visual cuts.
- When confidence is low or no BGM exists, use deterministic time-based cuts.
- Do not claim downbeat, phrase, key or tempo synchronization unless actually
  implemented and validated.

ADR-0005 remains the future contract for source-audio/song beatmatching. The MVP
does **not** stretch source media to match BPM; therefore it cannot drift or
gallop from overlapping musical source tracks because they are muted when BGM
is present.

### Video composition

- Exact streaming trim at constant output FPS.
- Deterministic sequential timeline.
- `cut` and `crossfade` transitions.
- Global fade-in/fade-out.
- Text and alpha-logo overlays.
- Shared Director for preview and render.

Wipe and slide are post-MVP.

### Audio and output

- BGM + optional VO with ducking, or sequential source audio when no BGM.
- Equal-power audio fades where audio overlaps.
- EBU R128 loudness target and true-peak ceiling.
- One canonical 16:9 master render.
- Deterministic 9:16 center-crop post-pass.
- Hardware-adaptive encode with software fallback.
- Cancel/progress, bounded memory and transactional multi-output publication.

### Interfaces

- CLI commands `validate`, `analyze`, `plan`, `render` and `doctor` must work.
- A minimal PySide6 shell is required for the **product MVP**: add/reorder/remove
  videos, choose one optional BGM, preview the automatic plan, render, see progress,
  cancel and open the output folder.
- The GUI exposes one primary “Automix & Render” action. Timeline editing, waveform
  editing, BPM/key controls, backend choices, batch and visual polish are post-MVP.
- The engine gate may pass before the GUI gate, but a user-facing MVP release requires
  both. GUI preview and render consume the same Director and persisted plan.

## Explicitly deferred

The following remain valid architectural backlog but do not block MVP:

- multiple music tracks or DJ-style song-to-song automix;
- `TempoMatchPlan`, `BeatAnchor`, `TempoSegment` execution;
- source-media tempo stretching or linked A/V retiming;
- variable-tempo beat-to-beat mapping;
- Pedalboard, Rubber Band and `atempo` phase-lock qualification;
- key detection, libKeyFinder and harmonic mixing;
- pitch shifting and `harmonize_to_key`;
- phrase/downbeat detection beyond honest optional metadata;
- complementary bass-EQ exchange between musical tracks;
- multiple highlights/repetition per source;
- “choose another moment” UX;
- wipe, slide, smart reframing, semantic ML and subject tracking;
- batch mode and advanced GUI timeline editing.

Deferred fields may exist in frozen contracts with safe defaults, but no MVP
code path may depend on an unimplemented deferred behavior. CLI/GUI must reject
or clearly report unsupported deferred flags rather than silently pretending to
apply them.

## MVP execution plan

Implementation must proceed as a vertical, testable path:

1. One usable range per source.
2. Streaming trim.
3. Cut/crossfade composition and overlays.
4. Single-BGM beat analysis and visual cut plan.
5. BGM/VO or sequential-source audio mix with loudness.
6. Encode, Director and transactional dual-format output.
7. End-to-end synthetic render, then a small licensed real-media acceptance set.
8. Thin PySide6 ingest/preview/render shell over the accepted engine APIs.

One SDD task is executed per turn and each leaves the suite green. Post-MVP
backlog uses separate `Pxxx` identifiers and is not interleaved into the MVP
release gate.

## MVP acceptance criteria

- Given 3 videos with weak/black openings and one BGM, one command produces a
  complete playable 16:9 and 9:16 MP4.
- Each source contributes one deterministic usable range; fixed offsets override
  automatic selection.
- With BGM, every visual cut is within one output frame of a detected beat when
  beat confidence is sufficient.
- With BGM, incidental source audio is muted and never becomes timing anchor.
- Without BGM, source audio remains A/V synchronized because it is not stretched.
- Preview and render use identical selected ranges, timeline and frame composer.
- Final audio is within 0.5 LU of target and does not exceed -1 dBTP.
- Both outputs pass `ffprobe`; cancellation/failure leaves previous outputs intact
  and no job temporaries.
- A non-technical user can complete ingest → preview → render from the minimal GUI
  without entering BPM, key, transition timing or codec settings.
- The pipeline remains import-safe without optional heavy dependencies at module
  top level.
- No deferred feature is required to pass the MVP acceptance run.

## Change control

Until the MVP acceptance run passes, new feature proposals must go to the
post-MVP backlog. Changing an item from deferred to MVP requires amending this
ADR with a concrete reason, dependency impact and acceptance test. Bug fixes,
portability work and requirements necessary to satisfy the frozen acceptance
criteria are not scope expansion.

## Consequences

### Positive

- Produces an end-to-end usable video sooner.
- Preserves the simple product promise and hides technical complexity.
- ADR-0003/0005 remain a compatible quality roadmap instead of blocking release.
- One-BGM ownership eliminates the hardest source-audio beatmatching failure from
  the first release.

### Trade-offs

- The MVP is a music-video compiler, not yet an automatic DJ mixer.
- It may choose conservative time-based cuts when beat confidence is poor.
- A single range per source may produce an output shorter than a long BGM.
- Advanced audio purity arrives incrementally after the basic render is proven.

## Revisit when

- The frozen end-to-end acceptance run is green.
- Users need full-song filling or multiple highlights per source.
- Retained source audio must be mixed musically over BGM.
- Multiple songs become a confirmed product requirement.
