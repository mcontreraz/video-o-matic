"""Tests for videoomatic.audio — the master audio mix (Phase F, T029).

Covers FR-E07/E18 and ADR-0007 acceptance:
- source audio unchanged without BGM (in clip order, no tempo/pitch transform)
- source muted when BGM exists (BGM is the only musical anchor)
- VO intro/outro placement + ducking of the bed by duck_source_db
- loudness within 0.5 LU of -14, true peak <= -1 dBTP (E4-4)
- silent clips keep VO/BGM (E4-3)
- master is lossless float32 PCM (zero lossy encodes in the chain)
"""

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

from videoomatic.audio import (
    db_to_linear,
    duck_gain_db,
    linear_to_db,
    mix_master_audio,
)
from videoomatic.models import (
    ClipConfig,
    OverlayConfig,
    Project,
    TransitionConfig,
    VoiceOverConfig,
)

SR = 48000


def make_clip(path: Path, freq: float, duration: float, with_audio: bool = True):
    """Tiny H.264 clip with (optional) sine audio via ffmpeg lavfi."""
    cmd = ["ffmpeg", "-y", "-v", "error",
           "-f", "lavfi", "-i", f"testsrc=duration={duration}:r=30:size=160x90"]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency={freq}:duration={duration}",
                "-shortest", "-c:v", "libx264", "-c:a", "aac",
                "-pix_fmt", "yuv420p", str(path)]
    else:
        cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(cmd, check=True)


def make_tone(path: Path, freq: float, duration: float, amp: float = 0.5):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", f"sine=frequency={freq}:duration={duration}:sample_rate=48000",
         "-af", f"volume={amp}", str(path)],
        check=True)


def load_mono(path: str | Path, sr: int = SR) -> np.ndarray:
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1",
         "-ar", str(sr), "-f", "f32le", "-"],
        capture_output=True)
    return np.frombuffer(proc.stdout, dtype=np.float32)


def dominant_freq(y: np.ndarray, sr: int = SR) -> float:
    win = np.hanning(len(y))
    spec = np.abs(np.fft.rfft(y * win))
    freqs = np.fft.rfftfreq(len(y), 1.0 / sr)
    return freqs[np.argmax(spec)]


def band_peak(y: np.ndarray, freq: float, width: float = 20, sr: int = SR) -> float:
    win = np.hanning(len(y))
    spec = np.abs(np.fft.rfft(y * win))
    freqs = np.fft.rfftfreq(len(y), 1.0 / sr)
    mask = np.abs(freqs - freq) < width
    return float(spec[mask].max())


