from fractions import Fraction
from pathlib import Path
import re
from muxtools import (
    AudioFile,
    AudioFormat,
    CustomPreprocessor,
    FFMpeg,
    FLAC,
    Opus,
    ParsedFile,
    Resample,
    Setup,
    Sox,
    TrackType,
    VideoMeta,
    do_audio,
    ensure_path,
    get_executable,
    get_workdir,
)
from muxtools.audio._ffmpeg import calc_cut_seek, calc_prepend_frames, format_output_args
from muxtools.audio.audioutils import ensure_valid_in, get_pcm, sanitize_trims
from muxtools.utils.env import communicate_stdout, get_temp_workdir, run_commandline
from muxtools.utils.log import LoggingException
from muxtools.utils.parsing import parse_audioinfo
from muxtools.utils.types import ValidInputType
from time import sleep
from shutil import rmtree
import pytest
import logging

test_dir = ensure_path(__file__, None).parent.parent
sample_file_aac = test_dir / "test-data" / "audio" / "aac_source.m4a"
sample_file_flac = test_dir / "test-data" / "audio" / "flac_source.flac"
sample_file_wav = test_dir / "test-data" / "audio" / "wav_source.wav"
sample_file_thd_fake24 = test_dir / "test-data" / "audio" / "thd_source_fake24.thd"
sample_file_ddp_atmos = test_dir / "test-data" / "sample-files" / "H264-DDP-Atmos-sample.mkv"
sample_file_thd_atmos = test_dir / "test-data" / "sample-files" / "H264-THD-Atmos-PCM-DTS-HeadphoneX-sample.m2ts"
sample_file_dtsx = test_dir / "test-data" / "sample-files" / "H264-DTS-X-sample.mkv"
sample_file_dts_mkv = test_dir / "test-data" / "sample-files" / "H264-DTS-sample.mkv"
sample_file_opus_mkv = test_dir / "test-data" / "sample-files" / "H265-Opus-AAC-sample.mkv"
sample_file_xhe_aac = test_dir / "test-data" / "sample-files" / "H264-xHE-AAC-sample.mkv"


def _run_ffmpeg(*args: str) -> None:
    assert run_commandline([get_executable("ffmpeg"), "-v", "error", "-y", *args]) == 0


def get_md5_for_stream(file: Path | str, start_sample: int = 0) -> str:
    args = [get_executable("ffmpeg"), "-hide_banner", "-loglevel", "error", "-i", str(file), "-map", "0:a:0"]
    if start_sample > 0:
        args.extend(["-af", f"atrim=start_sample={start_sample}"])
    args.extend(["-f", "md5", "-"])
    code, out = communicate_stdout(args)
    if code != 0:
        raise RuntimeError(f"Failed to get md5 for stream in file: {file}")
    return out.split("=")[1].strip()


def _astats(file: Path, duration_sec: float | None = None) -> str:
    args = [get_executable("ffmpeg"), "-hide_banner", "-i", str(file)]
    if duration_sec is not None:
        args.extend(["-t", f"{duration_sec:.6f}"])
    args.extend(["-map", "0:a:0", "-af", "astats=metadata=0:reset=0", "-f", "null", "-"])
    code, out = communicate_stdout(args)
    assert code == 0, f"astats failed for {file}: {out}"
    return out


def get_total_samples(file: Path) -> int:
    matches = re.findall(r"Number of samples:\s*(\d+)", _astats(file))
    assert matches, f"Could not parse sample count from ffmpeg output for {file}"
    return int(matches[-1])


def get_head_peak_db(file: Path, duration_sec: float) -> float:
    matches = re.findall(r"Peak level dB:\s*([-\w.]+)", _astats(file, duration_sec))
    assert matches, f"Could not parse peak dB from ffmpeg output for {file}"
    return float(matches[-1].strip())


def make_synth_audio(tmp_path: Path, name: str, ext: str, codec_args: list[str], loud_start: bool = False) -> Path:
    out_path = tmp_path / f"{name}.{ext}"
    if loud_start:
        inputs = [
            "-f",
            "lavfi",
            "-i",
            "sine=f=440:r=48000:d=1.0",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo:d=0.5",
            "-f",
            "lavfi",
            "-i",
            "sine=f=880:r=48000:d=1.0",
            "-filter_complex",
            "[0:a]aformat=channel_layouts=stereo[a0];[2:a]aformat=channel_layouts=stereo[a2];[a0][1:a][a2]concat=n=3:v=0:a=1",
        ]
    else:
        inputs = [
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo:d=0.1",
            "-f",
            "lavfi",
            "-i",
            "sine=f=440:r=48000:d=1.4",
            "-filter_complex",
            "[0:a][1:a]concat=n=2:v=0:a=1,aformat=channel_layouts=stereo",
        ]
    _run_ffmpeg(*inputs, *codec_args, str(out_path))
    return out_path


def _baseline_file(src: Path, ext: str, tmp_path: Path) -> Path:
    if ext != "mp3":
        return src
    # Strip Xing/ID3 headers so baseline priming matches elementary MP3 output
    baseline = tmp_path / f"{src.stem}_raw.mp3"
    _run_ffmpeg("-i", str(src), "-map", "0:a:0", "-c:a", "copy", *format_output_args(AudioFormat.MP3), str(baseline))
    return baseline


