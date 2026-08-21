"""Audio mixing (Phase 5): VO intro/outro, ducking, BGM, normalize to -1 dBFS.

Master audio = concatenated source audio (per clip) + intro/outro voice-over
with ducking + optional background music at reduced volume, normalized to a
-1 dBFS peak, written as a temp WAV for the encoder to mux.
"""

from __future__ import annotations

from .models import Project


def mix_master_audio(project: Project, out_wav: str = "master.wav") -> str:
    """Phase 5: build the full audio mix and write `out_wav`."""
    raise NotImplementedError("Phase 5 — audio.mix_master_audio")


def duck_gain_db(duck_source_db: float, active: bool) -> float:
    """Gain in dB applied to source audio while voice-over is active."""
    return duck_source_db if active else 0.0
