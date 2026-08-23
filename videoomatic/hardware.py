"""Multi-platform hardware discovery & acceleration selection (ADR-0001).

Detects the host (macOS / Windows / Linux, Apple Silicon, cores, RAM, GPU) and
picks the best FFmpeg acceleration path for it. The selection is grounded in
**what FFmpeg actually exposes** (its encoder and hwaccel lists), never in
hardcoded GPU assumptions, and always ends in a software fallback
(`libx264` / `libx265`).

Everything here is optional and cached: the package imports, tests and the
pipeline run fine without FFmpeg or a GPU — the pickers are pure functions
over the encoder/hwaccel sets.

Usage:
    caps = hardware.detect()
    codec = caps.encode_codec        # e.g. "h264_videotoolbox" / "h264_nvenc"
    hwaccel = caps.hwaccel           # e.g. "videotoolbox" / "d3d11va" / "vaapi"
    workers = caps.parallel_workers  # for segment pre-processing / batch
"""

from __future__ import annotations

import functools
import os
import platform as _platform_mod
import shutil
import subprocess
import sys
from dataclasses import dataclass

FFMPEG_TIMEOUT_SEC = 10

# Per-platform encoder preference chains. The first encoder present in FFmpeg
# wins; the software codec at the end is always available.
_H264_ENCODERS = {
    "macos": ["h264_videotoolbox", "libx264"],
    "windows": ["h264_nvenc", "h264_amf", "h264_qsv", "libx264"],
    "linux": ["h264_nvenc", "h264_vaapi", "libx264"],
    "other": ["libx264"],
}
_HEVC_ENCODERS = {
    "macos": ["hevc_videotoolbox", "libx265"],
    "windows": ["hevc_nvenc", "hevc_amf", "hevc_qsv", "libx265"],
    "linux": ["hevc_nvenc", "hevc_vaapi", "libx265"],
    "other": ["libx265"],
}
_HWACCELS = {
    "macos": "videotoolbox",
    "windows": "d3d11va",
    "linux": "vaapi",
}


@dataclass(frozen=True)
class RenderCapabilities:
    """What the host offers and what the pipeline should use."""

    platform: str                 # "macos" | "windows" | "linux" | "other"
    arch: str                     # "arm64" | "x86_64" | ...
    apple_silicon: bool
    cpu_cores: int
    ram_gb: float
    gpu_vendor: str | None        # "apple" | "nvidia" | "amd" | "intel" | None
    ffmpeg_available: bool
    hwaccel: str | None           # ffmpeg -hwaccel value or None (software)
    encode_codec: str             # chosen ffmpeg encoder name
    software_fallback: str        # "libx264" | "libx265"
    supports_hevc: bool
    parallel_workers: int         # recommended multiprocessing workers

    def summary(self) -> str:
        lines = [
            f"platform:    {self.platform} ({self.arch})"
            + (" — Apple Silicon" if self.apple_silicon else ""),
            f"CPU cores:   {self.cpu_cores}",
            f"RAM:         {self.ram_gb:.1f} GB",
            f"GPU:         {self.gpu_vendor or 'unknown'}",
            f"FFmpeg:      {'found' if self.ffmpeg_available else 'NOT FOUND'}",
            f"hw decode:   {self.hwaccel or 'none (software)'}",
            f"encode:      {self.encode_codec}  (fallback {self.software_fallback})",
            f"HEVC:        {'yes' if self.supports_hevc else 'no'}",
            f"workers:     {self.parallel_workers}",
        ]
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Platform probes (stdlib only, always safe)
# --------------------------------------------------------------------------- #

def _platform() -> str:
    if sys.platform.startswith("darwin"):
        return "macos"
    if sys.platform.startswith("win32"):
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    return "other"


def _arch() -> str:
    return _platform_mod.machine() or "unknown"


def _apple_silicon() -> bool:
    return _platform() == "macos" and _arch() == "arm64"


def _cpu_cores() -> int:
    return os.cpu_count() or 1


def _ram_gb() -> float:
    """Best-effort total RAM in GB (sysconf / ctypes); 0.0 when unknown."""
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page = os.sysconf("SC_PAGE_SIZE")
        if pages > 0 and page > 0:
            return round(pages * page / (1024**3), 1)
    except (AttributeError, OSError, ValueError):
        pass
    if sys.platform == "win32":
        try:
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return round(status.ullTotalPhys / (1024**3), 1)
        except Exception:  # pragma: no cover - windows-only, best-effort
            return 0.0
    return 0.0


