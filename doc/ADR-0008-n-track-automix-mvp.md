# ADR-0008: N-track musical automix is the MVP

- **Status**: Accepted; supersedes the MVP audio scope of ADR-0007
- **Date**: 2026-08-23
- **Related**: ADR-0003, ADR-0004, ADR-0005, ADR-0007

## Context

ADR-0007 reduced the first release to one optional background-music file. That
produces a music-video compiler, but it does not satisfy the product promise:

```text
N videos with musical tracks → automatic song-to-song mix → preview → render
```

## Decision

The MVP mixes the musical audio of **N source videos**. There is no separate BGM
input.

- At least two sources must contain decodable musical audio.
- Every source is analyzed independently and cached.
- The outgoing track on the master clock owns the target tempo.
- `playback_rate = target_bpm / source_bpm`; callers never invert it.
- Incoming audio and video consume the same persisted tempo map.
- A qualified overlap requires Rubber Band and every measured beat at ≤10 ms.
- A low-confidence, out-of-policy or unqualified transition is a clean audio
  cut; it never creates a long unsynchronized overlap.
- The float32 48 kHz master is normalized to -14 LUFS/-1 dBTP and encoded lossy
  only at final mux.

Constant-tempo matching within 6% is MVP. Variable-tempo warping, harmonic
mixing, pitch shifting and DJ EQ are deferred.

## Timeline coordinates

Analysis timestamps are local to each source. `TempoMatchPlan.output_sample`,
`TransitionPlan` and the Director use the master clock. The planner maps the
outgoing beat grid to that clock before comparing it with an incoming grid.
Each transformed segment records its actual output start/end; the master ends
with transformed media and is never lengthened with hidden silence.

## Compatibility

New projects, GUI and CLI do not expose `background_music`. A legacy non-null
field raises a migration error instructing the user to ingest it as a source.

## Acceptance

1. Three source videos produce a master containing all three tracks.
2. 124→128 persists exactly `128/124`.
3. Every beat of a qualified overlap is within 10 ms.
4. Audio and video remain linked within one output frame.
5. Fallback audio has no unsynchronized overlap.
6. Preview and render consume the same ranges, anchors and tempo plan.
7. CLI and GUI expose no separate BGM input.