@pytest.fixture(autouse=True)
def setup_and_remove():
    Setup("Test", None)

    yield

    sleep(0.1)
    rmtree(get_workdir())


def test_lossy_input_no_encode():
    out = do_audio(sample_file_aac)
    assert get_md5_for_stream(out.file) == "3fe4c6674cc3b2ffc3ba3247c91ed622"


@pytest.mark.parametrize("preserve_delay", [False, True])
def test_lossy_multi_trim_starts_at_zero(preserve_delay: bool) -> None:
    source = AudioFile.from_file(sample_file_aac, None)
    source.container_delay = 123

    single = FFMpeg.Trimmer(trim=(0, 48)).trim_audio(source)
    out = FFMpeg.Trimmer(trim=[(0, 24), (24, 48)], preserve_delay=preserve_delay).trim_audio(source)

    assert out.file.exists()
    assert out.container_delay == (123 if preserve_delay else 0)
    # Contiguous splice must not duplicate or drop frames at the boundary (even with negative first_pts in .m4a).
    assert get_md5_for_stream(out.file) == get_md5_for_stream(single.file)


@pytest.mark.parametrize("sample_file", [sample_file_flac, sample_file_wav])
def test_sox_bounded_trim(sample_file) -> None:
    out = Sox(trim=(1, 24)).trim_audio(sample_file)

    assert get_md5_for_stream(out.file) == "e6932cd8e59676a2e5c69246bb2cff77"


@pytest.mark.parametrize("sample_file", [sample_file_flac, sample_file_wav])
@pytest.mark.parametrize("preserve_delay", [False, True])
def test_sox_multi_trim_with_padding(sample_file, preserve_delay: bool) -> None:
    meta = VideoMeta.from_json(test_dir / "test-data" / "input" / "vigilantes_s01e01.json")
    source = AudioFile.from_file(sample_file, None)
    source.container_delay = 123

    out = Sox(trim=[(-2, 3), (12, 24), (3, 6)], num_frames=len(meta.pts), preserve_delay=preserve_delay).trim_audio(source)

    assert get_md5_for_stream(out.file) == "c1739f08d9e17219ed8f932943bb4a8d"
    assert out.container_delay == (123 if preserve_delay else 0)
    assert out.source == source.source


# Some of these tests randomly fail on some github runners and I'm not sure why.
# Only a concern when both python versions and repeated fails occur.
@pytest.mark.xfail
def test_lossy_input(caplog):
    out = do_audio(sample_file_aac, encoder=Opus())

    # Prints a danger log for reencoding lossy audio
    assert len([record for record in caplog.get_records("call") if record.levelname == "DANGER"]) == 1

    assert get_md5_for_stream(out.file) == "f5c4b6e88bb590ff94e15836ebfbd5f7"


@pytest.mark.xfail
def test_flac_input():
    out = do_audio(sample_file_flac, encoder=Opus())
    assert get_md5_for_stream(out.file) == "f2dac56cf04fce1d411d84ebb9cc9b9f"


@pytest.mark.xfail
def test_flac_sox_trim():
    meta = VideoMeta.from_json(test_dir / "test-data" / "input" / "vigilantes_s01e01.json")

    out = do_audio(sample_file_flac, trims=(-24, None), num_frames=len(meta.pts), timesource=meta, trimmer=Sox(), encoder=Opus())
    assert get_md5_for_stream(out.file) == "e4850767705690b94a8771de69896402"


@pytest.mark.xfail
def test_flac_ffmpeg_trim():
    meta = VideoMeta.from_json(test_dir / "test-data" / "input" / "vigilantes_s01e01.json")

    out = do_audio(sample_file_flac, trims=(24, None), timesource=meta, trimmer=FFMpeg.Trimmer(), encoder=Opus())
    assert get_md5_for_stream(out.file) == "3866b432a30580b87d8ce4369d1ddcce"


def test_depth_detection(caplog):
    caplog.set_level(logging.DEBUG)

    out = do_audio(sample_file_thd_fake24, encoder=FLAC(threads=1))

    assert len([record for record in caplog.get_records("call") if "padded 24" in record.message]) == 1
    assert len([record for record in caplog.get_records("call") if "truncated to 16" in record.message]) == 1

    assert get_md5_for_stream(out.file) == "52219678c3ac04dcd34e15d8a55e35df"


def test_opus_no_extractor(caplog):
    caplog.set_level(logging.DEBUG)

    # Should encode file as is, 192 kbps default for stereo
    Opus().encode_audio(sample_file_wav)
    assert len([record for record in caplog.get_records("call") if "Encoding 'wav_source' to Opus (192 kbps)" in record.message]) == 1
    assert len([record for record in caplog.get_records("call") if "Piping audio" in record.message]) == 0

    # Should pipe from ffmpeg to have flac input because THD is not supported, 320 kbps default for 5.1
    Opus().encode_audio(sample_file_thd_fake24)
    assert len([record for record in caplog.get_records("call") if "Encoding 'thd_source_fake24' to Opus (320 kbps)" in record.message]) == 1
    assert len([record for record in caplog.get_records("call") if "Piping audio" in record.message]) == 1


