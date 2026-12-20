from pathlib import Path
from shutil import rmtree
from time import sleep
import numpy as np
import pytest
from pydantic import ValidationError

from muxtools import (
    AudioFile,
    Dehum,
    Downmix,
    FF_FLAC,
    Loudnorm,
    Opus,
    Setup,
    ensure_path,
    get_executable,
    get_workdir,
)
from muxtools.audio.audioutils import get_pcm
from muxtools.utils.env import run_commandline

test_dir = ensure_path(__file__, None).parent.parent
dehum_dir = test_dir / "test-data" / "audio" / "dehum"
sample_monster = dehum_dir / "dehum_monster.opus"
sample_nhk = dehum_dir / "dehum_nhk.opus"
sample_monogatari = dehum_dir / "dehum_monogatari.opus"
sample_monogatari_clean = dehum_dir / "dehum_monogatari_clean.opus"


def _run_ffmpeg(*args: str) -> None:
    assert run_commandline([get_executable("ffmpeg"), "-v", "error", "-y", *args]) == 0


def _measure_prominence_db(file: Path, freq_hz: float, start_s: float, end_s: float) -> float:
    af = AudioFile.from_file(file, None)
    ti = af.get_trackinfo()
    sr = ti.raw_ffprobe.sample_rate or 48000
    ch = ti.raw_ffprobe.channels or 2
    proc = get_pcm(af, ti, supports_pipe=True, pcm_codec="pcm_f32le", output_format="f32le")
    raw, _ = proc.communicate()

    pcm = np.frombuffer(raw, dtype=np.float32)
    n_samples = len(pcm) // ch
    pcm = pcm[: n_samples * ch].reshape(n_samples, ch)
    seg = pcm[int(start_s * sr) : int(end_s * sr)]

    n_fft = 16384
    n_frames = len(seg) // n_fft
    assert n_frames > 0
    frames = seg[: n_frames * n_fft].reshape(n_frames, n_fft, ch)
    win = np.hanning(n_fft).astype(np.float32)
    spec = np.max(np.abs(np.fft.rfft(frames * win[None, :, None], axis=1)), axis=2) / (float(win.sum()) * 0.5)
    db = 20.0 * np.log10(np.maximum(spec, 1e-12))
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)

    peak_mask = np.abs(freqs - freq_hz) <= 20.0
    lo_mask = (freqs >= freq_hz - 250.0) & (freqs <= freq_hz - 40.0)
    hi_mask = (freqs >= freq_hz + 40.0) & (freqs <= freq_hz + 250.0)
    peak_db = np.max(db[:, peak_mask], axis=1)
    floor_db = np.maximum(np.median(db[:, lo_mask], axis=1), np.median(db[:, hi_mask], axis=1))
    return float(np.median(peak_db - floor_db))


@pytest.fixture(autouse=True)
def setup_and_remove():
    Setup("TestDehum", None)

    yield

    sleep(0.1)
    rmtree(get_workdir())


def test_real_monster_auto_and_suppress() -> None:
    dehum = Dehum()
    out = FF_FLAC(compression_level=0, preprocess=dehum).encode_audio(sample_monster)

    assert dehum._detected is not None
    freqs = sorted(t.frequency for t in dehum._detected)
    assert len(freqs) == 2
    assert abs(freqs[0] - 15624.2) < 5.0
    assert abs(freqs[1] - 15734.5) < 10.0

    filt = dehum.get_filter()
    assert filt is not None and "enable='between(t," in filt

    # Both the PAL OP tone (0-18s) and NTSC main tone (21-31s) should be suppressed cleanly.
    before_pal = _measure_prominence_db(sample_monster, 15624.2, 1.0, 17.0)
    after_pal = _measure_prominence_db(out.file, 15624.2, 1.0, 17.0)
    before_ntsc = _measure_prominence_db(sample_monster, 15735.0, 21.0, 31.0)
    after_ntsc = _measure_prominence_db(out.file, 15735.0, 21.0, 31.0)
    assert before_pal > 15.0 and after_pal < 8.0
    assert before_ntsc > 15.0 and after_ntsc < 10.0 and (before_ntsc - after_ntsc) > 15.0

    # Re-analyzing the cleaned output should find no remaining hums.
    verify = Dehum()
    verify.analyze(out)
    assert verify._detected == []


def test_real_nhk_shifted_auto_and_suppress() -> None:
    dehum = Dehum()
    out = FF_FLAC(compression_level=0, preprocess=dehum).encode_audio(sample_nhk)

    assert dehum._detected is not None
    seg_freqs = sorted(s.frequency for t in dehum._detected for s in t.segments)
    assert any(abs(f - 15743.0) < 5.0 for f in seg_freqs)
    assert any(abs(f - 15756.0) < 5.0 for f in seg_freqs)

    assert _measure_prominence_db(sample_nhk, 15743.0, 1.0, 18.0) > 15.0
    assert _measure_prominence_db(out.file, 15743.0, 1.0, 18.0) < 8.0
    assert _measure_prominence_db(sample_nhk, 15756.0, 26.0, 44.0) > 15.0
    assert _measure_prominence_db(out.file, 15756.0, 26.0, 44.0) < 8.0


