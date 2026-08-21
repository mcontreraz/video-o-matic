"""Text + logo overlay rendering (Phase 4): PIL → numpy RGBA → cv2 composite.

Overlay timing: `text_duration_sec=None` means the text spans the whole video;
otherwise it appears only during the first/last N seconds as configured.
"""

from __future__ import annotations

import numpy as np  # noqa: F401  (imported for the phase-4 implementation)

from .models import OverlayConfig, Project


def render_overlay_frame(frame: np.ndarray, project: Project, time_sec: float) -> np.ndarray:
    """Phase 4: alpha-composite text (PIL → numpy RGBA) and logo onto a frame."""
    raise NotImplementedError("Phase 4 — overlays.render_overlay_frame")


def text_visible(config: OverlayConfig, time_sec: float, total_sec: float) -> bool:
    """Whether the text overlay is active at `time_sec`.

    None → always visible; otherwise only inside [0, duration) or
    [total - duration, total) depending on the sign convention chosen in Phase 4.
    """
    if config.text is None:
        return False
    if config.text_duration_sec is None:
        return True
    return 0.0 <= time_sec < config.text_duration_sec
