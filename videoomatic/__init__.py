"""video-o-matic — automatic BPM-synced music-video mix compiler.

Given N input video files and a music track, it detects the BPM, extracts a
configurable duration from each clip, sequences them with transitions aligned
to the beat grid, applies text/logo overlays, mixes voice-over, and exports in
16:9 (YouTube) and 9:16 (TikTok/Shorts). See doc/discovery.md (ADR-0001, ADR-0002).
"""

__version__ = "0.1.0"