def test_opus_failure_prints_subprocess_output(capsys) -> None:
    with pytest.raises(LoggingException):
        Opus(bitrate=99999).encode_audio(sample_file_wav)
    out = capsys.readouterr().out
    assert "----------------------" in out.splitlines()
    assert "99999" in out or "bitrate" in out.lower()

    with pytest.raises(LoggingException):
        Opus(preprocess=CustomPreprocessor(filt="nonexistent_filter_xyz")).encode_audio(sample_file_wav)
    out = capsys.readouterr().out
    assert "----------------------" in out.splitlines()
    assert "nonexistent_filter_xyz" in out


def test_calc_prepend_frames() -> None:
    assert calc_prepend_frames(Fraction(1000, 1000), 960, 48000) == (50, 0)
    assert calc_prepend_frames(Fraction(1001, 1000), 1024, 48000) == (47, -2)
    assert calc_prepend_frames(Fraction(390, 1000), 1536, 48000) == (12, 6)
    assert calc_prepend_frames(Fraction(5, 1000), 1536, 48000) == (0, 5)
    assert calc_prepend_frames(Fraction(1001, 1000), 40, 48000) == (1201, 0)


def test_calc_cut_seek() -> None:
    # Sub-frame cut -> no seek, negative remaining delay
    assert calc_cut_seek(Fraction(5, 1000), 1536, 48000) == (None, Fraction(0), -5)
    assert calc_cut_seek(Fraction(5, 1000), 960, 48000, Fraction(-312, 48000)) == (None, Fraction(0), -5)
    # Exact frame boundary (Opus 400ms with -6.5ms pre_skip)
    assert calc_cut_seek(Fraction(400, 1000), 960, 48000, Fraction(-312, 48000)) == (
        Fraction(-312, 48000) + Fraction(39, 2) * Fraction(960, 48000),
        Fraction(400, 1000),
        0,
    )
    # Lower/upper half rounding (matches eac3to nearest-frame rounding)
    assert calc_cut_seek(Fraction(405, 1000), 1536, 48000)[1:] == (Fraction(13 * 1536, 48000), 11)
    assert calc_cut_seek(Fraction(417, 1000), 1536, 48000)[1:] == (Fraction(13 * 1536, 48000), -1)
    assert calc_cut_seek(Fraction(417, 1000), 1024, 48000)[1:] == (Fraction(20 * 1024, 48000), 10)
    assert calc_cut_seek(Fraction(405, 1000), 960, 48000, Fraction(-312, 48000))[1:] == (Fraction(400, 1000), -5)
    assert calc_cut_seek(Fraction(417, 1000), 960, 48000, Fraction(-312, 48000))[1:] == (Fraction(420, 1000), 3)
    # Negative seek_sec must not be clamped to 0 on multi-frame negative first_pts (e.g. .m4a elst)
    assert calc_cut_seek(Fraction(20, 1000), 1024, 48000, Fraction(-2048, 48000)) == (
        Fraction(-1536, 48000),
        Fraction(1024, 48000),
        1,
    )


def test_sanitize_trims_prepend_without_num_frames() -> None:
    assert sanitize_trims((-24, None), total_frames=0, uses_frames=True, allow_negative_start=True) == [(-24, None)]
    assert sanitize_trims((-24, 100), total_frames=0, uses_frames=True, allow_negative_start=True) == [(-24, 100)]
    assert sanitize_trims((-500, None), total_frames=0, uses_frames=False, allow_negative_start=True) == [(-500, None)]

    with pytest.raises(LoggingException):
        sanitize_trims((-24, -10), total_frames=0, uses_frames=True, allow_negative_start=True)
    with pytest.raises(LoggingException):
        sanitize_trims((-500, -100), total_frames=0, uses_frames=False, allow_negative_start=True)
    with pytest.raises(LoggingException):
        sanitize_trims((0, -100), total_frames=0, uses_frames=False, allow_negative_start=True)
    with pytest.raises(LoggingException):
        sanitize_trims((-24, -100), total_frames=50, uses_frames=True, allow_negative_start=True)
    with pytest.raises(LoggingException):
        sanitize_trims([(0, 10), (-100, 40)], total_frames=50, uses_frames=True, allow_negative_start=True)


@pytest.mark.parametrize("preserve_delay", [False, True])
def test_ffmpeg_prepend_aac_single_and_delay(preserve_delay: bool) -> None:
    source = AudioFile.from_file(sample_file_aac, None)
    source.container_delay = 123

    baseline = FFMpeg.Trimmer(trim=(0, None)).trim_audio(source)
    baseline_samples = get_total_samples(baseline.file)
    baseline_md5 = get_md5_for_stream(baseline.file)

    out = FFMpeg.Trimmer(trim=(-24, None), preserve_delay=preserve_delay).trim_audio(source)

    assert out.file.exists()
    assert get_total_samples(out.file) - baseline_samples == 47 * 1024
    assert get_md5_for_stream(out.file, 47 * 1024) == baseline_md5
    assert out.container_delay == (-2 + 123 if preserve_delay else -2)
    assert out.source == source.source


