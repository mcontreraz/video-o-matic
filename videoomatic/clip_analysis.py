"""Sparse clip metrics — pure, deterministic, numpy-only (T002, ADR-0004).

Pure functions over grayscale float32 [0,1] frames. No cv2/ffmpeg dependency:
the discrete Laplacian is computed with numpy slicing. The sparse sampler
(T003) builds the `ClipAnalysis` envelopes from these functions.

**numpy is imported lazily inside each function** (AGENTS.md import rule), so
merely importing this module never requires numpy; type annotations use
``TYPE_CHECKING``. All 3-channel inputs are assumed **BGR** (same convention as
cv2 and the rawvideo pipe contract ``pix_fmt=bgr24`` that T003 will use).

MVP gate (ADR-0007): black/exposure, freeze/motion and blur. Scene boundaries,
audio-driven scoring and semantic quality are post-MVP (P001).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - static checking only
    import numpy as np

# Bump this when metric formulas/thresholds change so analysis caches built
# with an older version are invalidated (ADR-0004 §7: analyzer_version).
METRICS_VERSION = "t002-1"

# Versioned metric thresholds (ADR-0004 §5) — not hidden mutable preferences.
# Chosen so synthetic tests are unambiguous; real tuning happens later against
# the acceptance corpus (bump METRICS_VERSION when tuning).
DARK_THRESHOLD = 0.05          # pixels below this luminance count as near-black
HIGHLIGHT_THRESHOLD = 0.98     # pixels above this count as clipped/overexposed
FREEZE_MOTION_THRESHOLD = 1e-4  # mean abs diff below this = frozen/static


def to_gray(frame: "np.ndarray") -> "np.ndarray":
    """Convert a frame to float32 [0,1] luminance.

    Accepts 2D (already gray) or 3D (H, W, 3|4) arrays in **BGR order**;
    4-channel inputs use the first three channels. uint8 input is scaled by
    1/255; float input is assumed to be already in [0,1] (never silently
    re-scaled). Other unsigned widths (e.g. uint16) are out of contract —
    the sampler produces uint8. No cv2.
    """
    import numpy as np  # lazy: AGENTS.md import rule

    arr = np.asarray(frame)
    if arr.ndim == 2:
        gray = arr.astype(np.float32)
        return gray / 255.0 if arr.dtype.kind == "u" else gray
    bgr = arr[..., :3].astype(np.float32)
    if arr.dtype.kind == "u":
        bgr = bgr / 255.0
    # Rec.601 luma with BGR weights — same result as
    # cv2.cvtColor(..., COLOR_BGR2GRAY): B*0.114 + G*0.587 + R*0.299.
    return bgr[..., 0] * 0.114 + bgr[..., 1] * 0.587 + bgr[..., 2] * 0.299


def mean_luminance(gray: "np.ndarray") -> float:
    """Mean luminance in [0,1]. Low values indicate dark/black frames."""
    import numpy as np  # lazy: AGENTS.md import rule

    return float(np.mean(gray))


def dark_ratio(gray: "np.ndarray", threshold: float = DARK_THRESHOLD) -> float:
    """Fraction of near-black pixels in [0,1] (black lead-in rejection)."""
    import numpy as np  # lazy: AGENTS.md import rule

    return float(np.mean(gray < threshold))


def clipped_highlight_ratio(gray: "np.ndarray",
                            threshold: float = HIGHLIGHT_THRESHOLD) -> float:
    """Fraction of clipped/overexposed pixels in [0,1] (exposure rejection)."""
    import numpy as np  # lazy: AGENTS.md import rule

    return float(np.mean(gray > threshold))


def frame_difference(prev_gray: "np.ndarray", curr_gray: "np.ndarray") -> float:
    """Mean absolute frame difference — motion energy in [0,1]."""
    import numpy as np  # lazy: AGENTS.md import rule

    return float(np.mean(np.abs(curr_gray - prev_gray)))


def is_frozen(prev_gray: "np.ndarray", curr_gray: "np.ndarray",
              threshold: float = FREEZE_MOTION_THRESHOLD) -> bool:
    """True when consecutive frames are effectively static (freeze rejection)."""
    return frame_difference(prev_gray, curr_gray) < threshold


def laplacian_variance(gray: "np.ndarray") -> float:
    """Variance of the discrete Laplacian — sharpness/blur metric.

    High values mean sharp edges; flat images approach ~0. Pure numpy
    (4-neighbour Laplacian via slicing) — no cv2 required. Frames with any
    dimension < 3 have an empty interior and are reported as 0.0 (no texture
    ⇒ no sharpness), never NaN.
    """
    import numpy as np  # lazy: AGENTS.md import rule

    g = gray.astype(np.float64)
    if g.shape[0] < 3 or g.shape[1] < 3:
        return 0.0
    inner = g[1:-1, 1:-1]
    lap = (4.0 * inner
           - g[:-2, 1:-1] - g[2:, 1:-1]
           - g[1:-1, :-2] - g[1:-1, 2:])
    return float(np.var(lap))


def frame_pair_metrics(prev_frame: "np.ndarray", curr_frame: "np.ndarray") -> "dict[str, float | bool]":
    """Composite metrics for one sampled frame pair (used by T003 envelopes).

    Returns scalar values (floats plus a bool `frozen`) so they can feed
    `ClipAnalysis` envelopes. Both frames must share the same shape.
    """
    prev = to_gray(prev_frame)
    curr = to_gray(curr_frame)
    return {
        "luminance": mean_luminance(curr),
        "dark_ratio": dark_ratio(curr),
        "highlight_ratio": clipped_highlight_ratio(curr),
        "motion": frame_difference(prev, curr),
        "frozen": is_frozen(prev, curr),
        "sharpness": laplacian_variance(curr),
    }
