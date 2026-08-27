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
import unittest.mock as mock
from pathlib import Path

import numpy as np

from videoomatic.audio import (
    db_to_linear,
    duck_gain_db,
    linear_to_db,
    mix_master_audio,
)
from videoomatic.models import (
    AudioAnalysis,
    ClipConfig,
    OverlayConfig,
    Project,
    SelectedClipRange,
    TransitionConfig,
    VoiceOverConfig,
)

SR = 48000


def make_clip(path: Path, freq: float, duration: float, with_audio: bool = True,
              audio_duration: float | None = None):
    """Tiny H.264 clip with (optional) sine audio via ffmpeg lavfi."""
    cmd = ["ffmpeg", "-y", "-v", "error",
           "-f", "lavfi", "-i", f"testsrc=duration={duration}:r=30:size=160x90"]
    if with_audio:
        aud = audio_duration if audio_duration is not None else duration
        cmd += ["-f", "lavfi", "-i", f"sine=frequency={freq}:duration={aud}",
                "-shortest", "-c:v", "libx264", "-c:a", "aac",
                "-pix_fmt", "yuv420p", str(path)]
    else:
        cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(cmd, check=True)


def make_dual_tone_clip(path: Path, total: float = 5.0, cut: float = 2.0,
                        f1: float = 300.0, f2: float = 600.0):
    """Clip whose audio is f1 for [0, cut) then f2 for [cut, total)."""
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i", f"testsrc=duration={total}:r=30:size=160x90",
         "-f", "lavfi", "-i",
         f"sine=frequency={f1}:duration={cut}:sample_rate=48000",
         "-f", "lavfi", "-i",
         f"sine=frequency={f2}:duration={total - cut}:sample_rate=48000",
         "-filter_complex",
         "[1:a][2:a]concat=n=2:v=0:a=1[a]",
         "-map", "0:v", "-map", "[a]", "-c:v", "libx264", "-c:a", "aac",
         "-pix_fmt", "yuv420p", str(path)],
        check=True)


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