def test_ffmpeg_prepend_aac_bounded_multi_and_ms() -> None:
    baseline_bounded = FFMpeg.Trimmer(trim=(0, 48)).trim_audio(sample_file_aac)
    out_bounded = FFMpeg.Trimmer(trim=(-24, 48)).trim_audio(sample_file_aac)
    assert get_total_samples(out_bounded.file) - get_total_samples(baseline_bounded.file) == 47 * 1024
    assert out_bounded.container_delay == -2

    out_multi = FFMpeg.Trimmer(trim=[(-2, 3), (12, 24), (3, 6)]).trim_audio(sample_file_aac)
    assert out_multi.file.exists()
    assert out_multi.container_delay == -2

    # Sub-frame pad (5 ms < 10.67 ms half-frame for 48 kHz AAC) -> 0 packets prepended, +5 ms remaining delay
    out_subframe = FFMpeg.Trimmer(trim=(-5, None), trim_use_ms=True).trim_audio(sample_file_aac)
    assert out_subframe.file.exists()
    assert out_subframe.container_delay == 5

    # Multi-trim with sub-frame pad (prepend_count == 0)
    out_subframe_multi = FFMpeg.Trimmer(trim=[(-5, 500), (700, 1000)], trim_use_ms=True).trim_audio(sample_file_aac)
    assert out_subframe_multi.file.exists()
    assert out_subframe_multi.container_delay == 5


@pytest.mark.parametrize(
    ("name", "ext", "codec_args", "frame_samples", "expected_count", "expected_delay", "check_tail_md5"),
    [
        ("ac3", "ac3", ["-c:a", "ac3", "-b:a", "192k"], 1536, 16, -12, False),
        ("eac3", "eac3", ["-c:a", "eac3", "-b:a", "192k"], 1536, 16, -12, False),
        ("mp3", "mp3", ["-c:a", "libmp3lame", "-b:a", "192k"], 1152, 21, -4, True),
        ("dts", "dts", ["-c:a", "dca", "-strict", "-2", "-b:a", "768k", "-f", "dts"], 512, 47, -1, True),
        ("opus", "opus", ["-c:a", "libopus", "-b:a", "128k"], 960, 25, 0, True),
    ],
)
def test_ffmpeg_prepend_codecs(
    tmp_path: Path,
    name: str,
    ext: str,
    codec_args: list[str],
    frame_samples: int,
    expected_count: int,
    expected_delay: int,
    check_tail_md5: bool,
) -> None:
    src = make_synth_audio(tmp_path, name, ext, codec_args, loud_start=False)
    baseline = _baseline_file(src, ext, tmp_path)

    orig_samples = get_total_samples(baseline)
    orig_md5 = get_md5_for_stream(baseline) if check_tail_md5 else None

    out = FFMpeg.Trimmer(trim=(-500, None), trim_use_ms=True).trim_audio(src)

    added = get_total_samples(out.file) - orig_samples
    assert added == expected_count * frame_samples
    assert out.container_delay == expected_delay
    if check_tail_md5:
        assert get_md5_for_stream(out.file, added) == orig_md5
    else:
        # AC-3/E-AC-3 decoders advance PRNG dither across prepended frames, so verify exact bitstream preservation.
        assert out.file.read_bytes().endswith(baseline.read_bytes())


def test_ffmpeg_prepend_opus_single_frame_and_multitrim(tmp_path: Path) -> None:
    src = make_synth_audio(tmp_path, "opus_edge", "opus", ["-c:a", "libopus", "-b:a", "128k"], loud_start=False)
    orig_samples = get_total_samples(src)
    orig_md5 = get_md5_for_stream(src)

    # repeat_count == 1 (20 ms == 960 samples at 48 kHz)
    out_one = FFMpeg.Trimmer(trim=(-20, None), trim_use_ms=True).trim_audio(src)
    assert get_total_samples(out_one.file) - orig_samples == 960
    assert out_one.container_delay == 0
    assert get_md5_for_stream(out_one.file, 960) == orig_md5

    # Multi-trim on Ogg container (exercises output -ss + -t on part 1)
    out_multi = FFMpeg.Trimmer(trim=[(-200, 300), (600, 900)], trim_use_ms=True).trim_audio(src)
    assert out_multi.file.exists()
    assert out_multi.container_delay == 0
    assert get_total_samples(out_multi.file) > 200 * 48


def test_ffmpeg_prepend_44k_and_51_channels(tmp_path: Path) -> None:
    src = tmp_path / "aac_44k_51.m4a"
    _run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=44100:cl=5.1:d=0.2",
        "-f",
        "lavfi",
        "-i",
        "sine=f=440:r=44100:d=1.0",
        "-filter_complex",
        "[1:a]aformat=channel_layouts=5.1[s];[0:a][s]concat=n=2:v=0:a=1",
        "-c:a",
        "aac",
        "-b:a",
        "256k",
        str(src),
    )
    baseline = FFMpeg.Trimmer(trim=(0, None)).trim_audio(src)
    orig_samples = get_total_samples(baseline.file)

    out = FFMpeg.Trimmer(trim=(-500, None), trim_use_ms=True).trim_audio(src)
    expected_count, expected_delay = calc_prepend_frames(Fraction(500, 1000), 1024, 44100)
    assert get_total_samples(out.file) - orig_samples == expected_count * 1024
    assert out.container_delay == expected_delay