def test_real_monogatari_adaptive_and_comb_rejection() -> None:
    dehum = Dehum()
    out = FF_FLAC(compression_level=0, preprocess=dehum).encode_audio(sample_monogatari)

    assert dehum._detected is not None
    # Only the 15735 Hz hum should be detected; the 25-34s cicada/synth harmonic comb must be rejected.
    assert len(dehum._detected) == 1
    assert abs(dehum._detected[0].frequency - 15735.0) < 5.0

    filt = dehum.get_filter()
    assert filt is not None and "enable='between(t," in filt
    assert dehum._detected[0].segments[0].end < 25.0

    assert _measure_prominence_db(sample_monogatari, 15735.0, 1.0, 19.0) > 15.0
    assert _measure_prominence_db(out.file, 15735.0, 1.0, 19.0) < 8.0


def test_real_monogatari_clean_no_false_positives() -> None:
    af = AudioFile.from_file(sample_monogatari_clean, None)

    auto = Dehum()
    auto.analyze(af)
    assert auto._detected == []
    assert auto.get_filter() is None

    # Manual frequencies with default adaptive=True still analyze and skip filtering when absent.
    manual_adaptive = Dehum(Dehum.CRT)
    manual_adaptive.analyze(af)
    assert manual_adaptive._detected == []
    assert manual_adaptive.get_filter() is None


def test_presets_adaptive_and_static_modes() -> None:
    assert Dehum.NTSC == 15734.26
    assert Dehum.PAL == 15625.0
    assert Dehum.CRT == (15625.0, 15734.26)

    # Manual frequencies with adaptive=False skip analysis and emit a static finite-gain equalizer cut.
    static = Dehum(Dehum.NTSC, adaptive=False)
    filt = static.get_filter()
    assert filt is not None
    assert filt.startswith("equalizer=f=15734.26:t=h:w=")
    assert "enable=" not in filt

    # Manual CRT preset with default adaptive=True time-gates both PAL and NTSC on Monster.
    af_monster = AudioFile.from_file(sample_monster, None)
    crt_adaptive = Dehum(Dehum.CRT)
    crt_adaptive.analyze(af_monster)
    assert crt_adaptive._detected is not None and len(crt_adaptive._detected) == 2
    crt_filt = crt_adaptive.get_filter()
    assert crt_filt is not None and "enable='between(t," in crt_filt

    # Auto-detect with adaptive=False emits a continuous dynamic EQ filter without enable=.
    af_mono = AudioFile.from_file(sample_monogatari, None)
    auto_static = Dehum(adaptive=False)
    auto_static.analyze(af_mono)
    static_filt = auto_static.get_filter()
    assert static_filt is not None and "adynamicequalizer=" in static_filt and "enable=" not in static_filt

    with pytest.raises(ValidationError):
        Dehum(bandwidth=0)
    with pytest.raises(ValidationError):
        Dehum(frequency_range=(18000, 12000))
    with pytest.raises(ValidationError):
        Dehum(frequencies=-100.0)
    with pytest.raises(ValidationError):
        Dehum(max_tones=0)
    with pytest.raises(ValidationError):
        Dehum(bandwidth=float("nan"))
    with pytest.raises(ValidationError):
        Dehum(frequencies="15734")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Dehum(max_tones=True)


def test_nyquist_guard_and_bitdepth_preservation(tmp_path: Path) -> None:
    wav_22k = tmp_path / "low_sr.wav"
    _run_ffmpeg("-f", "lavfi", "-i", "anullsrc=r=22050:cl=stereo:d=0.5", "-c:a", "pcm_s16le", str(wav_22k))
    ti_22k = AudioFile.from_file(wav_22k, None).get_trackinfo()
    assert not Dehum().can_run(ti_22k, [])
    assert not Dehum(Dehum.NTSC).can_run(ti_22k, [])
    assert Dehum(5000.0).can_run(ti_22k, [])

    # Default bandreject precision must keep 16-bit FLAC as 16-bit without Resample.
    wav_16 = tmp_path / "s16.wav"
    _run_ffmpeg("-f", "lavfi", "-i", "anoisesrc=r=48000:c=pink:a=0.05:d=1.0", "-ac", "2", "-c:a", "pcm_s16le", str(wav_16))
    out = FF_FLAC(compression_level=0, preprocess=Dehum(Dehum.NTSC, adaptive=False)).encode_audio(wav_16)
    assert out.get_trackinfo().bit_depth == 16


