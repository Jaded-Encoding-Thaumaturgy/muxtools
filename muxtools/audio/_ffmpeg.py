from collections.abc import Sequence
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

from ..utils.download import get_executable
from ..utils.env import communicate_stdout, get_temp_workdir, run_commandline
from ..utils.formats import AudioFormat
from ..utils.log import debug, error, info
from ..utils.parsing import parse_audioinfo

SILENCE_THRESHOLD_DB = -60.0
SILENCE_MIN_DURATION = 0.25

_CONTAINER_FORMATS = (AudioFormat.OPUS, AudioFormat.VORBIS, AudioFormat.AAC_XHE)
_PEAK_DB_RE = re.compile(r"Peak level dB:\s*([-\w.]+)")
_SILENCE_START_RE = re.compile(r"silence_start:\s*(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)")
_DECODE_ERROR_MARKERS = (
    "Error submitting packet to decoder",
    "Header missing",
    "Invalid data found when processing input",
)


def escape_concat_name(s: str) -> str:
    """Makes filepaths suitable for ffmpeg concat files."""
    return "'" + s.replace("'", "'\\''") + "'"


def pcm_codec_for_depth(depth: int | None) -> str:
    return "pcm_s16le" if (depth or 16) <= 16 else "pcm_s24le"


def format_output_args(form: AudioFormat) -> list[str]:
    if form.codec_name == "dts":
        return ["-f", "dts"]
    if form == AudioFormat.MP3:
        return ["-map_metadata", "-1", "-write_xing", "0", "-id3v2_version", "0"]
    return []


def copy_stream_args(
    executable: str,
    source: Path,
    output: Path,
    *,
    pre_in: Sequence[str] = (),
    post_in: Sequence[str] = (),
    extra_out: Sequence[str] = (),
) -> list[str]:
    return [
        executable,
        "-y",
        "-hide_banner",
        *pre_in,
        "-i",
        str(source.resolve()),
        *post_in,
        "-map",
        "0:a:0",
        "-map_chapters",
        "-1",
        "-c:a",
        "copy",
        *extra_out,
        str(output.resolve()),
    ]


def calc_prepend_frames(pad_seconds: Fraction, frame_samples: int, sample_rate: int) -> tuple[int, int]:
    """
    Computes the nearest integer number of audio packets to prepend and the remaining
    sub-frame container delay in ms (positive if under-padded, negative if over-padded).
    """
    frame_duration = Fraction(frame_samples, sample_rate)
    count = round(pad_seconds / frame_duration)
    remaining_ms = round((pad_seconds - count * frame_duration) * 1000)
    return count, remaining_ms


def calc_cut_seek(
    target_seconds: Fraction, frame_samples: int, sample_rate: int, first_pts: Fraction = Fraction(0)
) -> tuple[Fraction | None, Fraction, int]:
    """
    Computes the output `-ss` seek target (offset by -0.5 frame so FFmpeg's ceil-seeking
    drops the nearest integer number of frames), the actual cut duration, and the remaining
    sub-frame container delay in ms (positive if over-cut, negative if under-cut).
    """
    frame_duration = Fraction(frame_samples, sample_rate)
    cut_count = round(target_seconds / frame_duration)
    actual_cut = cut_count * frame_duration
    remaining_ms = round((actual_cut - target_seconds) * 1000)
    if cut_count <= 0:
        return None, Fraction(0), remaining_ms
    seek_sec = first_pts + (cut_count - Fraction(1, 2)) * frame_duration
    return seek_sec, actual_cut, remaining_ms


def probe_stream_timing(file: Path, sample_rate: int, caller: Any = None, need_frame_samples: bool = True) -> tuple[int, Fraction]:
    """Probes `(frame_samples, first_pts_seconds)` relative to container `start_time`."""
    args = [
        get_executable("ffprobe"),
        "-v",
        "quiet",
        "-select_streams",
        "a:0",
        "-show_entries",
        "format=start_time:stream=time_base:packet=pts,duration",
        "-read_intervals",
        "%+#5",
        "-of",
        "json",
        str(file.resolve()),
    ]
    first_pts = Fraction(0)
    try:
        rc, out = communicate_stdout(args)
        if rc == 0 and sample_rate > 0:
            data = json.loads(out)
            tb = Fraction(data["streams"][0]["time_base"])
            fmt_start_raw = data.get("format", {}).get("start_time")
            fmt_start = Fraction(fmt_start_raw) if fmt_start_raw not in (None, "N/A") else Fraction(0)
            packets = data.get("packets", ())
            for pkt in packets:
                pts = pkt.get("pts")
                if pts is not None:
                    first_pts = int(pts) * tb - fmt_start
                    break
            if not need_frame_samples:
                return 0, first_pts
            # Coarse container timebases (e.g. 1/1000 in MKV) quantize packet durations; fall back to decoded frame size.
            if tb * sample_rate <= 1:
                for pkt in packets:
                    dur = pkt.get("duration")
                    if dur is not None and str(dur).isdigit() and int(dur) > 0:
                        if (samples := round(int(dur) * tb * sample_rate)) > 0:
                            return samples, first_pts
    except Exception:
        pass
    if not need_frame_samples:
        return 0, first_pts
    return parse_audioinfo(file, is_thd=True, caller=caller).num_samples(), first_pts