@pytest.mark.parametrize(
    ("name", "ext", "codec_args", "expected_exact"),
    [
        ("loud_aac", "aac", ["-c:a", "aac", "-b:a", "128k"], (23 * 1024, 9)),
        ("loud_mp3", "mp3", ["-c:a", "libmp3lame", "-b:a", "192k"], (21 * 1152, -4)),
        ("loud_opus", "opus", ["-c:a", "libopus", "-b:a", "128k"], (25 * 960, 0)),
        ("loud_vorbis", "ogg", ["-c:a", "vorbis", "-strict", "-2", "-b:a", "128k"], None),
    ],
)
def test_ffmpeg_prepend_loud_start_find_silent_frame(
    tmp_path: Path, name: str, ext: str, codec_args: list[str], expected_exact: tuple[int, int] | None
) -> None:
    src = make_synth_audio(tmp_path, name, ext, codec_args, loud_start=True)
    orig_samples = get_total_samples(_baseline_file(src, ext, tmp_path))

    out_silent = FFMpeg.Trimmer(trim=(-500, None), trim_use_ms=True, find_silent_frame=True).trim_audio(src)
    assert get_head_peak_db(out_silent.file, 0.35) <= -60.0
    if expected_exact is not None:
        added = get_total_samples(out_silent.file) - orig_samples
        assert (added, out_silent.container_delay) == expected_exact
    else:
        # Vorbis remux through MKA preserves the final partial block at EOF, so verify onset timing and mkvmerge parity.
        assert get_head_peak_db(out_silent.file, 0.42) <= -60.0
        assert get_head_peak_db(out_silent.file, 0.55) > -25.0
        assert out_silent.container_delay == 9
        muxed = tmp_path / f"{name}_muxed.mka"
        assert run_commandline([get_executable("mkvmerge"), "-o", str(muxed), str(out_silent.file)], mkvmerge=True) == 0
        assert get_total_samples(muxed) == get_total_samples(out_silent.file)

    out_pkt0 = FFMpeg.Trimmer(trim=(-500, None), trim_use_ms=True, find_silent_frame=False).trim_audio(src)
    assert get_head_peak_db(out_pkt0.file, 0.35) > -25.0


def test_ffmpeg_prepend_continuous_loud_fallback(tmp_path: Path) -> None:
    src = tmp_path / "continuous_loud.aac"
    _run_ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=1.0", "-ac", "2", "-c:a", "aac", "-b:a", "128k", str(src))
    orig_samples = get_total_samples(src)
    out = FFMpeg.Trimmer(trim=(-500, None), trim_use_ms=True, find_silent_frame=True).trim_audio(src)
    assert get_total_samples(out.file) - orig_samples == 23 * 1024
    assert out.container_delay == 9


@pytest.mark.parametrize("sample_file", [sample_file_flac, sample_file_wav])
def test_ffmpeg_prepend_lossless_matches_sox(sample_file: Path) -> None:
    sox_out = Sox(trim=(-24, 48)).trim_audio(sample_file)
    ff_out = FFMpeg.Trimmer(trim=(-24, 48)).trim_audio(sample_file)

    assert get_md5_for_stream(ff_out.file) == get_md5_for_stream(sox_out.file)
    assert ff_out.container_delay == 0

    sox_multi = Sox(trim=[(-2, 3), (12, 24)]).trim_audio(sample_file)
    ff_multi = FFMpeg.Trimmer(trim=[(-2, 3), (12, 24)]).trim_audio(sample_file)

    assert get_md5_for_stream(ff_multi.file) == get_md5_for_stream(sox_multi.file)
    assert ff_multi.container_delay == 0


def test_do_audio_lossy_negative_trim() -> None:
    out = do_audio(sample_file_aac, trims=(-24, None))
    assert out.file.exists()
    assert out.container_delay == -2


@pytest.mark.parametrize(
    ("sample_file", "track", "expected_format", "expected_added", "expected_delay", "check_tail_md5"),
    [
        (sample_file_ddp_atmos, 0, AudioFormat.EAC3_ATMOS, 16 * 1536, -12, False),
        (sample_file_thd_atmos, 1, AudioFormat.TRUEHD_ATMOS, 600 * 40, 0, True),
        (sample_file_dtsx, 0, AudioFormat.DTS_HD_X, 47 * 512, -1, True),
    ],
)
def test_ffmpeg_prepend_atmos_and_dtsx(
    sample_file: Path,
    track: int,
    expected_format: AudioFormat,
    expected_added: int,
    expected_delay: int,
    check_tail_md5: bool,
) -> None:
    extracted = FFMpeg.Extractor(track=track).extract_audio(sample_file)
    orig_samples = get_total_samples(extracted.file)
    orig_md5 = get_md5_for_stream(extracted.file) if check_tail_md5 else None

    out = FFMpeg.Trimmer(trim=(-500, None), trim_use_ms=True).trim_audio(extracted)

    out_track = ParsedFile.from_file(out.file).find_tracks(relative_id=0, type=TrackType.AUDIO, error_if_empty=True)[0]
    assert out_track.get_audio_format() == expected_format
    added = get_total_samples(out.file) - orig_samples
    assert added == expected_added
    assert out.container_delay == expected_delay
    if check_tail_md5:
        assert get_md5_for_stream(out.file, added) == orig_md5
    else:
        assert out.file.read_bytes().endswith(extracted.file.read_bytes())


