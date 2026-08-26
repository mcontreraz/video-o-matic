# ADR-0008: N-track musical automix is the MVP

- **Status**: Accepted; supersedes the MVP audio scope of ADR-0007
- **Date**: 2026-08-23
- **Related**: ADR-0003 (audio purity), ADR-0004 (usable regions), ADR-0005
  (BPM ratio and phase lock), ADR-0007 (superseded scope freeze)

## Context

ADR-0007 reduced the first release to one optional background-music file. When
present, that file replaced the embedded audio of every video. That produces a
music-video compiler, but it does not satisfy the product's defining promise:

```text
N videos with musical tracks → automatic song-to-song mix → preview → render
```

“BGM” is also a misleading product concept here. The musical material already
lives in the N ingested sources; muting it removes the content the user expects
the automix to mix.

## Decision

The MVP mixes the musical audio of **N source videos**. There is no separate BGM
input in the product flow.

- At least two sources must contain decodable musical audio.
- Every source is analyzed independently and cached by fingerprint/backend.
- The outgoing track, already on the master clock, owns the transition target.
- The canonical ratio is always
  `playback_rate = target_bpm / source_bpm`; callers never invert it.
- The incoming linked media segment (audio and video) is retimed together.
- Retiming/beatmatch is allowed only after beat anchors are phase-locked and every
  measured beat is at `<= 10 ms` absolute phase error.
- Successful transitions use an equal-power audio crossfade. Visual transitions
  use the same persisted anchors and timeline.
- Low confidence, an out-of-policy ratio, or an unqualified backend never claims
  beatmatch and applies no retiming. It still preserves the transition kind and
  duration explicitly selected in Controls; `cut` remains the only dry cut.
- The master is mixed in float32 at 48 kHz, normalized to -14 LUFS integrated,
  limited to -1 dBTP, and encoded lossy only once at final mux.
- Intro/outro voice-over, ducking, text and logo overlays remain optional.

The MVP requires constant-tempo beatmatch within the ADR-0005 6% policy and
linked A/V retiming. Variable-tempo warping, harmonic/key mixing, pitch shifting,
phrase intelligence and DJ EQ remain post-MVP.

## BGM removal and compatibility

- New projects, the GUI and CLI do not expose `background_music`.
- The existing field is removed in a schema migration task, not silently reused.
- A legacy project with non-null `background_music` receives an explicit migration
  error instructing the user to ingest that media as a normal track. It must never
  mute the N source tracks or silently preserve the old behavior.
- Already implemented single-file analysis remains useful: the coordinator invokes
  it once per source and aggregates the results by source identity.

## Timeline coordinates and executor gate

Analysis timestamps are local to each source. `TempoMatchPlan.output_sample`,
`TransitionPlan` and the Director use the master clock. The planner maps the
outgoing beat grid to that clock before comparing it with an incoming grid.
Each transformed segment records its actual output start/end; the master ends
with transformed media and is never lengthened with hidden silence.

Rubber Band is the only MVP executor qualified for the `<= 10 ms` contract.
Hosts without it record and render the clean fallback; `atempo` may be used for
generic retiming but never for a transition labelled phase-locked.

## MVP acceptance

1. Given three videos whose embedded tracks include a 124→128 BPM transition,
   automix produces playable 16:9 and 9:16 outputs containing all three tracks.
2. The persisted ratio for 124→128 is exactly `128/124`, never its reciprocal.
3. Every beat in a qualified overlap has measured phase error `<= 10 ms` using
   the selected execution backend.
4. Audio and video remain linked within one output frame after retiming.
5. A low-confidence or >6% transition uses the documented clean fallback and is
   not labelled synchronized.
6. Preview and render consume the same selected ranges, `TransitionPlan`, tempo
   anchors and frame/audio composition.
7. No separate BGM selector or BGM-only audio path appears in the product UI.

## Consequences

The first release now proves the actual product instead of a nearby compiler.
It increases the MVP audio work: per-track analysis, executable constant-tempo
phase lock and linked A/V mapping become release blockers. Existing visual ingest,
selection, overlays, GUI shell, encoding and transactional publication remain
valid and reusable.

## Explicitly deferred

- variable-tempo beat-to-beat warping;
- key/libKeyFinder and harmonic compatibility;
- pitch shifting and complementary bass EQ;
- phrase/downbeat inference beyond confidence-backed metadata;
- manual deck, BPM, pitch or waveform editing controls.
