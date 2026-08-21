"""Immutable data contracts for video-o-matic projects.

Mirrors chroma-tv's models.py discipline: frozen dataclasses, no mutable
state, explicit semantic validation at construction/use time. File-existence
checks belong to the CLI / validate step, not to the data contracts.
"""

from __future__ import annotations

from dataclasses import dataclass

SCHEMA_VERSION = 1

TRANSITION_KINDS = ("cut", "crossfade", "fade-to-black", "wipe", "slide")
TEXT_POSITIONS = (
    "top-left", "top-center", "top-right",
    "bottom-left", "bottom-center", "bottom-right",
    "center",
)
REFRAMING_KINDS = ("center-crop", "pillarbox", "letterbox")


class ValidationError(ValueError):
    """Raised when a project/model fails semantic validation."""


@dataclass(frozen=True)
class ClipConfig:
    """One input video and how much of it to use."""

    source_path: str             # path to video file
    duration_sec: float          # how many seconds to extract
    start_offset_sec: float = 0.0  # seconds from start (0 = beginning)
    mute_source: bool = False    # keep or discard source audio for this clip

    def validate(self) -> None:
        if self.duration_sec <= 0:
            raise ValidationError("ClipConfig.duration_sec must be > 0")
        if self.start_offset_sec < 0:
            raise ValidationError("ClipConfig.start_offset_sec must be >= 0")


@dataclass(frozen=True)
class TransitionConfig:
    """Transition between consecutive clips."""

    kind: str = "crossfade"      # cut | crossfade | fade-to-black | wipe | slide
    duration_sec: float = 0.5

    def validate(self) -> None:
        if self.kind not in TRANSITION_KINDS:
            raise ValidationError(
                f"invalid transition kind {self.kind!r}; "
                f"expected one of {TRANSITION_KINDS}"
            )
        if self.duration_sec < 0:
            raise ValidationError("TransitionConfig.duration_sec must be >= 0")


@dataclass(frozen=True)
class OverlayConfig:
    """Text + logo overlays composited per frame (PIL → numpy RGBA)."""

    text: str | None = None                  # text to render (supports \n)
    text_position: str = "bottom-center"     # anchor from TEXT_POSITIONS
    text_font_size: int = 48
    text_color: str = "#FFFFFF"
    text_duration_sec: float | None = None   # None = entire video
    logo_path: str | None = None             # path to alpha PNG
    logo_position: str = "top-right"
    logo_scale: float = 1.0

    def validate(self) -> None:
        if self.text_position not in TEXT_POSITIONS:
            raise ValidationError(
                f"invalid text_position {self.text_position!r}; "
                f"expected one of {TEXT_POSITIONS}"
            )
        if self.logo_position not in TEXT_POSITIONS:
            raise ValidationError(
                f"invalid logo_position {self.logo_position!r}; "
                f"expected one of {TEXT_POSITIONS}"
            )
        if self.text_font_size <= 0:
            raise ValidationError("OverlayConfig.text_font_size must be > 0")
        if self.logo_scale <= 0:
            raise ValidationError("OverlayConfig.logo_scale must be > 0")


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
    """A full mix project: inputs, transition, overlays, VO, BGM, outputs."""

    name: str
    sources: tuple[ClipConfig, ...]   # immutable sequence of clips
    transition: TransitionConfig
    overlays: OverlayConfig
    voice_over: VoiceOverConfig
    background_music: str | None = None     # optional BGM path
    output_dir: str = "output"              # where to write results
    sync_to_bpm: bool = False               # snap generated cuts to the beat grid
    version: int = SCHEMA_VERSION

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
        if self.transition.kind != "cut":
            shortest = min(c.duration_sec for c in self.sources)
            if self.transition.duration_sec >= shortest:
                raise ValidationError(
                    "transition duration must be shorter than every clip "
                    f"({self.transition.duration_sec} >= {shortest})"
                )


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