@pytest.mark.parametrize(
    ("name", "ext", "codec_args", "frame_samples", "cut_ms", "expected_dropped_frames", "expected_delay"),
    [
        ("aac_405", "aac", ["-c:a", "aac", "-b:a", "128k"], 1024, 405, 19, 0),
        ("aac_417", "aac", ["-c:a", "aac", "-b:a", "128k"], 1024, 417, 20, 10),
        ("aac_5", "aac", ["-c:a", "aac", "-b:a", "128k"], 1024, 5, 0, -5),
        ("ac3_405", "ac3", ["-c:a", "ac3", "-b:a", "192k"], 1536, 405, 13, 11),
        ("ac3_417", "ac3", ["-c:a", "ac3", "-b:a", "192k"], 1536, 417, 13, -1),
        ("eac3_405", "eac3", ["-c:a", "eac3", "-b:a", "192k"], 1536, 405, 13, 11),
        ("mp3_405", "mp3", ["-c:a", "libmp3lame", "-b:a", "192k"], 1152, 405, 17, 3),
        ("dts_405", "dts", ["-c:a", "dca", "-strict", "-2", "-b:a", "768k", "-f", "dts"], 512, 405, 38, 0),
        ("dts_417", "dts", ["-c:a", "dca", "-strict", "-2", "-b:a", "768k", "-f", "dts"], 512, 417, 39, -1),
        ("opus_405", "opus", ["-c:a", "libopus", "-b:a", "128k"], 960, 405, 20, -5),
        ("opus_417", "opus", ["-c:a", "libopus", "-b:a", "128k"], 960, 417, 21, 3),
        ("opus_5", "opus", ["-c:a", "libopus", "-b:a", "128k"], 960, 5, 0, -5),
    ],
)
def test_ffmpeg_positive_trim_codecs(
    tmp_path: Path,
    name: str,
    ext: str,
    codec_args: list[str],
    frame_samples: int,
    cut_ms: int,
    expected_dropped_frames: int,
    expected_delay: int,
) -> None:
    src = make_synth_audio(tmp_path, name, ext, codec_args, loud_start=False)
    baseline = _baseline_file(src, ext, tmp_path)
    orig_samples = get_total_samples(baseline)

    # Pass src directly (including Xing/LAME MP3 with non-zero format.start_time).
    out = FFMpeg.Trimmer(trim=(cut_ms, None), trim_use_ms=True).trim_audio(src)

    dropped = orig_samples - get_total_samples(out.file)
    assert dropped == expected_dropped_frames * frame_samples
    assert out.container_delay == expected_delay


@pytest.mark.parametrize("preserve_delay", [False, True])
def test_ffmpeg_positive_trim_aac_m4a_and_multi(preserve_delay: bool) -> None:
    source = AudioFile.from_file(sample_file_aac, None)
    source.container_delay = 123

    baseline = FFMpeg.Trimmer(trim=(0, None)).trim_audio(source)
    orig_samples = get_total_samples(baseline.file)

    # Small 1-frame cut on negative-first_pts .m4a (requires negative -ss, must drop exact 1 frame)
    out_small = FFMpeg.Trimmer(trim=(20, None), trim_use_ms=True).trim_audio(source)
    assert orig_samples - get_total_samples(out_small.file) == 1024
    assert out_small.container_delay == 1

    out = FFMpeg.Trimmer(trim=(417, None), trim_use_ms=True, preserve_delay=preserve_delay).trim_audio(source)
    assert orig_samples - get_total_samples(out.file) == 20 * 1024
    assert out.container_delay == (10 + 123 if preserve_delay else 10)

    out_multi = FFMpeg.Trimmer(trim=[(417, 900), (1100, 1500)], trim_use_ms=True, preserve_delay=preserve_delay).trim_audio(source)
    assert out_multi.file.exists()
    assert out_multi.container_delay == (10 + 123 if preserve_delay else 10)
    # Expected ~883 ms of audio across the two trimmed segments
    assert abs(get_total_samples(out_multi.file) - round(0.883 * 48000)) <= 2 * 1024