def make_project(*sources, vo=None, transition=None, **clip_kw):
    return Project(
        name="audio-test",
        sources=[ClipConfig(source_path=str(p), duration_sec=d,
                            **{**clip_kw, **kw})
                 for p, d, kw in sources],
        transition=transition or TransitionConfig(kind="cut", duration_sec=0.0),
        overlays=OverlayConfig(),
        voice_over=vo or VoiceOverConfig(),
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
        make_clip(cls.dir / "clip440_2s.mp4", 440.0, 2.0)       # 2s @ 440 Hz
        make_clip(cls.dir / "clip660.mp4", 660.0, 1.0)          # 1s @ 660 Hz
        make_clip(cls.dir / "clip770_2s.mp4", 770.0, 2.0)       # 2s @ 770 Hz
        make_clip(cls.dir / "silent.mp4", 0.0, 2.0, with_audio=False)
        make_clip(cls.dir / "short_audio.mp4", 440.0, 2.0, audio_duration=1.0)
        make_dual_tone_clip(cls.dir / "dual.mp4")               # 300→600 @ 5s
        make_tone(cls.dir / "intro.wav", 330.0, 0.5)            # 0.5 s @ 330 Hz
        make_tone(cls.dir / "outro.wav", 880.0, 0.5)            # 0.5 s @ 880 Hz
        # Fuentes WAV de duración EXACTA para el test de crossfade (AAC
        # acorta el audio decodificado por el preroll del encoder).
        make_tone(cls.dir / "a440.wav", 440.0, 2.0)
        make_tone(cls.dir / "a770.wav", 770.0, 2.0)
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

    def test_ducking_during_vo_and_return(self):
        # E4-1: durante el VO el audio fuente baja duck_source_db y VUELVE
        # después. Ventanas de IGUAL longitud (0.3s) para comparar FFTs
        # (PR #14 review: el test anterior comparaba ventanas desiguales).
        vo = VoiceOverConfig(intro_path=str(self.dir / "intro.wav"),
                             duck_source_db=-12.0)
        project = make_project((self.dir / "clip440.mp4", 3.0, {}), vo=vo)
        out = self.dir / "master_duck.wav"
        mix_master_audio(project, str(out))
        y = load_mono(out)
        w = int(0.3 * SR)
        during = band_peak(y[int(0.1 * SR):int(0.1 * SR) + w], 440.0)
        after = band_peak(y[int(1.0 * SR):int(1.0 * SR) + w], 440.0)
        ratio = during / after
        self.assertGreater(ratio, 0.15)      # ~0.25 = 10^(-12/20)
        self.assertLess(ratio, 0.35)
        self.assertGreater(after, 0.0)       # volvió a nivel completo
        # El VO (330 Hz) está presente durante su ventana.
        self.assertGreater(band_peak(y[int(0.1 * SR):int(0.1 * SR) + w], 330.0), 0.0)

    def test_ducking_outro_before_window_full(self):
        # La cama está a nivel completo ANTES de la ventana del outro.
        vo = VoiceOverConfig(outro_path=str(self.dir / "outro.wav"),
                             duck_source_db=-12.0)
        project = make_project((self.dir / "clip440.mp4", 3.0, {}), vo=vo)
        out = self.dir / "master_duck_outro.wav"
        mix_master_audio(project, str(out))
        y = load_mono(out)
        w = int(0.3 * SR)
        before = band_peak(y[int(1.0 * SR):int(1.0 * SR) + w], 440.0)
        during = band_peak(y[int(2.6 * SR):int(2.6 * SR) + w], 440.0)
        self.assertGreater(during / before, 0.15)
        self.assertLess(during / before, 0.35)

    def test_ranges_drive_source_fragment(self):
        # PR #14 review: el rango automático persistido (start_sec=3) decide el
        # fragmento — no el offset manual del proyecto (normalmente 0).
        rng = SelectedClipRange(clip_index=0, start_sec=3.0, duration_sec=1.5,
                                automatic=True, candidate_index=2, score=0.9)
        project = make_project((self.dir / "dual.mp4", 2.0, {}))
        out = self.dir / "master_ranges.wav"
        mix_master_audio(project, str(out), ranges=[rng])
        y = load_mono(out)
        self.assertAlmostEqual(dominant_freq(y), 600.0, delta=4)   # desde t=3s
        out2 = self.dir / "master_no_ranges.wav"
        mix_master_audio(project, str(out2))                       # offset 0
        self.assertAlmostEqual(dominant_freq(load_mono(out2)), 300.0, delta=4)

    def test_short_audio_segments_stay_aligned(self):
        # PR #14 review: un clip de 2s con solo 1s de audio no adelanta a los
        # siguientes — cada segmento se rellena/recorta a su duración exacta.
        project = make_project((self.dir / "short_audio.mp4", 2.0, {}),
                               (self.dir / "clip660.mp4", 1.0, {}))
        out = self.dir / "master_short.wav"
        mix_master_audio(project, str(out))
        y = load_mono(out)
        # El 660 debe estar en [2.2, 2.9] (su posición correcta)…
        self.assertGreater(
            band_peak(y[int(2.2 * SR):int(2.9 * SR)], 660.0),
            band_peak(y[int(1.2 * SR):int(1.9 * SR)], 660.0) + 1.0)
        # …y NO en [1.2, 1.9] (el bug lo adelantaba a t≈1).
        self.assertLess(band_peak(y[int(1.2 * SR):int(1.9 * SR)], 660.0), 1.0)

    def test_mute_source_silences_clip(self):
        # PR #14 review: ClipConfig.mute_source se respeta — sin BGM un clip
        # marcado mudo no reaparece en el master.
        project = make_project((self.dir / "clip440.mp4", 3.0, {}),
                               (self.dir / "clip660.mp4", 1.0, {}),
                               mute_source=True)   # aplica a AMBOS clips
        out = self.dir / "master_mute.wav"
        mix_master_audio(project, str(out))
        y = load_mono(out)
        self.assertLess(band_peak(y, 440.0), 1.0)
        self.assertLess(band_peak(y, 660.0), 1.0)

    def test_equal_power_crossfade_gains(self):
        # FR-E18 / ADR-0003 §7: crossfade de audio equal-power centrado en la
        # ventana del Director [C−td/2, C+td/2]. Ganancias ~1 / 0.707 / 0 en
        # inicio / centro / fin (cos² + sin² = 1). Fuentes WAV de duración
        # exacta (el AAC acortaría el audio por el preroll).
        transition = TransitionConfig(kind="crossfade", duration_sec=1.0)
        project = make_project((self.dir / "a440.wav", 2.0, {}),
                               (self.dir / "a770.wav", 2.0, {}),
                               transition=transition)
        out = self.dir / "master_xfade.wav"
        mix_master_audio(project, str(out))
        y = load_mono(out)
        w = int(0.05 * SR)                      # ventana estrecha (ganancia cte)
        start = band_peak(y[int(1.45 * SR):int(1.45 * SR) + w], 440.0)
        end = band_peak(y[int(2.55 * SR):int(2.55 * SR) + w], 770.0)
        self.assertGreater(start, 0.0)
        self.assertGreater(end, 0.0)
        # Centro (C=2.0): el outgoing termina su contenido en 2.0 y el incoming
        # empieza en 2.0 → medir cada banda dentro de su propio contenido.
        c440 = band_peak(y[int(1.95 * SR):int(2.0 * SR)], 440.0)
        c770 = band_peak(y[int(2.0 * SR):int(2.05 * SR)], 770.0)
        self.assertAlmostEqual(c440 / start, 0.7071, delta=0.1)
        self.assertAlmostEqual(c770 / end, 0.7071, delta=0.1)

    def test_auto_cue_plan_drives_real_audio_overlap(self):
        from videoomatic.mix_planner import plan_mix

        transition = TransitionConfig(kind="crossfade", duration_sec=0.5)
        project = make_project((self.dir / "a440.wav", 2.0, {}),
                               (self.dir / "a770.wav", 2.0, {}),
                               transition=transition)
        analyses = (
            AudioAnalysis(duration_sec=2.0, sample_rate=SR,
                          audible_start_sec=0.0, audible_end_sec=1.5),
            AudioAnalysis(duration_sec=2.0, sample_rate=SR,
                          audible_start_sec=0.5, audible_end_sec=2.0),
        )
        plan = plan_mix(project, analyses, phase_lock_available=False)
        out = self.dir / "master-autocue.wav"
        mix_master_audio(project, str(out), mix_plan=plan)
        y = load_mono(out)

        self.assertAlmostEqual(len(y) / SR, 2.5, places=2)
        overlap = y[int(1.10 * SR):int(1.40 * SR)]
        self.assertGreater(band_peak(overlap, 440.0), 1.0)
        self.assertGreater(band_peak(overlap, 770.0), 1.0)

    def test_fully_silent_master(self):
        # PR #14 review: proyecto sin ninguna fuente audible (video sin audio,
        # sin VO/BGM) → loudnorm no puede aplicar (input_i=−inf) → el master
        # conserva el PCM silencioso de duración exacta, sin crash.
        project = make_project((self.dir / "silent.mp4", 2.0, {}))
        out = self.dir / "master_silent_all.wav"
        mix_master_audio(project, str(out))
        import json

        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_name,sample_fmt,duration",
             "-of", "json", str(out)], capture_output=True, text=True)
        stream = json.loads(probe.stdout)["streams"][0]
        self.assertEqual(stream["codec_name"], "pcm_f32le")
        self.assertAlmostEqual(float(stream["duration"]), 2.0, places=2)
        y = load_mono(out)
        self.assertAlmostEqual(float(np.max(np.abs(y))), 0.0, places=6)

    def test_opus_priming_is_padded_to_exact_master_duration(self):
        # T059 regression: MP4/Opus may decode 48 samples short (1.999 s for
        # a 2.000 s clip). The master must still contain exactly 96,000 frames.
        source = self.dir / "opus_priming.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "testsrc=duration=2:r=25:size=160x90",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=2:sample_rate=48000",
             "-c:v", "libx264", "-c:a", "libopus", "-shortest", str(source)],
            check=True)
        project = make_project((source, 2.0, {}))
        out = self.dir / "master_opus.wav"
        mix_master_audio(project, str(out), total_sec=2.0)
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=duration_ts,time_base,duration",
             "-of", "json", str(out)], capture_output=True, text=True,
            check=True)
        import json

        stream = json.loads(probe.stdout)["streams"][0]
        self.assertEqual(int(stream["duration_ts"]), 2 * SR)
        self.assertEqual(stream["time_base"], f"1/{SR}")

    def test_vo_fades_wrap_both_edges_of_intro_and_outro(self):
        # Ambos fades envuelven CADA locución. En particular, el outro debe
        # aplicar los fades antes de adelay para que sus tiempos sean locales.
        vo = VoiceOverConfig(intro_path=str(self.dir / "intro.wav"),
                             outro_path=str(self.dir / "outro.wav"),
                             fade_in_ms=100, fade_out_ms=100)
        project = make_project((self.dir / "silent.mp4", 2.0, {}), vo=vo)
        out = self.dir / "master_fades.wav"
        mix_master_audio(project, str(out))
        y = load_mono(out)
        w = int(0.03 * SR)

        def peak(at: float, freq: float) -> float:
            start = int(at * SR)
            return band_peak(y[start:start + w], freq)

        intro_mid = peak(0.23, 330.0)
        self.assertLess(peak(0.01, 330.0), intro_mid * 0.5)
        self.assertLess(peak(0.46, 330.0), intro_mid * 0.5)
        outro_mid = peak(1.73, 880.0)
        self.assertLess(peak(1.51, 880.0), outro_mid * 0.5)
        self.assertLess(peak(1.96, 880.0), outro_mid * 0.5)

    def test_atomic_publish_no_tmp_left(self):
        # PR #14 review: la salida se publica atómicamente (.tmp → rename);
        # no quedan temporales en el directorio destino.
        project = make_project((self.dir / "clip440.mp4", 3.0, {}))
        out = self.dir / "master_atomic.wav"
        mix_master_audio(project, str(out))
        leftovers = [p.name for p in self.dir.iterdir() if ".tmp" in p.name]
        self.assertEqual(leftovers, [])

    def test_truncated_candidate_preserves_previous_master(self):
        project = make_project((self.dir / "clip440.mp4", 3.0, {}))
        out = self.dir / "master_previous.wav"
        previous = b"PREVIOUS-MASTER"
        out.write_bytes(previous)

        def write_short_candidate(_src, dst, *_args):
            import shutil
            shutil.copyfile(self.dir / "intro.wav", dst)  # 0.5 s, expected 3 s

        with mock.patch("videoomatic.audio._loudnorm_apply",
                        side_effect=write_short_candidate):
            with self.assertRaisesRegex(RuntimeError, "duration"):
                mix_master_audio(project, str(out))
        self.assertEqual(out.read_bytes(), previous)
        self.assertFalse(out.with_suffix(".wav.tmp").exists())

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

    def test_deterministic(self):
        project = make_project((self.dir / "clip440.mp4", 3.0, {}))
        a, b = self.dir / "det_a.wav", self.dir / "det_b.wav"
        mix_master_audio(project, str(a))
        mix_master_audio(project, str(b))
        self.assertTrue(np.array_equal(load_mono(a), load_mono(b)))


if __name__ == "__main__":
    unittest.main()