def probe_cut_residual(executable: str, source: Path, seek_seconds: Fraction, include_pkt0_dur: bool = False) -> Fraction | None:
    """
    Measures `actual_cut - seek_seconds` for codecs where FFmpeg output `-ss` snaps to a
    keyframe or variable-length packet boundary (TrueHD Atmos major sync, Vorbis).
    """
    args = [
        executable,
        "-hide_banner",
        "-v",
        "error",
        "-i",
        str(source.resolve()),
        "-ss",
        f"{float(seek_seconds):.6f}",
        "-copyts",
        "-start_at_zero",
        "-map",
        "0:a:0",
        "-c:a",
        "copy",
        "-frames:a",
        "1",
        "-f",
        "framecrc",
        "-",
    ]
    rc, out = communicate_stdout(args)
    if rc != 0:
        return None
    tb: Fraction | None = None
    for line in out.splitlines():
        if line.startswith("#tb 0:"):
            try:
                tb = Fraction(line.split(":", 1)[1].strip())
            except ValueError:
                return None
        elif line.startswith("0,") and tb is not None:
            fields = line.split(",")
            if len(fields) >= 3:
                try:
                    pts = int(fields[2].strip())
                    dur = int(fields[3].strip()) if include_pkt0_dur and len(fields) >= 4 else 0
                    return (pts + dur) * tb
                except ValueError:
                    return None
    return None


def _extract_packet(
    executable: str,
    source: Path,
    output: Path,
    form: AudioFormat,
    seek_seconds: float | None = None,
    quiet: bool = True,
) -> bool:
    # Output -ss guarantees landing on a keyframe (e.g. TrueHD major sync) and avoids Ogg negative granule positions.
    post_in = ["-ss", f"{seek_seconds:.6f}", "-avoid_negative_ts", "make_zero"] if seek_seconds is not None else []
    args = copy_stream_args(executable, source, output, post_in=post_in, extra_out=["-frames:a", "1", *format_output_args(form)])
    rc = communicate_stdout(args)[0] if seek_seconds is not None else run_commandline(args, quiet)
    return rc == 0 and output.exists() and output.stat().st_size > 0


def _loop_container_packet(
    executable: str,
    pad_packet: Path,
    repeat_count: int,
    output: Path,
    quiet: bool = True,
    suppress_errors: bool = False,
    caller: Any = None,
) -> Path | None:
    if repeat_count <= 1:
        return pad_packet
    args = copy_stream_args(executable, pad_packet, output, pre_in=["-stream_loop", str(repeat_count - 1)])
    if suppress_errors:
        rc, _ = communicate_stdout(args)
        return output if rc == 0 and output.exists() else None
    if run_commandline(args, quiet) != 0:
        raise error("Failed to generate prepended audio padding using FFMPEG!", caller or "FFMpeg")
    return output