def test_ffmpeg_positive_trim_atmos_and_dtsx() -> None:
    # DDP Atmos (fixed 32 ms frames)
    ddp = FFMpeg.Extractor(track=0).extract_audio(sample_file_ddp_atmos)
    ddp_orig = get_total_samples(ddp.file)
    ddp_out = FFMpeg.Trimmer(trim=(405, None), trim_use_ms=True).trim_audio(ddp)
    assert ddp_orig - get_total_samples(ddp_out.file) == 13 * 1536
    assert ddp_out.container_delay == 11

    # DTS:X (fixed 10.67 ms frames)
    dtsx = FFMpeg.Extractor(track=0).extract_audio(sample_file_dtsx)
    dtsx_orig = get_total_samples(dtsx.file)
    dtsx_out = FFMpeg.Trimmer(trim=(417, None), trim_use_ms=True).trim_audio(dtsx)
    assert dtsx_orig - get_total_samples(dtsx_out.file) == 39 * 512
    assert dtsx_out.container_delay == -1

    # TrueHD Atmos (major-sync keyframes ~103.33 ms apart)
    thd = FFMpeg.Extractor(track=1).extract_audio(sample_file_thd_atmos)
    thd_orig = get_total_samples(thd.file)
    thd_out = FFMpeg.Trimmer(trim=(405, None), trim_use_ms=True).trim_audio(thd)
    thd_dropped = thd_orig - get_total_samples(thd_out.file)
    assert abs((thd_dropped * 1000 / 48000 - 405) - thd_out.container_delay) <= 0.5
    assert thd_out.container_delay == 8

    # Bounded TrueHD Atmos cut must end at target_end (not target_end - residual)
    thd_bounded = FFMpeg.Trimmer(trim=(405, 800), trim_use_ms=True).trim_audio(thd)
    expected_ms = 800 - (thd_dropped * 1000 / 48000)
    assert abs(get_total_samples(thd_bounded.file) * 1000 / 48000 - expected_ms) <= 1.0
    assert thd_bounded.container_delay == 8

    # Sub-keyframe cut (5 ms < 98.33 ms to next major sync): skips seek and applies -5 ms container delay
    thd_sub = FFMpeg.Trimmer(trim=(5, None), trim_use_ms=True).trim_audio(thd)
    assert get_total_samples(thd_sub.file) == thd_orig
    assert thd_sub.container_delay == -5


def test_ffmpeg_positive_trim_containers_vorbis_and_errors(tmp_path: Path) -> None:
    # Direct MKV with coarse 1/1000 timebase (DTS 10.67 ms frames must not quantize to 480 samples)
    dts_base = FFMpeg.Trimmer(trim=(0, None)).trim_audio(sample_file_dts_mkv)
    dts_cut = FFMpeg.Trimmer(trim=(405, None), trim_use_ms=True).trim_audio(sample_file_dts_mkv)
    assert get_total_samples(dts_base.file) - get_total_samples(dts_cut.file) == 38 * 512
    assert dts_cut.container_delay == 0

    # Direct MKV with non-zero start_time (Opus 7 ms MKV rounding vs 6.5 ms OpusHead pre_skip -> exact 20 packets dropped)
    opus_base = FFMpeg.Trimmer(trim=(0, None)).trim_audio(sample_file_opus_mkv)
    opus_cut = FFMpeg.Trimmer(trim=(405, None), trim_use_ms=True).trim_audio(sample_file_opus_mkv)
    rc_b, pkts_b = communicate_stdout(
        [
            get_executable("ffprobe"),
            "-v",
            "quiet",
            "-count_packets",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=nb_read_packets",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(opus_base.file),
        ]
    )
    rc_c, pkts_c = communicate_stdout(
        [
            get_executable("ffprobe"),
            "-v",
            "quiet",
            "-count_packets",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=nb_read_packets",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(opus_cut.file),
        ]
    )
    assert rc_b == 0 and rc_c == 0
    assert int(pkts_b.strip()) - int(pkts_c.strip()) == 20
    assert opus_cut.container_delay == -5

    # Vorbis positive cut includes packet-0 priming duration in residual delay
    ogg = make_synth_audio(tmp_path, "vorbis_cut", "ogg", ["-c:a", "vorbis", "-strict", "-2", "-b:a", "128k"], loud_start=True)
    # Silence region starts at 1.0s; cutting 405ms moves silence earlier by actual_cut (~426.67ms)
    ogg_cut = FFMpeg.Trimmer(trim=(405, None), trim_use_ms=True).trim_audio(ogg)
    assert ogg_cut.container_delay >= 20
    assert get_total_samples(ogg_cut.file) > 0

    # Inverted sub-frame trims and zero-frame bounded trims must fail cleanly rather than succeeding or writing 0 bytes
    with pytest.raises(LoggingException):
        FFMpeg.Trimmer(trim=(5, 3), trim_use_ms=True).trim_audio(sample_file_aac)
    with pytest.raises(LoggingException):
        FFMpeg.Trimmer(trim=(17, 20), trim_use_ms=True).trim_audio(sample_file_aac)


@pytest.mark.parametrize("sample_file", [sample_file_flac, sample_file_wav])
@pytest.mark.parametrize("trim", [(1, 24), (24, None), [(2, 10), (14, 24)]])
def test_ffmpeg_positive_trim_lossless_matches_sox(sample_file: Path, trim) -> None:
    sox_out = Sox(trim=trim).trim_audio(sample_file)
    ff_out = FFMpeg.Trimmer(trim=trim).trim_audio(sample_file)
    assert get_md5_for_stream(ff_out.file) == get_md5_for_stream(sox_out.file)
    assert ff_out.container_delay == 0