def test_51_center_only_hum_and_chaining(tmp_path: Path) -> None:
    src = tmp_path / "center_hum_51.flac"
    _run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "anoisesrc=r=48000:c=pink:a=0.005:d=12.0",
        "-f",
        "lavfi",
        "-i",
        "sine=f=15734.26:r=48000:d=12.0",
        "-filter_complex",
        "[1:a]volume=0.01[hum];[0:a][hum]amix=inputs=2:normalize=0[fc];[0:a][0:a][fc][0:a][0:a][0:a]join=inputs=6:channel_layout=5.1[out]",
        "-map",
        "[out]",
        "-c:a",
        "flac",
        "-compression_level",
        "0",
        str(src),
    )

    dehum = Dehum(min_duration=5.0)
    out = Opus(preprocess=[dehum, Downmix(Downmix.RFC_7845), Loudnorm()]).encode_audio(src)
    assert out.file.exists()
    assert out.get_trackinfo().raw_ffprobe.channels == 2
    assert dehum._detected is not None and len(dehum._detected) == 1
    assert abs(dehum._detected[0].frequency - 15734.26) < 3.0
    assert _measure_prominence_db(out.file, 15734.26, 1.0, 11.0) < 8.0


def test_instance_reuse_and_get_pcm_overrides(tmp_path: Path) -> None:
    dehum = Dehum()
    dehum.analyze(AudioFile.from_file(sample_monogatari, None))
    assert dehum.get_filter() is not None

    dehum.analyze(AudioFile.from_file(sample_monogatari_clean, None))
    assert dehum._detected == []
    assert dehum.get_filter() is None

    # Verify get_pcm supports forced float32 raw format and upsampling to 96 kHz.
    wav_48 = tmp_path / "tone_48k.wav"
    _run_ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.5", "-ac", "2", "-c:a", "pcm_s16le", str(wav_48))
    af = AudioFile.from_file(wav_48, None)
    proc = get_pcm(af, supports_pipe=True, pcm_codec="pcm_f32le", output_format="f32le", sample_rate=96000)
    raw, _ = proc.communicate()
    assert proc.returncode == 0
    # 0.5s * 96000 Hz * 2 channels * 4 bytes = 384000 bytes
    assert abs(len(raw) - 384000) <= 4096


def test_intermittent_low_duty_bursts_rejected(tmp_path: Path) -> None:
    # Brief repeating bursts (2s on, 6s off = 25% duty cycle) mimic resonant SFX/bells and must not trigger Dehum.
    src = tmp_path / "intermittent_sfx.wav"
    _run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "anoisesrc=r=48000:c=pink:a=0.005:d=32.0",
        "-f",
        "lavfi",
        "-i",
        "sine=f=13000:r=48000:d=32.0",
        "-filter_complex",
        "[1:a]volume='0.01*lt(mod(t,8),2)':eval=frame[burst];[0:a][burst]amix=inputs=2:normalize=0,aformat=channel_layouts=stereo",
        "-c:a",
        "pcm_s16le",
        str(src),
    )
    dehum = Dehum()
    dehum.analyze(AudioFile.from_file(src, None))
    assert dehum._detected == []
    assert dehum.get_filter() is None


def test_nonzero_pts_and_many_enable_segments(tmp_path: Path) -> None:
    from muxtools.audio._dehum import DetectedSegment, DetectedTone, build_dehum_filter

    # 120 disjoint segments must parse cleanly in FFmpeg (flat '+' chains crash at >100 terms).
    segs = [DetectedSegment(15734.26, i * 60.0, i * 60.0 + 10.0, 10.0) for i in range(120)]
    filt = build_dehum_filter([DetectedTone(15734.26, segs, 1200.0, 10000.0)], bandwidth=50.0, sample_rate=48000, adaptive=True)
    assert filt is not None and filt.startswith("asetpts=PTS-STARTPTS,")
    _run_ffmpeg("-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=0.1", "-af", filt, "-f", "null", "-")

    # Non-zero stream start PTS (e.g., m2ts/mkv with 15s offset) must still align adaptive time-gating.
    src_mka = tmp_path / "offset_pts.mka"
    _run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "anoisesrc=r=48000:c=pink:a=0.005:d=12.0",
        "-f",
        "lavfi",
        "-i",
        "sine=f=15734.26:r=48000:d=12.0",
        "-filter_complex",
        "[1:a]volume='0.01*lt(t,6)':eval=frame[hum];[0:a][hum]amix=inputs=2:normalize=0,aformat=channel_layouts=stereo",
        "-output_ts_offset",
        "15.0",
        "-c:a",
        "flac",
        "-compression_level",
        "0",
        str(src_mka),
    )
    out = FF_FLAC(compression_level=0, preprocess=Dehum(min_duration=4.0, frequency_range=(15730.0, 15740.0))).encode_audio(src_mka)
    assert _measure_prominence_db(out.file, 15734.26, 0.5, 5.5) < 8.0