def _measure_packet_peak_db(executable: str, packet_file: Path, form: AudioFormat, temp_dir: Path) -> float | None:
    probe_target = packet_file
    doubled_path: Path | None = None
    input_fmt_args: list[str] = []
    try:
        if form not in _CONTAINER_FORMATS:
            # Doubling handles MP3's 2-frame demuxer minimum and QMF/MDCT filterbank priming (AAC/DTS);
            # explicit -f avoids raw probe thresholds failing on short TrueHD/DTS-HD/DTS:X probes.
            pkt_bytes = packet_file.read_bytes()
            if not pkt_bytes:
                return None
            doubled_path = temp_dir / f"{packet_file.stem}_probe.{form.extension}"
            doubled_path.write_bytes(pkt_bytes * 2)
            probe_target = doubled_path
            input_fmt_args = ["-f", form.codec_name]
        elif form in (AudioFormat.VORBIS, AudioFormat.AAC_XHE):
            # Single-packet Vorbis has 0 granule duration and xHE-AAC uses MDCT overlap-add; remux 2 copies to decode a full frame.
            doubled_path = temp_dir / f"{packet_file.stem}_probe.{form.extension}"
            if _loop_container_packet(executable, packet_file, 2, doubled_path, suppress_errors=True) is None:
                return None
            probe_target = doubled_path

        args = [
            executable,
            "-hide_banner",
            "-v",
            "info",
            *input_fmt_args,
            "-i",
            str(probe_target.resolve()),
            "-map",
            "0:a:0",
            "-af",
            "astats=metadata=0:reset=0",
            "-f",
            "null",
            "-",
        ]
        rc, output = communicate_stdout(args)
        if rc != 0 or any(marker in output for marker in _DECODE_ERROR_MARKERS):
            return None

        matches = _PEAK_DB_RE.findall(output)
        if not matches:
            return None
        val = float(matches[-1].strip())
        return None if math.isnan(val) else val
    except Exception:
        return None
    finally:
        if doubled_path is not None:
            doubled_path.unlink(missing_ok=True)


def _find_silence_timestamp(executable: str, source: Path) -> float | None:
    # Uses Popen instead of communicate_stdout to stop scanning as soon as the first silent region is found.
    args = [
        executable,
        "-hide_banner",
        "-nostats",
        "-v",
        "info",
        "-i",
        str(source.resolve()),
        "-map",
        "0:a:0",
        "-af",
        f"silencedetect=n={SILENCE_THRESHOLD_DB:g}dB:d={SILENCE_MIN_DURATION:g}",
        "-f",
        "null",
        "-",
    ]
    proc = subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    try:
        assert proc.stderr is not None
        for line in proc.stderr:
            if match := _SILENCE_START_RE.search(line):
                return max(0.0, float(match.group(1))) + SILENCE_MIN_DURATION / 2
    finally:
        if proc.stderr is not None:
            proc.stderr.close()
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    return None


def _select_pad_packet(
    executable: str,
    source: Path,
    form: AudioFormat,
    temp_dir: Path,
    find_silent: bool,
    quiet: bool,
    caller: Any,
) -> Path:
    pkt0 = temp_dir / f"{source.stem}_pad_pkt0.{form.extension}"
    if not _extract_packet(executable, source, pkt0, form, quiet=quiet):
        raise error("Failed to extract first audio frame using FFMPEG!", caller)

    if not find_silent:
        return pkt0

    pkt0_peak = _measure_packet_peak_db(executable, pkt0, form, temp_dir)
    if pkt0_peak is not None and pkt0_peak <= SILENCE_THRESHOLD_DB:
        debug(f"First audio frame is already silent ({pkt0_peak:.1f} dB).", caller)
        return pkt0

    debug("First audio frame is not silent; scanning for a silent frame...", caller)
    silence_ts = _find_silence_timestamp(executable, source)
    if silence_ts is None:
        debug("No silent region found; falling back to first audio frame.", caller)
        return pkt0

    candidate = temp_dir / f"{source.stem}_pad_silent.{form.extension}"
    if not _extract_packet(executable, source, candidate, form, seek_seconds=silence_ts, quiet=quiet):
        debug("Failed to extract silent candidate frame; falling back to first audio frame.", caller)
        return pkt0

    cand_peak = _measure_packet_peak_db(executable, candidate, form, temp_dir)
    if cand_peak is not None and cand_peak <= SILENCE_THRESHOLD_DB:
        debug(f"Using silent frame from {silence_ts:.3f}s ({cand_peak:.1f} dB).", caller)
        return candidate

    debug("Silent candidate frame did not verify cleanly; falling back to first audio frame.", caller)
    return pkt0


def concat_copy_streams(
    executable: str,
    parts: Sequence[Path],
    output: Path,
    form: AudioFormat | None = None,
    quiet: bool = True,
    caller: Any = None,
) -> None:
    """Concatenates stream-copied audio parts using FFmpeg's concat demuxer."""
    concat_file = get_temp_workdir() / "concat.txt"
    with concat_file.open("w", encoding="utf-8") as f:
        f.writelines([f"file {escape_concat_name(str(p.resolve()))}\n" for p in parts])
    extra_out = format_output_args(form) if form is not None else ()
    args = copy_stream_args(executable, concat_file, output, pre_in=["-f", "concat", "-safe", "0"], extra_out=extra_out)
    if run_commandline(args, quiet) != 0:
        raise error("Failed to concatenate audio using FFMPEG!", caller or "FFMpeg")