def loudness_of(path: str | Path) -> tuple[float, float]:
    """(integrated LUFS, true peak dBFS) via ffmpeg ebur128 (peak=true)."""
    proc = subprocess.run(
        ["ffmpeg", "-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True, text=True)
    integ = [float(m.group(1)) for l in proc.stderr.splitlines()
             if (m := re.match(r"^\s*I:\s+(-?[\d.]+)\s+LUFS\s*$", l))]
    peak = [float(m.group(1)) for l in proc.stderr.splitlines()
            if (m := re.match(r"^\s*Peak:\s+(-?[\d.]+)\s+dBFS\s*$", l))]
    return integ[-1], peak[-1]


def make_project(*sources, vo=None, bgm=None):
    return Project(
        name="audio-test",
        sources=[ClipConfig(source_path=str(p), duration_sec=d, **kw)
                 for p, d, kw in sources],
        transition=TransitionConfig(kind="cut", duration_sec=0.0),
        overlays=OverlayConfig(),
        voice_over=vo or VoiceOverConfig(),
        background_music=bgm,
    )


class TestGainHelpers(unittest.TestCase):
    def test_duck_gain_active_inactive(self):
        self.assertEqual(duck_gain_db(-12.0, True), -12.0)
        self.assertEqual(duck_gain_db(-12.0, False), 0.0)

    def test_db_linear_roundtrip(self):
        self.assertAlmostEqual(db_to_linear(-12.0), 0.251, places=3)
        self.assertAlmostEqual(linear_to_db(db_to_linear(-6.0)), -6.0, places=6)
        with self.assertRaises(ValueError):
            linear_to_db(0.0)


class TestAudioMix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import shutil

        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            raise unittest.SkipTest("ffmpeg/ffprobe required")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        make_clip(cls.dir / "clip440.mp4", 440.0, 3.0)          # 3s @ 440 Hz
        make_clip(cls.dir / "clip660.mp4", 660.0, 1.0)          # 1s @ 660 Hz
        make_clip(cls.dir / "silent.mp4", 0.0, 2.0, with_audio=False)
        make_tone(cls.dir / "intro.wav", 330.0, 0.5)            # 0.5 s @ 330 Hz
        make_tone(cls.dir / "outro.wav", 880.0, 0.5)            # 0.5 s @ 880 Hz
        make_tone(cls.dir / "bgm.wav", 550.0, 4.0)              # 4 s @ 550 Hz
        make_tone(cls.dir / "loud_bgm.wav", 550.0, 3.0, amp=0.98)  # near full-scale

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_no_bgm_source_unchanged_and_lossless(self):
        # Sin BGM: el audio fuente se concatena EN ORDEN sin transformar (E4-2,
        # ADR-0007), y el master es PCM float32 — 0 encodes lossy (T029).
        project = make_project((self.dir / "clip440.mp4", 3.0, {}),
                               (self.dir / "clip660.mp4", 1.0, {}))
        out = self.dir / "master1.wav"
        mix_master_audio(project, str(out))
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_name,sample_fmt,sample_rate,duration",
             "-of", "json", str(out)], capture_output=True, text=True)
        import json

        stream = json.loads(probe.stdout)["streams"][0]
        self.assertEqual(stream["codec_name"], "pcm_f32le")   # lossless
        self.assertEqual(stream["sample_fmt"], "flt")
        self.assertEqual(stream["sample_rate"], "48000")
        self.assertAlmostEqual(float(stream["duration"]), 4.0, places=2)
        y = load_mono(out)
        # Primera mitad: 440 Hz; segunda: 660 Hz (orden + frecuencia intactos).
        self.assertAlmostEqual(dominant_freq(y[: int(2.9 * SR)]), 440.0, delta=4)
        self.assertAlmostEqual(dominant_freq(y[int(3.1 * SR):]), 660.0, delta=4)

    def test_loudness_acceptance(self):
        # E4-4: loudness integrada dentro de 0.5 LU de -14 y true peak <= -1 dBTP.
        project = make_project((self.dir / "clip440.mp4", 3.0, {}))
        out = self.dir / "master_lufs.wav"
        mix_master_audio(project, str(out))
        lufs, tpk = loudness_of(out)
        self.assertAlmostEqual(lufs, -14.0, delta=0.5)
        self.assertLessEqual(tpk, -1.0)

    def test_with_bgm_source_muted(self):
        # Con BGM: el audio incidental de los videos se SILENCIA (ADR-0007);
        # el único ancla musical es la BGM (550 Hz).
        project = make_project((self.dir / "clip440.mp4", 3.0, {}),
                               (self.dir / "clip660.mp4", 1.0, {}),
                               bgm=str(self.dir / "bgm.wav"))
        out = self.dir / "master_bgm.wav"
        mix_master_audio(project, str(out))
        y = load_mono(out)
        self.assertAlmostEqual(dominant_freq(y), 550.0, delta=4)
        self.assertLess(band_peak(y, 440.0), band_peak(y, 550.0) * 0.05)
        self.assertLess(band_peak(y, 660.0), band_peak(y, 550.0) * 0.05)

    def test_ducking_during_vo(self):
        # E4-1: durante el VO el audio fuente baja duck_source_db y vuelve.
        vo = VoiceOverConfig(outro_path=str(self.dir / "outro.wav"),
                             duck_source_db=-12.0)
        project = make_project((self.dir / "clip440.mp4", 3.0, {}), vo=vo)
        out = self.dir / "master_duck.wav"
        mix_master_audio(project, str(out))
        y = load_mono(out)
        before = band_peak(y[int(1.0 * SR):int(2.0 * SR)], 440.0)
        during = band_peak(y[int(2.6 * SR):int(2.95 * SR)], 440.0)
        ratio = during / before
        self.assertGreater(ratio, 0.15)      # ~0.25 = 10^(-12/20)
        self.assertLess(ratio, 0.35)
        # El VO (880 Hz) está presente al final.
        self.assertGreater(band_peak(y[int(2.6 * SR):int(2.95 * SR)], 880.0), 0.0)

    def test_vo_intro_at_start(self):
        vo = VoiceOverConfig(intro_path=str(self.dir / "intro.wav"))
        project = make_project((self.dir / "clip440.mp4", 3.0, {}), vo=vo)
        out = self.dir / "master_intro.wav"
        mix_master_audio(project, str(out))
        y = load_mono(out)
        self.assertAlmostEqual(dominant_freq(y[: int(0.45 * SR)]), 330.0, delta=4)
        self.assertAlmostEqual(dominant_freq(y[int(0.7 * SR):int(2.5 * SR)]),
                               440.0, delta=4)

    def test_silent_clip_keeps_vo(self):
        # E4-3: clips mudos no rompen el mix; el maestro conserva el audio vivo.
        vo = VoiceOverConfig(intro_path=str(self.dir / "intro.wav"))
        project = make_project((self.dir / "silent.mp4", 2.0, {}),
                               (self.dir / "clip440.mp4", 2.0, {}), vo=vo)
        out = self.dir / "master_silent.wav"
        mix_master_audio(project, str(out))
        y = load_mono(out)
        self.assertAlmostEqual(dominant_freq(y[int(0.05 * SR):int(0.45 * SR)]),
                               330.0, delta=4)         # intro sobre clip mudo
        self.assertAlmostEqual(dominant_freq(y[int(2.3 * SR):int(3.8 * SR)]),
                               440.0, delta=4)         # clip vivo intacto

    def test_loud_bgm_true_peak_ceiling(self):
        # BGM casi full-scale: el ceiling true-peak debe quedar <= -1 dBTP.
        project = make_project((self.dir / "silent.mp4", 3.0, {}),
                               bgm=str(self.dir / "loud_bgm.wav"))
        out = self.dir / "master_loud.wav"
        mix_master_audio(project, str(out))
        lufs, tpk = loudness_of(out)
        self.assertAlmostEqual(lufs, -14.0, delta=0.5)
        self.assertLessEqual(tpk, -1.0)

    def test_missing_bgm_raises(self):
        project = make_project((self.dir / "clip440.mp4", 2.0, {}),
                               bgm=str(self.dir / "nope.wav"))
        with self.assertRaises(FileNotFoundError):
            mix_master_audio(project, str(self.dir / "x.wav"))

    def test_deterministic(self):
        project = make_project((self.dir / "clip440.mp4", 3.0, {}))
        a, b = self.dir / "det_a.wav", self.dir / "det_b.wav"
        mix_master_audio(project, str(a))
        mix_master_audio(project, str(b))
        self.assertTrue(np.array_equal(load_mono(a), load_mono(b)))


if __name__ == "__main__":
    unittest.main()