def _gpu_vendor() -> str | None:
    """Cheap, best-effort GPU vendor probe. Never blocks for long."""
    if _platform() == "macos":
        return "apple"
    if shutil.which("nvidia-smi"):
        return "nvidia"
    if _platform() == "linux" and os.path.exists("/dev/dri/renderD128"):
        return "intel-or-amd (vaapi)"
    return None


# --------------------------------------------------------------------------- #
# FFmpeg capability probes (cached; safe when ffmpeg is missing)
# --------------------------------------------------------------------------- #

@functools.lru_cache(maxsize=1)
def ffmpeg_encoders() -> set[str]:
    """Set of encoder names FFmpeg reports, e.g. {"h264_nvenc", "libx264"}."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SEC,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return set()
    if result.returncode != 0:
        return set()
    encoders = set()
    for line in result.stdout.splitlines():
        # format: " V....D h264_nvenc  NVIDIA NVENC H.264 encoder (codec h264)"
        parts = line.split()
        if len(parts) >= 2 and parts[0].strip() and "=" not in parts[1]:
            encoders.add(parts[1])
    return encoders


@functools.lru_cache(maxsize=1)
def ffmpeg_hwaccels() -> set[str]:
    """Set of hwaccel names FFmpeg reports, e.g. {"videotoolbox", "vaapi"}."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-hwaccels"],
            capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SEC,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return set()
    if result.returncode != 0:
        return set()
    return {line.strip() for line in result.stdout.splitlines()
            if line.strip() and not line.startswith("Hardware")}


# --------------------------------------------------------------------------- #
# Pure selection logic (unit-tested)
# --------------------------------------------------------------------------- #

def _first_available(chain: list[str], available: set[str], fallback: str) -> str:
    for name in chain:
        if name in available:
            return name
    return fallback


def _pick_hwaccel(platform: str, hwaccels: set[str]) -> str | None:
    preferred = _HWACCELS.get(platform)
    if preferred and preferred in hwaccels:
        return preferred
    return None


def _pick_codec(platform: str, encoders: set[str],
                prefer_hevc: bool = False) -> tuple[str, bool]:
    if prefer_hevc:
        chain = _HEVC_ENCODERS.get(platform, _HEVC_ENCODERS["other"])
        return _first_available(chain, encoders, "libx265"), True
    chain = _H264_ENCODERS.get(platform, _H264_ENCODERS["other"])
    return _first_available(chain, encoders, "libx264"), False


def resolve_codec(preferred: str, platform: str, encoders: set[str]) -> str:
    """Map a preferred codec name to one available on this host.

    A macOS-specific preference (e.g. "h264_videotoolbox") becomes the best
    available equivalent on Windows/Linux (nvenc/amf/qsv/vaapi), keeping the
    same H.264/HEVC family, and falls back to the software encoder.
    """
    if preferred in encoders:
        return preferred
    prefer_hevc = "hevc" in preferred.lower() or "265" in preferred
    codec, _ = _pick_codec(platform, encoders, prefer_hevc=prefer_hevc)
    return codec


def _supports_hevc(encoders: set[str]) -> bool:
    """True when any encoder exposes HEVC (covers hevc_* and libx265)."""
    return any(e.startswith("hevc_") or "265" in e for e in encoders)


# --------------------------------------------------------------------------- #
# Full detection (cached)
# --------------------------------------------------------------------------- #

@functools.lru_cache(maxsize=1)
def detect() -> RenderCapabilities:
    """Detect the host and return the recommended render capabilities."""
    plat = _platform()
    arch = _arch()
    encoders = ffmpeg_encoders()
    hwaccels = ffmpeg_hwaccels()
    ffmpeg_ok = bool(encoders or hwaccels)
    hwaccel = _pick_hwaccel(plat, hwaccels)
    codec, is_hevc = _pick_codec(plat, encoders)
    if encoders and codec not in encoders:
        # The software fallback itself is missing (unusual build): use any
        # available H.264/HEVC encoder rather than reporting a ghost codec.
        candidates = [e for e in encoders if "264" in e or "265" in e]
        if candidates:
            codec = sorted(candidates)[0]
            is_hevc = _supports_hevc({codec})
    cores = _cpu_cores()
    return RenderCapabilities(
        platform=plat,
        arch=arch,
        apple_silicon=_apple_silicon(),
        cpu_cores=cores,
        ram_gb=_ram_gb(),
        gpu_vendor=_gpu_vendor(),
        ffmpeg_available=ffmpeg_ok,
        hwaccel=hwaccel,
        encode_codec=codec,
        software_fallback="libx265" if is_hevc else "libx264",
        supports_hevc=_supports_hevc(encoders),
        parallel_workers=max(1, min(cores, 8)),
    )