def concat_lossless_streams(
    executable: str,
    parts: Sequence[Path],
    output: Path,
    quiet: bool = True,
    caller: Any = None,
) -> None:
    """Concatenates audio parts via FFmpeg's concat filter into level-0 FLAC."""
    args = [executable, "-y", "-hide_banner"]
    for p in parts:
        args.extend(["-i", str(p.resolve())])
    concat_inputs = "".join(f"[{i}:a:0]" for i in range(len(parts)))
    args.extend(
        [
            "-filter_complex",
            f"{concat_inputs}concat=n={len(parts)}:v=0:a=1[out]",
            "-map",
            "[out]",
            "-map_chapters",
            "-1",
            "-c:a",
            "flac",
            "-compression_level",
            "0",
            str(output.resolve()),
        ]
    )
    if run_commandline(args, quiet) != 0:
        raise error("Failed to concatenate audio using FFMPEG!", caller or "FFMpeg")


def assemble_copy_streams(
    executable: str,
    source: Path,
    parts: list[Path],
    sample_rate: int,
    form: AudioFormat,
    output: Path,
    pad_seconds: Fraction = Fraction(0),
    find_silent: bool = True,
    frame_samples: int = 0,
    quiet: bool = True,
    caller: Any = None,
) -> int:
    """
    Assembles stream-copied `parts` into `output`, optionally prepending repeated encoded
    audio packets for `pad_seconds > 0`. Returns any remaining sub-frame container delay in ms.
    """
    caller = caller or "FFMpeg"
    temp_dir = get_temp_workdir()
    is_container = form in _CONTAINER_FORMATS

    prepend_count = 0
    remaining_delay = 0
    pad_pkt: Path | None = None

    if pad_seconds > 0:
        if frame_samples <= 0:
            frame_samples = probe_stream_timing(parts[0], sample_rate, caller)[0] or probe_stream_timing(source, sample_rate, caller)[0]
        if frame_samples <= 0:
            raise error("Could not determine audio frame duration for prepending silence!", caller)

        prepend_count, remaining_delay = calc_prepend_frames(pad_seconds, frame_samples, sample_rate)

        if prepend_count > 0:
            pad_pkt = _select_pad_packet(executable, source, form, temp_dir, find_silent, quiet, caller)
            if is_container:
                pad_samples = probe_stream_timing(pad_pkt, sample_rate, caller)[0]
                if pad_samples > 0 and pad_samples != frame_samples:
                    frame_samples = pad_samples
                    prepend_count, remaining_delay = calc_prepend_frames(pad_seconds, frame_samples, sample_rate)

        if prepend_count > 0:
            debug(f"Prepending {prepend_count} frame(s) ({prepend_count * frame_samples} samples) to '{source.stem}'...", caller)

    if len(parts) == 1 and prepend_count == 0:
        shutil.move(str(parts[0]), str(output))
        return remaining_delay

    if not is_container:
        if len(parts) > 1 and prepend_count == 0:
            info("Concatenating the tracks...", caller)
        with output.open("wb") as out_f:
            if pad_pkt is not None and prepend_count > 0:
                pkt_bytes = pad_pkt.read_bytes()
                for _ in range(prepend_count):
                    out_f.write(pkt_bytes)
            for part in parts:
                with part.open("rb") as part_f:
                    shutil.copyfileobj(part_f, out_f, 1024 * 1024)
    else:
        if pad_pkt is not None and prepend_count > 0:
            pad_file = _loop_container_packet(
                executable, pad_pkt, prepend_count, temp_dir / f"{source.stem}_pad.{form.extension}", quiet, caller=caller
            )
            assert pad_file is not None
            parts = [pad_file, *parts]
        info("Concatenating the tracks...", caller)
        if form == AudioFormat.VORBIS:
            # Concat directly into Ogg creates a chained bitstream that mkvmerge truncates at the first EOS page.
            tmp_mka = temp_dir / f"{source.stem}_concat.mka"
            concat_copy_streams(executable, parts, tmp_mka, quiet=quiet, caller=caller)
            if run_commandline(copy_stream_args(executable, tmp_mka, output), quiet) != 0:
                raise error("Failed to remux concatenated audio using FFMPEG!", caller)
        else:
            concat_copy_streams(executable, parts, output, quiet=quiet, caller=caller)

    return remaining_delay
