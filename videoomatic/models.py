"""Immutable data contracts for video-o-matic projects.

Mirrors chroma-tv's models.py discipline: frozen dataclasses, no mutable
state, explicit semantic validation at construction/use time. File-existence
checks belong to the CLI / validate step, not to the data contracts.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

SCHEMA_VERSION = 3   # v3 (ADR-0008): background_music removed — N-track automix
                    # v2: selection_mode migration by declared version (PR #1)

TRANSITION_KINDS = ("cut", "crossfade", "fade-to-black", "wipe", "slide")
WIPE_DIRECTIONS = ("left-right", "right-left", "top-bottom", "bottom-top")
TEXT_POSITIONS = (
    "top-left", "top-center", "top-right",
    "bottom-left", "bottom-center", "bottom-right",
    "center",
)
# ADR-0006 §3 (T048): legacy `text_position` preset → free placement
# (anchor, x, y). The coordinates embed the legacy edge margin
# (max(4, 5% of min(w, h)) = 54px) computed at the 1920×1080 master, so
# migrated projects render identically on the master (both exports derive
# from the 16:9 master, FR-E10).
_TEXT_MARGIN_REF_X = 54 / 1920.0     # 0.028125
_TEXT_MARGIN_REF_Y = 54 / 1080.0     # 0.05
TEXT_PRESET_FREE_MAP = {
    "top-left": ("top-left", _TEXT_MARGIN_REF_X, _TEXT_MARGIN_REF_Y),
    "top-center": ("top-center", 0.5, _TEXT_MARGIN_REF_Y),
    "top-right": ("top-right", 1.0 - _TEXT_MARGIN_REF_X, _TEXT_MARGIN_REF_Y),
    "center": ("center", 0.5, 0.5),
    "bottom-left": ("bottom-left", _TEXT_MARGIN_REF_X, 1.0 - _TEXT_MARGIN_REF_Y),
    "bottom-center": ("bottom-center", 0.5, 1.0 - _TEXT_MARGIN_REF_Y),
    "bottom-right": ("bottom-right", 1.0 - _TEXT_MARGIN_REF_X,
                     1.0 - _TEXT_MARGIN_REF_Y),
}


def preset_text_placement(position: str) -> tuple[str, float, float]:
    """ADR-0006 §3: map a legacy `text_position` preset to free placement."""
    try:
        return TEXT_PRESET_FREE_MAP[position]
    except KeyError:
        raise ValidationError(
            f"invalid text_position {position!r}; "
            f"expected one of {TEXT_POSITIONS}"
        ) from None
LOGO_WIDTH_NORM = 0.2   # legacy logo base width (fraction of frame width)
REFRAMING_KINDS = ("center-crop", "pillarbox", "letterbox")
SELECTION_MODES = ("auto", "fixed")   # ADR-0004


class ValidationError(ValueError):
    """Raised when a project/model fails semantic validation."""


class MigrationError(ValueError):
    """Raised when a project cannot be loaded under the current schema.

    ADR-0008: legacy projects carrying `background_music` must be migrated
    explicitly (ingest that media as a normal track) — never silently reused
    or muted (T024a).
    """


@dataclass(frozen=True)
class ClipConfig:
    """One input video and how much of it to use."""

    source_path: str             # path to video file
    duration_sec: float          # how many seconds to extract
    start_offset_sec: float = 0.0  # seconds from start (0 = beginning)
    mute_source: bool = False    # keep or discard source audio for this clip
    selection_mode: str = "auto" # "auto" | "fixed" (ADR-0004); fixed always wins

    def validate(self) -> None:
        if self.duration_sec <= 0:
            raise ValidationError("ClipConfig.duration_sec must be > 0")
        if self.start_offset_sec < 0:
            raise ValidationError("ClipConfig.start_offset_sec must be >= 0")
        if self.selection_mode not in SELECTION_MODES:
            raise ValidationError(
                f"invalid selection_mode {self.selection_mode!r}; "
                f"expected one of {SELECTION_MODES}"
            )


@dataclass(frozen=True)
class TransitionConfig:
    """Transition between consecutive clips."""

    kind: str = "crossfade"      # cut | crossfade | fade-to-black | wipe | slide
    duration_sec: float = 0.5
    wipe_direction: str = "left-right"   # wipe only (P002)

    def validate(self) -> None:
        if self.kind not in TRANSITION_KINDS:
            raise ValidationError(
                f"invalid transition kind {self.kind!r}; "
                f"expected one of {TRANSITION_KINDS}"
            )
        if self.duration_sec < 0:
            raise ValidationError("TransitionConfig.duration_sec must be >= 0")
        if self.wipe_direction not in WIPE_DIRECTIONS:
            raise ValidationError(
                f"invalid wipe_direction {self.wipe_direction!r}; "
                f"expected one of {WIPE_DIRECTIONS}"
            )


@dataclass(frozen=True)
class ImageOverlay:
    """A floating alpha-PNG overlay with a normalized rect (ADR-0006, FR-E06).

    Coordinates are normalized to the *output frame* (0..1, top-left origin)
    so the persisted rect renders identically in preview and master
    (WYSIWYG, SC-E25). Height is width × PNG aspect — never distorted.
    """

    path: str                       # alpha PNG
    x: float = 0.0                  # normalized top-left x (0..1)
    y: float = 0.0                  # normalized top-left y (0..1)
    width: float = 0.2              # normalized width; height = width × aspect
    opacity: float = 1.0            # 0..1 — scales the alpha channel
    start_sec: float | None = None  # None = whole video
    end_sec: float | None = None    # None = whole video
    z_order: int = 0                # higher on top
    legacy_anchor: str | None = None  # compatibility-only until user moves it

    def validate(self) -> None:
        if not self.path.strip():
            raise ValidationError("ImageOverlay.path must not be empty")
        for name, value in (("x", self.x), ("y", self.y), ("width", self.width),
                            ("opacity", self.opacity)):
            if not math.isfinite(value):
                raise ValidationError(f"ImageOverlay.{name} must be finite, got {value!r}")
        if not (0.0 <= self.x <= 1.0):
            raise ValidationError(f"ImageOverlay.x must be within [0,1], got {self.x!r}")
        if not (0.0 <= self.y <= 1.0):
            raise ValidationError(f"ImageOverlay.y must be within [0,1], got {self.y!r}")
        if not (0.0 < self.width <= 1.0):
            raise ValidationError(
                f"ImageOverlay.width must be in (0,1], got {self.width!r}")
        if not (0.0 <= self.opacity <= 1.0):
            raise ValidationError(
                f"ImageOverlay.opacity must be within [0,1], got {self.opacity!r}")
        for name, value in (("start_sec", self.start_sec), ("end_sec", self.end_sec)):
            if value is not None:
                try:
                    valid_time = math.isfinite(value) and value >= 0
                except TypeError:
                    valid_time = False
                if not valid_time:
                    raise ValidationError(
                        f"ImageOverlay.{name} must be a finite, non-negative "
                        f"time, got {value!r}")
        if (self.start_sec is not None and self.end_sec is not None
                and self.end_sec < self.start_sec):
            raise ValidationError(
                "ImageOverlay.end_sec must not be before start_sec "
                f"({self.start_sec} > {self.end_sec})")
        if (isinstance(self.z_order, bool)
                or not isinstance(self.z_order, int)):
            raise ValidationError(
                f"ImageOverlay.z_order must be an integer, got {self.z_order!r}")
        if (self.legacy_anchor is not None
                and self.legacy_anchor not in TEXT_POSITIONS):
            raise ValidationError(
                f"invalid legacy_anchor {self.legacy_anchor!r}; "
                f"expected one of {TEXT_POSITIONS}")


@dataclass(frozen=True)
class OverlayConfig:
    """Text + floating PNG image overlays composited per frame (ADR-0006)."""

    text: str | None = None                  # text to render (supports \n)
    # Text placement (ADR-0006 §3, T048): `text_position` is the LEGACY preset
    # anchor; when the user drags the text it becomes None and the free
    # placement (`text_anchor` + `text_x`/`text_y`, normalized 0..1) is used.
    # Persistence migrates presets → free so saved projects are canonical.
    text_position: str | None = "bottom-center"
    text_anchor: str = "center"              # which box point x/y refer to
    text_x: float = 0.5                      # normalized anchor position
    text_y: float = 0.5
    text_font_size: int = 48
    text_color: str = "#FFFFFF"
    text_duration_sec: float | None = None   # None = entire video
    logo_path: str | None = None             # legacy: single logo (migrates → images[0])
    logo_position: str = "top-right"
    logo_scale: float = 1.0
    images: tuple[ImageOverlay, ...] = ()    # floating overlays (FR-E06)

    def __post_init__(self) -> None:
        object.__setattr__(self, "images", tuple(self.images))

    def validate(self) -> None:
        if self.text_position is not None and \
                self.text_position not in TEXT_POSITIONS:
            raise ValidationError(
                f"invalid text_position {self.text_position!r}; "
                f"expected one of {TEXT_POSITIONS}"
            )
        if self.text_anchor not in TEXT_POSITIONS:
            raise ValidationError(
                f"invalid text_anchor {self.text_anchor!r}; "
                f"expected one of {TEXT_POSITIONS}"
            )
        if not (0.0 <= self.text_x <= 1.0) or not (0.0 <= self.text_y <= 1.0):
            raise ValidationError(
                "text_x/text_y must be normalized to 0..1")
        if self.logo_position not in TEXT_POSITIONS:
            raise ValidationError(
                f"invalid logo_position {self.logo_position!r}; "
                f"expected one of {TEXT_POSITIONS}"
            )
        if self.text_font_size <= 0:
            raise ValidationError("OverlayConfig.text_font_size must be > 0")
        if self.logo_scale <= 0:
            raise ValidationError("OverlayConfig.logo_scale must be > 0")
        for overlay in self.images:
            overlay.validate()


@dataclass(frozen=True)
class VoiceOverConfig:
    """Intro/outro voice-over with ducking of the source audio."""

    intro_path: str | None = None   # path to intro WAV/MP3
    outro_path: str | None = None   # path to outro WAV/MP3
    duck_source_db: float = -12.0   # how much to reduce source audio during VO
    fade_in_ms: int = 200
    fade_out_ms: int = 200

    def validate(self) -> None:
        if self.duck_source_db > 0:
            raise ValidationError("VoiceOverConfig.duck_source_db must be <= 0")
        if self.fade_in_ms < 0 or self.fade_out_ms < 0:
            raise ValidationError("VoiceOverConfig fades must be >= 0 ms")


@dataclass(frozen=True)
class Project:
    """A full N-track mix project: sources, transition, overlays, VO, outputs."""

    name: str
    sources: tuple[ClipConfig, ...]   # immutable sequence of clips
    transition: TransitionConfig
    overlays: OverlayConfig
    voice_over: VoiceOverConfig
    output_dir: str = "output"              # where to write results
    sync_to_bpm: bool = False               # snap generated cuts to the beat grid
    fade_in_sec: float = 0.0                # global fade-in at timeline start
    fade_out_sec: float = 0.0               # global fade-out at timeline end
    version: int = SCHEMA_VERSION
    timeline: "Timeline | None" = None      # ADR-0009 editable intent (T067)

    def __post_init__(self) -> None:
        # Frozen dataclasses only block attribute assignment, not list mutation;
        # coerce sources to a tuple so the project is truly immutable.
        object.__setattr__(self, "sources", tuple(self.sources))

    def total_duration_sec(self) -> float:
        """Sum of clip durations (transitions overlap, not subtracted here)."""
        return sum(c.duration_sec for c in self.sources)

    def validate(self) -> None:
        if not self.name.strip():
            raise ValidationError("Project.name must not be empty")
        if not self.sources:
            raise ValidationError("Project requires at least one source clip")
        for clip in self.sources:
            clip.validate()
        self.transition.validate()
        self.overlays.validate()
        self.voice_over.validate()
        if not (math.isfinite(self.fade_in_sec) and math.isfinite(self.fade_out_sec)):
            raise ValidationError(
                "global fades must be finite "
                f"(fade_in={self.fade_in_sec!r}, fade_out={self.fade_out_sec!r})"
            )
        if self.fade_in_sec < 0 or self.fade_out_sec < 0:
            raise ValidationError(
                "global fades must be >= 0 "
                f"(fade_in={self.fade_in_sec}, fade_out={self.fade_out_sec})"
            )
        if self.fade_in_sec + self.fade_out_sec > self.total_duration_sec():
            raise ValidationError(
                "global fades must not overlap: "
                f"fade_in + fade_out ({self.fade_in_sec + self.fade_out_sec}s) "
                f"> total duration ({self.total_duration_sec()}s)"
            )
        if self.transition.kind != "cut":
            shortest = min(c.duration_sec for c in self.sources)
            if self.transition.duration_sec >= shortest:
                raise ValidationError(
                    "transition duration must be shorter than every clip "
                    f"({self.transition.duration_sec} >= {shortest})"
                )
        if self.timeline is not None:
            self.timeline.validate()
            # Phase J (FR-E34): each boundary cue must fit inside both clips.
            if len(self.sources) > 1:
                from .timeline import validate_boundary_overlap
                for cue in self.timeline.transitions:
                    if cue.boundary_index >= len(self.sources) - 1:
                        raise ValidationError(
                            f"TransitionCue boundary_index "
                            f"{cue.boundary_index} out of range "
                            f"(only {len(self.sources) - 1} boundaries)")
                    validate_boundary_overlap(
                        cue.kind, cue.overlap_sec,
                        self.sources[cue.boundary_index].duration_sec,
                        self.sources[cue.boundary_index + 1].duration_sec)


@dataclass(frozen=True)
class ExportProfile:
    """A named output format (youtube 16:9, tiktok 9:16)."""

    name: str                    # "youtube", "tiktok"
    width: int
    height: int
    fps: int = 30
    codec: str = "h264_videotoolbox"
    bitrate: str = "12M"
    audio_codec: str = "aac"
    audio_bitrate: str = "192k"
    reframing: str = "center-crop"  # center-crop | pillarbox | letterbox

    @property
    def aspect_ratio(self) -> float:
        return self.width / self.height

    def validate(self) -> None:
        if self.width < 2 or self.height < 2:
            raise ValidationError("ExportProfile dimensions must be >= 2x2")
        if self.fps <= 0:
            raise ValidationError("ExportProfile.fps must be > 0")
        if self.reframing not in REFRAMING_KINDS:
            raise ValidationError(
                f"invalid reframing {self.reframing!r}; "
                f"expected one of {REFRAMING_KINDS}"
            )


@dataclass(frozen=True)
class ClipRegion:
    """A candidate usable range inside a source (ADR-0004)."""

    start_sec: float
    end_sec: float
    visual_score: float
    audio_score: float
    stability_score: float
    confidence: float
    reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # Frozen blocks attribute assignment, not list mutation (P2 review).
        object.__setattr__(self, "reasons", tuple(self.reasons))

    @property
    def duration_sec(self) -> float:
        return self.end_sec - self.start_sec

    def validate(self) -> None:
        # NaN/inf comparisons are False — check finiteness explicitly (PR #1).
        for name in ("start_sec", "end_sec"):
            if not math.isfinite(getattr(self, name)):
                raise ValidationError(f"ClipRegion.{name} must be finite")
        if self.start_sec < 0:
            raise ValidationError("ClipRegion.start_sec must be >= 0")
        if self.end_sec <= self.start_sec:
            raise ValidationError("ClipRegion.end_sec must be > start_sec")
        for name in ("visual_score", "audio_score", "stability_score", "confidence"):
            if not 0.0 <= getattr(self, name) <= 1.0:
                raise ValidationError(f"ClipRegion.{name} must be in [0, 1]")


@dataclass(frozen=True)
class ClipAnalysis:
    """Observations + ranked candidates for one source (ADR-0004).

    Contains facts and candidates only; the timeline decision lives in
    `SelectedClipRange` (chosen by mix_planner).
    """

    source_fingerprint: str
    analyzer_version: str
    duration_sec: float
    audible_start_sec: float
    audible_end_sec: float
    visual_start_sec: float
    visual_end_sec: float
    scene_boundaries_sec: tuple[float, ...] = ()
    motion_envelope: tuple[float, ...] = ()
    sharpness_envelope: tuple[float, ...] = ()
    luminance_envelope: tuple[float, ...] = ()
    audio_energy_envelope: tuple[float, ...] = ()
    regions: tuple[ClipRegion, ...] = ()
    warnings: tuple[str, ...] = ()
    sample_interval_sec: float = 0.25  # envelope cadence (T004 review: no magic constant)

    def __post_init__(self) -> None:
        # Deep immutability (P2 review): coerce every collection to tuple.
        for name in ("scene_boundaries_sec", "motion_envelope", "sharpness_envelope",
                     "luminance_envelope", "audio_energy_envelope", "regions",
                     "warnings"):
            object.__setattr__(self, name, tuple(getattr(self, name)))

    def validate(self) -> None:
        """Reject corrupt/implausible analysis payloads (P1 review).

        Covers negative/NaN durations, inverted or out-of-source bounds and
        invalid regions — the cache (T003) can deserialize bad JSON, and the
        plan must fall back instead of trusting it (ADR-0004 §7/§8).
        """
        if not math.isfinite(self.duration_sec) or self.duration_sec < 0:
            raise ValidationError(
                "ClipAnalysis.duration_sec must be a finite, non-negative number"
            )
        for label, start, end in (
            ("audible", self.audible_start_sec, self.audible_end_sec),
            ("visual", self.visual_start_sec, self.visual_end_sec),
        ):
            if not (math.isfinite(start) and math.isfinite(end)):
                raise ValidationError(f"ClipAnalysis.{label} bounds must be finite")
            if not 0.0 <= start <= end <= self.duration_sec:
                raise ValidationError(
                    f"ClipAnalysis.{label} bounds must satisfy "
                    f"0 <= start <= end <= duration "
                    f"(got {start}..{end}, duration {self.duration_sec})"
                )
        for region in self.regions:
            region.validate()
            if region.end_sec > self.duration_sec:
                raise ValidationError(
                    "ClipAnalysis region exceeds source duration "
                    f"({region.end_sec} > {self.duration_sec})"
                )
        if not (math.isfinite(self.sample_interval_sec) and self.sample_interval_sec > 0):
            raise ValidationError(
                "ClipAnalysis.sample_interval_sec must be finite and > 0"
            )


@dataclass(frozen=True)
class SelectedClipRange:
    """The persisted selection decision for one clip (ADR-0004).

    `automatic=False` means a manual fixed offset was honored (the range mirrors
    `start_offset_sec`/`duration_sec`). `candidate_index` records which ranked
    region was chosen so preview and render stay identical.
    """

    clip_index: int
    start_sec: float
    duration_sec: float
    automatic: bool
    candidate_index: int = 0
    score: float = 0.0
    reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # Deep immutability (P2 review).
        object.__setattr__(self, "reasons", tuple(self.reasons))

    def validate(self) -> None:
        # NaN/inf comparisons are False — check finiteness explicitly (PR #1).
        for name in ("start_sec", "duration_sec"):
            if not math.isfinite(getattr(self, name)):
                raise ValidationError(f"SelectedClipRange.{name} must be finite")
        if self.clip_index < 0:
            raise ValidationError("SelectedClipRange.clip_index must be >= 0")
        if self.start_sec < 0:
            raise ValidationError("SelectedClipRange.start_sec must be >= 0")
        if self.duration_sec <= 0:
            raise ValidationError("SelectedClipRange.duration_sec must be > 0")
        if self.candidate_index < 0:
            raise ValidationError(
                "SelectedClipRange.candidate_index must be >= 0 "
                "(a negative index would silently mean 'last element')"
            )
        if not 0.0 <= self.score <= 1.0:
            raise ValidationError("SelectedClipRange.score must be in [0, 1]")


@dataclass(frozen=True)
class BeatInfo:
    """Result of BPM detection: tempo + beat/downbeat times in seconds."""

    bpm: float
    beats_sec: tuple[float, ...]
    downbeats_sec: tuple[float, ...]

    @property
    def bars(self) -> int:
        return len(self.downbeats_sec)

    def snap(self, t: float) -> float:
        """Round a time in seconds to the nearest detected beat."""
        if not self.beats_sec:
            return t
        return min(self.beats_sec, key=lambda b: abs(b - t))


@dataclass(frozen=True)
class KeyEstimate:
    """Tonal estimate (post-MVP fields; MVP keeps tonic/mode None)."""

    tonic: str | None = None          # "C", "G#", ... None si no detectable
    mode: str | None = None           # "major" | "minor" | None
    confidence: float = 0.0           # 0..1

    def validate(self) -> None:
        if self.mode is not None and self.mode not in ("major", "minor"):
            raise ValidationError(
                f"KeyEstimate.mode must be 'major'/'minor'/None, got {self.mode!r}")
        if not math.isfinite(self.confidence) or not (0.0 <= self.confidence <= 1.0):
            raise ValidationError(
                f"KeyEstimate.confidence must be within [0,1], got {self.confidence!r}")


@dataclass(frozen=True)
class AudioAnalysis:
    """Full analysis of one source's musical audio (T018/T024a, ADR-0008).

    MVP gate (ADR-0007): `duration_sec`, sample rate, BPM + `tempo_confidence`,
    real beat timestamps, waveform envelope, EBU R128 loudness and audible
    bounds are required; key/downbeats/onsets/phrase boundaries stay empty or
    zero-confidence (post-MVP) — never fabricated.
    """

    duration_sec: float
    sample_rate: int
    bpm: float | None = None
    tempo_confidence: float = 0.0
    beats_sec: tuple[float, ...] = ()
    downbeats_sec: tuple[float, ...] = ()
    onsets_sec: tuple[float, ...] = ()
    phrase_boundaries_sec: tuple[float, ...] = ()
    waveform: tuple[float, ...] = ()
    key: KeyEstimate = field(default_factory=KeyEstimate)
    integrated_lufs: float | None = None      # EBU R128
    true_peak_dbtp: float | None = None
    audible_start_sec: float = 0.0
    audible_end_sec: float = 0.0
    silence_intervals: tuple[tuple[float, float], ...] = ()
    backend: str = ""                         # "librosa" | "aubio" | ...
    backend_version: str = ""
    source_fingerprint: str = ""              # cache identity (FR-E19)
    analysis_version: str = ""                # schema/backend cache version

    def validate(self) -> None:
        if not math.isfinite(self.duration_sec) or self.duration_sec <= 0:
            raise ValidationError(
                f"AudioAnalysis.duration_sec must be a finite, positive time, "
                f"got {self.duration_sec!r}")
        if not isinstance(self.sample_rate, int) or self.sample_rate <= 0:
            raise ValidationError(
                f"AudioAnalysis.sample_rate must be a positive int, got {self.sample_rate!r}")
        if self.bpm is not None and (not math.isfinite(self.bpm) or self.bpm <= 0):
            raise ValidationError(
                f"AudioAnalysis.bpm must be finite and > 0, got {self.bpm!r}")
        if not math.isfinite(self.tempo_confidence) \
                or not (0.0 <= self.tempo_confidence <= 1.0):
            raise ValidationError(
                f"AudioAnalysis.tempo_confidence must be within [0,1], "
                f"got {self.tempo_confidence!r}")
        for name in ("beats_sec", "downbeats_sec", "onsets_sec",
                     "phrase_boundaries_sec"):
            times = getattr(self, name)
            prev = -1.0
            for t in times:
                if not math.isfinite(t) or t < 0.0 or t > self.duration_sec + 1e-6:
                    raise ValidationError(
                        f"AudioAnalysis.{name} has out-of-range time {t!r}")
                if t < prev:
                    raise ValidationError(
                        f"AudioAnalysis.{name} must be sorted ascending")
                prev = t
        for v in self.waveform:
            if not math.isfinite(v) or not (-1.0 - 1e-6 <= v <= 1.0 + 1e-6):
                raise ValidationError(
                    f"AudioAnalysis.waveform has out-of-range value {v!r}")
        for name, value in (("integrated_lufs", self.integrated_lufs),
                            ("true_peak_dbtp", self.true_peak_dbtp)):
            if value is not None and not math.isfinite(value):
                raise ValidationError(
                    f"AudioAnalysis.{name} must be finite, got {value!r}")
        if not (0.0 <= self.audible_start_sec <= self.audible_end_sec
                <= self.duration_sec + 1e-6):
            raise ValidationError(
                "AudioAnalysis audible bounds must satisfy "
                f"0 <= start <= end <= duration "
                f"({self.audible_start_sec}, {self.audible_end_sec})")
        for s, e in self.silence_intervals:
            if not (0.0 <= s <= e <= self.duration_sec + 1e-6):
                raise ValidationError(
                    "AudioAnalysis.silence_intervals must be sorted, non-negative "
                    f"spans within duration, got {(s, e)}")
        self.key.validate()


@dataclass(frozen=True)
class BeatAnchor:
    """Sample-accurate anchor of one beat (ADR-0005 §4)."""

    source_beat_index: int
    target_beat_index: int
    source_sample: int          # canonical 48 kHz clock
    output_sample: int          # canonical 48 kHz clock
    is_downbeat: bool = False


@dataclass(frozen=True)
class TempoSegment:
    """A constant-tempo retime interval (ADR-0005 §4)."""

    source_start_sample: int
    source_end_sample: int
    output_start_sample: int
    output_end_sample: int
    playback_rate: float


@dataclass(frozen=True)
class TempoMatchPlan:
    """The retiming plan for one transition (ADR-0005 §4, ADR-0008/T024b).

    `playback_rate = target_bpm / source_bpm` (never inverted). A qualified
    plan has anchors + segments and `phase_error_ms` with every |error| <= 10;
    an unqualified transition uses `fallback_reason` (clean cut / short fade)
    and is never labelled synchronized.
    """

    source_bpm: float
    target_bpm: float
    playback_rate: float
    variable_tempo: bool = False
    anchors: tuple[BeatAnchor, ...] = ()
    segments: tuple[TempoSegment, ...] = ()
    phase_error_ms: tuple[float, ...] = ()
    confidence: float = 0.0
    fallback_reason: str | None = None


@dataclass(frozen=True)
class TransitionPlan:
    """One transition between two cuts (T018; FR-E14/E15/E21).

    MVP (ADR-0008): `tempo_match` is the constant-tempo retiming plan (or the
    honest fallback); pitch/gain fields stay at neutral values; `notes`
    records planner decisions.
    """

    outgoing_index: int
    incoming_index: int
    outgoing_start_sec: float
    incoming_start_sec: float
    duration_sec: float
    duration_bars: int = 0
    pitch_shift_semitones: float = 0.0        # cap 2 semitonos; 0 si key incierta
    gain_out_db: float = 0.0
    gain_in_db: float = 0.0
    curve: str = "equal-power"
    confidence: float = 0.0
    tempo_match: TempoMatchPlan | None = None
    notes: tuple[str, ...] = ()

    def validate(self) -> None:
        for name in ("outgoing_start_sec", "incoming_start_sec"):
            value = getattr(self, name)
            if not math.isfinite(value) or value < 0:
                raise ValidationError(
                    f"TransitionPlan.{name} must be a finite, non-negative time, "
                    f"got {value!r}")
        if not math.isfinite(self.duration_sec) or self.duration_sec <= 0:
            raise ValidationError(
                f"TransitionPlan.duration_sec must be finite and > 0, "
                f"got {self.duration_sec!r}")
        if self.outgoing_index < 0 or self.incoming_index < 0:
            raise ValidationError("TransitionPlan clip indices must be >= 0")
        if self.duration_bars < 0:
            raise ValidationError("TransitionPlan.duration_bars must be >= 0")
        for name in ("pitch_shift_semitones", "gain_out_db", "gain_in_db"):
            if not math.isfinite(getattr(self, name)):
                raise ValidationError(f"TransitionPlan.{name} must be finite")
        if self.curve not in ("equal-power", "linear"):
            raise ValidationError(
                f"TransitionPlan.curve must be 'equal-power'/'linear', "
                f"got {self.curve!r}")
        if not math.isfinite(self.confidence) or not (0.0 <= self.confidence <= 1.0):
            raise ValidationError(
                f"TransitionPlan.confidence must be within [0,1], "
                f"got {self.confidence!r}")