def test_parse_audioinfo_preskip_and_shifted_opus(tmp_path: Path) -> None:
    # Shifted MKV Opus has non-zero pts_time on frame 0 (648 pre_skip-truncated samples) and 960 steady-state samples.
    shifted_opus = tmp_path / "shifted_opus.mkv"
    _run_ffmpeg("-itsoffset", "0.05", "-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.5", "-c:a", "libopus", str(shifted_opus))
    info = parse_audioinfo(shifted_opus, is_thd=True, quiet=True)
    assert info.frames and info.frames[0].n == 0
    assert info.num_samples() == 960


def test_ffmpeg_variable_seek_shifted_first_pts(tmp_path: Path) -> None:
    # MKV with video at 0s and TrueHD Atmos shifted by +200ms -> format.start_time=0, audio first_pts=+0.200s.
    shifted_thd = tmp_path / "shifted_thd.mkv"
    _run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=64x64:d=2.0:r=24",
        "-itsoffset",
        "0.200",
        "-i",
        str(sample_file_thd_atmos),
        "-map",
        "0:v:0",
        "-map",
        "1:a:1",
        "-c:v",
        "mpeg2video",
        "-c:a",
        "copy",
        "-shortest",
        str(shifted_thd),
    )
    out = FFMpeg.Trimmer(trim=(405, None), trim_use_ms=True).trim_audio(shifted_thd)
    assert out.container_delay == 8


def test_ffmpeg_extractor_bitdepth_preserves_temp_and_concat(tmp_path: Path) -> None:
    # _analyse_bitdepth must not wipe other files in .temp/ during multi-file extraction.
    sentinel = get_temp_workdir() / "keep_me.tmp"
    sentinel.write_text("ok", encoding="utf-8")
    extracted = FFMpeg.Extractor().extract_audio(sample_file_thd_fake24, is_temp=True)
    assert extracted.file.exists()
    assert sentinel.exists()

    # FFMpeg.Concat must handle format mismatch (via concat filter) and reject empty inputs cleanly.
    mixed = FFMpeg.Concat([sample_file_flac, sample_file_wav]).concat_audio()
    assert mixed.file.exists()
    assert get_total_samples(mixed.file) == get_total_samples(sample_file_flac) + get_total_samples(sample_file_wav)

    with pytest.raises(LoggingException):
        FFMpeg.Concat([]).concat_audio()


def test_preprocessors_and_ensure_valid_in(tmp_path: Path) -> None:
    # Resample(depth=None) must still emit resampling args (not []).
    assert "-ar" in Resample(depth=None, sample_rate=44100).get_args()
    # CustomPreprocessor string args must split into tokens, not single characters.
    assert CustomPreprocessor(args="-ac 2").get_args() == ["-ac", "2"]

    # ensure_valid_in passes existing .flac through when valid_type == ValidInputType.FLAC and no preprocessing runs.
    flac_af = AudioFile.from_file(sample_file_flac, None)
    assert ensure_valid_in(flac_af, supports_pipe=True, preprocess=None, valid_type=ValidInputType.FLAC) is flac_af

    # get_pcm must not inflate 16-bit 48 kHz audio to 24-bit when Resample does not run.
    wav_16 = tmp_path / "s16.wav"
    _run_ffmpeg("-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=0.1", "-c:a", "pcm_s16le", str(wav_16))
    wav_af = AudioFile.from_file(wav_16, None)
    pcm_out = get_pcm(wav_af, wav_af.get_trackinfo(), supports_pipe=False, preprocess=[Resample(depth=16, sample_rate=48000)])
    assert isinstance(pcm_out, AudioFile)
    assert pcm_out.get_trackinfo().bit_depth == 16


def test_ffmpeg_xhe_aac_extract_trim_and_concat() -> None:
    extracted = FFMpeg.Extractor(track=0, preserve_delay=False).extract_audio(sample_file_xhe_aac)
    assert extracted.file.suffix == ".m4a"
    orig_samples = get_total_samples(extracted.file)

    prepended = FFMpeg.Trimmer(trim=(-500, None), trim_use_ms=True).trim_audio(extracted)
    assert prepended.file.suffix == ".m4a"
    assert get_total_samples(prepended.file) - orig_samples == 23552
    assert prepended.container_delay == 9

    cut = FFMpeg.Trimmer(trim=(405, None), trim_use_ms=True).trim_audio(extracted)
    assert get_total_samples(cut.file) - orig_samples == -19456
    assert cut.container_delay == 0

    multi = FFMpeg.Trimmer(trim=[(0, 300), (500, 800)], trim_use_ms=True).trim_audio(extracted)
    assert get_total_samples(multi.file) == 29696

    joined = FFMpeg.Concat([multi, multi]).concat_audio()
    assert joined.file.suffix == ".m4a"
    assert get_total_samples(joined.file) == get_total_samples(multi.file) * 2
