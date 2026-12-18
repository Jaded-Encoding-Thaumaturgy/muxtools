from dataclasses import dataclass
from datetime import timedelta
from fractions import Fraction
from typing import Sequence, overload
from pathlib import Path
from itertools import takewhile
import subprocess
import os
import re

from .audioutils import sanitize_trims, ensure_valid_in, duration_from_file
from ._ffmpeg import (
    assemble_copy_streams,
    calc_cut_seek,
    escape_concat_name,
    format_output_args,
    probe_cut_residual,
    probe_stream_timing,
)
from ._sox import trim_file, concat_files
from .tools import Extractor, Trimmer, AudioFile, HasExtractor, HasTrimmer
from ..utils.files import ensure_path_exists, make_output, clean_temp_files
from ..utils.formats import AudioFormat
from ..utils.log import error, warn, debug, info, danger
from ..utils.download import get_executable
from ..utils.types import Trim, PathLike, TrackType, TimeSourceT, TimeScaleT, TimeScale
from ..utils.env import get_temp_workdir, run_commandline, communicate_stdout, get_binary_version
from ..utils.subprogress import run_cmd_pb, ProgressBarConfig
from ..utils.convert import resolve_timesource_and_scale, TimeType
from ..utils.probe import ParsedFile

__all__ = ["Eac3to", "Sox", "FFMpeg", "MkvExtract"]


EAC3TO_DELAY_REGEX = r"remaining delay of (?P<delay>(?:-|\+)?\d+)ms could not"


@dataclass
class Eac3to(Extractor):
    """
    Extracts audio files using eac3to

    :param track:               Relative audio track number
    :param output:              Custom output. Can be a dir or a file.
                                Do not specify an extension unless you know what you're doing.
    :param append:              Specify a string of args you can pass to Eac3to
    """

    track: int = 0
    output: PathLike | None = None
    append: str = ""

    # Preserve the existing keyword parameter name.
    def extract_audio(self, input: PathLike, quiet: bool = True, is_temp: bool = False, force_flac: bool = False) -> AudioFile:  # pyrefly: ignore[bad-override-param-name]
        eac3to = get_executable("eac3to")
        input = ensure_path_exists(input, self)
        parsed = ParsedFile.from_file(input, self)
        track = parsed.find_tracks(relative_id=self.track, type=TrackType.AUDIO, caller=self, error_if_empty=True)[0]
        form = track.get_audio_format()
        if not form:
            danger(f"Unrecognized format: {track.codec_name}\nWill extract as wav instead.", self)
            extension = "wav"
        else:
            extension = form.extension

        info(f"Extracting audio track {self.track} from '{input.stem}'...", self)

        out = make_output(input, extension, f"extracted_{self.track}", self.output)
        code, stdout = communicate_stdout(f'"{eac3to}" "{input}" {track.index + 1}: "{out}" {self.append}')
        if code == 0:
            if not out.exists():
                pattern_str = rf"{re.escape(out.stem)} DELAY.*\.{extension}"
                pattern = re.compile(pattern_str, re.IGNORECASE)
                for f in os.listdir(out.parent):
                    if pattern.match(f):
                        f = Path(out.parent, f)
                        out = f.rename(f.with_stem(out.stem))
                        break
            delay = 0

            pattern = re.compile(EAC3TO_DELAY_REGEX)
            for line in stdout.splitlines():
                match = re.search(pattern, line)
                if match:
                    delay = int(match.group("delay"))
                    debug(f"Additional delay of {delay} ms will be applied to fix remaining sync.", self)
            return AudioFile(out, delay, input, duration=duration_from_file(input, self.track))
        else:
            print("", stdout, "")
            raise error(f"eac3to failed to extract audio track {self.track} from '{input}'", self.extract_audio)


@dataclass
class MkvExtract(Extractor):
    def __post_init__(self):
        self.executable = get_executable("mkvextract")


class FFMpeg(HasExtractor, HasTrimmer):
    @dataclass
    class Extractor(Extractor):
        """
        Extracts audio files using FFMPEG

        :param track:               Relative audio track number
        :param preserve_delay:      Will preserve existing container delay
        :param output:              Custom output. Can be a dir or a file.
                                    Do not specify an extension unless you know what you're doing.
        :param skip_analysis:       Skip the audio analysis with FLAC for wasted bits on lossless audio.
        """

        track: int = 0
        preserve_delay: bool = True
        output: PathLike | None = None
        skip_analysis: bool = False

        def __post_init__(self):
            self.executable = get_executable("ffmpeg")

        # Preserve the existing keyword parameter name.
        def extract_audio(self, input: PathLike, quiet: bool = True, is_temp: bool = False, force_flac: bool = False) -> AudioFile:  # pyrefly: ignore[bad-override-param-name]
            input = ensure_path_exists(input, self)
            parsed = ParsedFile.from_file(input, self)
            track = parsed.find_tracks(relative_id=self.track, type=TrackType.AUDIO, caller=self, error_if_empty=True)[0]
            form = track.get_audio_format()
            if not self._no_print:
                info(f"Extracting audio track {self.track} from '{parsed.source.stem}'...", self)
            if not form:
                lossy = False
                extension = "wav"
                danger("Unrecognized format: {track.format}\nWill extract as wav instead.", self)
                out = make_output(input, extension, f"extracted_{self.track}", self.output, temp=is_temp)
            else:
                lossy = form.is_lossy
                extension = form.extension
                out = make_output(input, form.extension, f"extracted_{self.track}", self.output, temp=is_temp)

            args = [self.executable, "-hide_banner", "-i", str(input.resolve()), "-map_chapters", "-1", "-map", f"0:a:{self.track}"]

            specified_depth = track.bit_depth or 16
            could_truncate = (
                not self.skip_analysis
                and not lossy
                and form
                and not form.should_not_transcode()
                and bool(actual_depth := self._analyse_bitdepth(input, specified_depth, quiet))
                and specified_depth > actual_depth
            )
            will_truncate = False

            if could_truncate:
                if specified_depth > actual_depth:
                    debug(f"Detected fake/padded {specified_depth} bit. Actual depth is {actual_depth} bit.", self)
                if actual_depth <= 16:
                    debug("Track will be converted to flac and truncated to 16 bit instead.", self)
                    out = make_output(input, "flac", f"extracted_{self.track}", self.output, temp=is_temp)
                    args.extend(["-c:a", "flac", "-sample_fmt", "s16", "-compression_level", "0"])
                    will_truncate = True

            if not will_truncate:
                if force_flac and extension in ["dts", "wav"] and not lossy:
                    out = make_output(input, "flac", f"extracted_{self.track}", self.output, temp=is_temp)
                    args.extend(["-c:a", "flac", "-compression_level", "0"])
                else:
                    if extension == "wav":
                        args.extend(["-c:a", "pcm_s16le" if specified_depth <= 16 else "pcm_s24le", "-rf64", "auto"])
                    else:
                        args.extend(["-c:a", "copy"])
                        if extension == "dtshd" or extension == "dts":
                            # FFMPEG screams about dtshd not being a known output format but ffmpeg -formats lists it....
                            args.extend(["-f", "dts"])

            args.append(str(out))
            duration = duration_from_file(input, self.track)
            if not run_cmd_pb(args, quiet, ProgressBarConfig("Extracting...", duration)):
                return AudioFile(out, track.container_delay if self.preserve_delay else 0, input, None, duration)
            else:
                raise error("Failed to extract audio track using ffmpeg", self)

        def _analyse_bitdepth(self, file_in: PathLike, specified_depth: int, quiet: bool) -> int:
            flac = get_executable("flac", can_error=False)
            if not flac:
                warn("No FLAC executable found. Please disable analysis explicitly or make sure you have FLAC in your path.", self)
                return 0
            debug("Analysing audio track with libFLAC...", self)
            version = get_binary_version(flac, r"flac .+? version (\d\.\d+\.\d+)")
            temp_out = make_output(file_in, "flac", "analysis", temp=True)
            args_ffmpeg = [
                self.executable,
                "-hide_banner",
                "-i",
                str(file_in),
                "-map",
                f"0:a:{self.track}",
                "-f",
                "w64",
                "-c:a",
                "pcm_s16le" if specified_depth <= 16 else "pcm_s24le",
                "-",
            ]
            ffmpeg_process = subprocess.Popen(
                args_ffmpeg, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL if quiet else None, text=False
            )
            args_flac = [flac, "-0", "-o", str(temp_out), "-"]
            if not version or re.search(r"1\.[2|3|4]\.\d+?", version):
                warn("Using outdated FLAC encoder that does not support threading!", self)
            else:
                args_flac.append(f"--threads={min(os.cpu_count() or 1, 8)}")

            flac_returncode = run_commandline(args_flac, quiet, stdin=ffmpeg_process.stdout)
            if flac_returncode:
                danger("Failed to encode temp file via flac for analysis!", self)
                clean_temp_files()
                return 0
            returncode, stdout = communicate_stdout([flac, "-sac", str(temp_out)])
            if returncode:
                danger("Failed to analyse the temporary flac file!", self)
                clean_temp_files()
                return 0

            total = 0
            n = 0
            for line in stdout.splitlines():
                if "wasted_bits" not in line:
                    continue
                idx = line.index("wasted_bits") + len("wasted_bits") + 1
                try:
                    wasted_bits = int("".join(takewhile(str.isdigit, line[idx : idx + 3])))
                    total += specified_depth - wasted_bits
                    n += 1
                except:
                    debug(line, self)

            average_bits = 0
            if n > 0:
                average_bits = ((total * 10 // n) + 5) // 10
            else:
                danger("Audio analysis resulted in no valid bit depth entries!", self)

            clean_temp_files()
            return average_bits

    @dataclass
    class Trimmer(Trimmer):
        """
        Trims audio files using FFMPEG.
        Supports prepending silence using a negative start value on the first trim (just like SoX).
        If you're working with lossless files it is strongly recommended to use SoX instead.

        :param trim:                Can be a single trim or a sequence of trims.\n
                                    A negative start value on the first trim prepends silence of that duration.
        :param preserve_delay:      Will preserve existing container delay
        :param trim_use_ms:         Will use milliseconds instead of frame numbers
        :param timesource:          The source of timestamps/timecodes. For details check the docstring on the type.
        :param timescale:           Unit of time (in seconds) in terms of which frame timestamps are represented.\n
                                    For details check the docstring on the type.
        :param num_frames:          Total number of frames used for calculations
        :param output:              Custom output. Can be a dir or a file.
                                    Do not specify an extension unless you know what you're doing.
        :param find_silent_frame:   When prepending silence without reencoding, scan for a silent packet in the stream if the first packet is not silent.\n
                                    Disable for a faster pass that always repeats packet 0. (Mirroring what eac3to does)
        """

        trim: Trim | list[Trim] | None = None
        preserve_delay: bool = False
        trim_use_ms: bool = False
        timesource: TimeSourceT = Fraction(24000, 1001)
        timescale: TimeScaleT = TimeScale.MKV
        num_frames: int = 0
        output: PathLike | None = None
        find_silent_frame: bool = True

        def _trim_to_seconds(self, value: int) -> Fraction:
            if value < 0:
                raise error(f"Expected a non-negative trim value, got {value}.", self)
            if self.trim_use_ms:
                return Fraction(value, 1000)
            return self.resolved_ts.frame_to_time(value, TimeType.EXACT)

        def _trim_lossless(
            self,
            ffmpeg: str,
            fileIn: AudioFile,
            trims: list[Trim],
            pad_seconds: Fraction,
            sample_rate: int,
            out: Path,
            quiet: bool,
        ) -> AudioFile:
            temp_dir = get_temp_workdir()
            pad_samples = round(pad_seconds * sample_rate)
            codec_args = ["-c:a", "flac", "-compression_level", "0"]

            parts: list[Path] = []
            for i, (start, end) in enumerate(trims):
                filters: list[str] = []
                start_sample = 0 if start is None or start <= 0 else round(self._trim_to_seconds(start) * sample_rate)
                if end is not None:
                    end_sample = round(self._trim_to_seconds(end) * sample_rate)
                    if end_sample <= start_sample:
                        raise error(f"The trim {(start, end)} has a non-positive duration.", self)
                    filters.append(f"atrim=start_sample={start_sample}:end_sample={end_sample}")
                elif start_sample > 0:
                    filters.append(f"atrim=start_sample={start_sample}")
                if filters:
                    filters.append("asetpts=PTS-STARTPTS")
                if i == 0 and pad_samples > 0:
                    filters.append(f"adelay={pad_samples}S:all=1")

                part_out = out if len(trims) == 1 else temp_dir / f"{fileIn.file.stem}_part{i}.flac"
                part_args = [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-i",
                    str(fileIn.file.resolve()),
                    "-map",
                    "0:a:0",
                    "-map_chapters",
                    "-1",
                    *(["-filter:a", ",".join(filters)] if filters else []),
                    *codec_args,
                    str(part_out.resolve()),
                ]
                if run_commandline(part_args, quiet):
                    raise error("Failed to trim audio using FFMPEG!", self)
                parts.append(part_out)

            if len(parts) > 1:
                info("Concatenating the tracks...", self)
                # Use the concat filter rather than the concat demuxer so each FLAC part is decoded with its own STREAMINFO blocksize.
                concat_args = [ffmpeg, "-y", "-hide_banner"]
                for p in parts:
                    concat_args.extend(["-i", str(p.resolve())])
                concat_inputs = "".join(f"[{i}:a:0]" for i in range(len(parts)))
                concat_args.extend(
                    [
                        "-filter_complex",
                        f"{concat_inputs}concat=n={len(parts)}:v=0:a=1[out]",
                        "-map",
                        "[out]",
                        "-map_chapters",
                        "-1",
                        *codec_args,
                        str(out.resolve()),
                    ]
                )
                if run_commandline(concat_args, quiet):
                    raise error("Failed to concatenate trimmed audio using FFMPEG!", self)

            debug("Done", self)
            return AudioFile(out, fileIn.container_delay if self.preserve_delay else 0, fileIn.source)

        def _trim_copy(
            self,
            ffmpeg: str,
            fileIn: AudioFile,
            trims: list[Trim],
            pad_seconds: Fraction,
            sample_rate: int,
            form: AudioFormat,
            out: Path,
            quiet: bool,
        ) -> AudioFile:
            temp_dir = get_temp_workdir()
            direct_single = len(trims) == 1 and pad_seconds == 0
            out_fmt_args = format_output_args(form)
            is_variable_seek = form in (AudioFormat.TRUEHD_ATMOS, AudioFormat.VORBIS)

            frame_samples = 0
            first_pts = Fraction(0)
            if not is_variable_seek and any((start is not None and start > 0) or end is not None for start, end in trims):
                frame_samples, first_pts = probe_stream_timing(fileIn.file, sample_rate, self)
            frame_duration = Fraction(frame_samples, sample_rate) if frame_samples > 0 else Fraction(0)

            parts: list[Path] = []
            cut_delay = 0
            for i, (start, end) in enumerate(trims):
                target_start = self._trim_to_seconds(start) if start is not None and start > 0 else Fraction(0)
                target_end = self._trim_to_seconds(end) if end is not None else None
                if target_end is not None and target_end <= target_start:
                    raise error(f"The trim {(start, end)} has a non-positive duration.", self)

                seek_sec: Fraction | None = None
                actual_cut = Fraction(0)
                part_delay = 0
                if target_start > 0:
                    if is_variable_seek:
                        residual = probe_cut_residual(ffmpeg, fileIn.file, target_start, include_pkt0_dur=form == AudioFormat.VORBIS)
                        if residual is not None and target_start <= residual:
                            part_delay = round(-target_start * 1000)
                        elif residual is not None:
                            seek_sec = target_start
                            actual_cut = target_start + residual
                            part_delay = round(residual * 1000)
                        else:
                            seek_sec = target_start
                            actual_cut = target_start
                    elif frame_samples > 0:
                        seek_sec, actual_cut, part_delay = calc_cut_seek(target_start, frame_samples, sample_rate, first_pts)
                    else:
                        seek_sec = target_start
                        actual_cut = target_start

                if i == 0 and pad_seconds == 0:
                    cut_delay = part_delay

                post_in: list[str] = []
                if seek_sec is not None:
                    post_in.extend(["-ss", f"{float(seek_sec):.6f}"])
                if target_end is not None:
                    if not is_variable_seek and frame_duration > 0:
                        frame_count = round(target_end / frame_duration) - int(actual_cut / frame_duration)
                        if frame_count <= 0:
                            raise error(f"The trim {(start, end)} has a non-positive duration.", self)
                        post_in.extend(["-frames:a", str(frame_count)])
                    else:
                        if target_end <= actual_cut:
                            raise error(f"The trim {(start, end)} has a non-positive duration.", self)
                        # FFmpeg anchors -t to -ss (seek_sec), not to the snapped keyframe (actual_cut).
                        dur_sec = target_end - (seek_sec if seek_sec is not None else Fraction(0))
                        post_in.extend(["-t", f"{float(dur_sec):.6f}"])
                if seek_sec is not None:
                    post_in.extend(["-avoid_negative_ts", "make_zero"])

                part_out = out if direct_single else temp_dir / f"{fileIn.file.stem}_part{i}.{form.extension}"
                part_args = [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-i",
                    str(fileIn.file.resolve()),
                    *post_in,
                    "-map",
                    "0:a:0",
                    "-map_chapters",
                    "-1",
                    "-c:a",
                    "copy",
                    *out_fmt_args,
                    str(part_out.resolve()),
                ]
                if run_commandline(part_args, quiet) or not part_out.exists() or part_out.stat().st_size == 0:
                    raise error("Failed to trim audio using FFMPEG!", self)
                parts.append(part_out)

            if direct_single:
                remaining_delay = cut_delay
            else:
                prepend_delay = assemble_copy_streams(
                    ffmpeg, fileIn.file, parts, sample_rate, form, out, pad_seconds, self.find_silent_frame, quiet, self
                )
                remaining_delay = prepend_delay if pad_seconds > 0 else cut_delay

            if remaining_delay != 0:
                debug(f"Additional delay of {remaining_delay} ms will be applied to fix remaining sync", self)

            cont_delay = remaining_delay + (fileIn.container_delay if self.preserve_delay else 0)
            debug("Done", self)
            return AudioFile(out, cont_delay, fileIn.source)

        def trim_audio(self, fileIn: AudioFile | PathLike, quiet: bool = True) -> AudioFile:
            if not isinstance(fileIn, AudioFile):
                fileIn = AudioFile.from_file(fileIn, self)
            self.resolved_ts = resolve_timesource_and_scale(self.timesource, self.timescale, caller=self)
            trims = sanitize_trims(self.trim, self.num_frames, not self.trim_use_ms, allow_negative_start=True, caller=self)
            if not trims:
                raise error("No valid trims were provided!", self)

            parsed = ParsedFile.from_file(fileIn.file, self)
            track = parsed.find_tracks(relative_id=0, type=TrackType.AUDIO, caller=self, error_if_empty=True)[0]
            form = track.get_audio_format()
            if not form:
                raise error(f"Unrecognized format: {track.codec_name}", self)

            ffmpeg = get_executable("ffmpeg")
            stream_copy = form.should_not_transcode()
            sample_rate = track.raw_ffprobe.sample_rate or 48000
            extension = form.extension if stream_copy else "flac"
            out = make_output(fileIn.file, extension, "trimmed", self.output)

            try:
                if len(trims) == 1:
                    info(f"Trimming '{fileIn.file.stem}' with ffmpeg...", self)
                else:
                    info(f"Generating trimmed tracks for '{fileIn.file.stem}'...", self)

                first_start = trims[0][0]
                pad_seconds = self._trim_to_seconds(-first_start) if first_start is not None and first_start < 0 else Fraction(0)
                if stream_copy:
                    return self._trim_copy(ffmpeg, fileIn, trims, pad_seconds, sample_rate, form, out, quiet)
                return self._trim_lossless(ffmpeg, fileIn, trims, pad_seconds, sample_rate, out, quiet)
            finally:
                clean_temp_files()

    @dataclass
    class Concat:
        """
        Concat two or more audio files using FFMPEG.
        (Also transcodes to FLAC if the formats don't match)

        :param files:       List of PathLike or AudioFile to concat.

        """

        files: Sequence[PathLike] | Sequence[AudioFile]
        output: PathLike | None = None

        def concat_audio(self, quiet: bool = True) -> AudioFile:
            audio_files = list[AudioFile]()
            for f in self.files:
                if isinstance(f, AudioFile):
                    audio_files.append(f)
                    continue
                audio_files.append(FFMpeg.Extractor().extract_audio(f))

            if any([af.has_multiple_tracks(self) for af in audio_files]):
                raise error("One or more files passed have more than one audio track!", self)

            info(f"Concatenating {len(audio_files)} audio tracks...", self)

            concat_file = get_temp_workdir() / "concat.txt"
            with open(concat_file, "w", encoding="utf-8") as fout:
                fout.writelines([f"file {escape_concat_name(str(af.file.resolve()))}\n" for af in audio_files])

            first_format = audio_files[0].get_trackinfo().get_audio_format()
            if not first_format:
                raise error(f"Concat cannot work with unknown formats! ({audio_files[0].get_trackinfo().codec_name})", self)

            format_mismatch = not all([af.get_trackinfo().get_audio_format() == first_format for af in audio_files[1:]])
            if format_mismatch or first_format.extension == "wav":
                out_codec = "flac"
                out_ext = "flac"
            else:
                out_codec = "copy"
                out_ext = first_format.extension

            output = make_output(audio_files[0].file, out_ext, "concat", self.output)
            args = [get_executable("ffmpeg"), "-f", "concat", "-safe", "0", "-i", str(concat_file), "-c", out_codec, str(output)]

            if not run_commandline(args, quiet):
                debug("Done", self)
                clean_temp_files()

                durations = [af.duration for af in audio_files if af.duration]
                final_dura = timedelta(milliseconds=0)
                for dura in durations:
                    final_dura += dura

                return AudioFile(output, audio_files[0].container_delay, audio_files[0].source, duration=final_dura)
            else:
                clean_temp_files()
                raise error("Failed to trim audio using FFMPEG!", self)


@dataclass
class Sox(Trimmer):
    """
    Trim lossless audio using SoX.

    :param trim:                List of Trims or a single Trim, which is a Tuple of two frame numbers or milliseconds
    :param preserve_delay:      Keeps existing container delay if True
    :param trim_use_ms:         Will use milliseconds instead of frame numbers
    :param timesource:          The source of timestamps/timecodes. For details check the docstring on the type.
    :param timescale:           Unit of time (in seconds) in terms of which frame timestamps are represented.\n
                                For details check the docstring on the type.
    :param num_frames:          Total number of frames used for calculations
    :param output:              Custom output. Can be a dir or a file.
                                Do not specify an extension unless you know what you're doing.
    """

    trim: Trim | list[Trim] | None = None
    preserve_delay: bool = False
    trim_use_ms: bool = False
    timesource: TimeSourceT = Fraction(24000, 1001)
    timescale: TimeScaleT = TimeScale.MKV
    num_frames: int = 0
    output: PathLike | None = None

    @overload
    def _conv(self, val: int) -> float: ...

    @overload
    def _conv(self, val: None) -> None: ...

    def _conv(self, val: int | None) -> float | None:
        if val is None:
            return None

        if self.trim_use_ms:
            return abs(val) / 1000
        else:
            return self.resolved_ts.frame_to_time(abs(val), TimeType.EXACT).__float__()

    def __post_init__(self) -> None:
        self.executable = get_executable("sox")

    def trim_audio(self, fileIn: AudioFile | PathLike, quiet: bool = True) -> AudioFile:
        if not isinstance(fileIn, AudioFile):
            fileIn = AudioFile.from_file(fileIn, self)
        out = make_output(fileIn.file, "flac", "trimmed", self.output)
        self.resolved_ts = resolve_timesource_and_scale(self.timesource, self.timescale, caller=self)
        trim = sanitize_trims(self.trim, self.num_frames, not self.trim_use_ms, allow_negative_start=True, caller=self)
        try:
            source = ensure_valid_in(fileIn, caller=self, supports_pipe=False)

            if len(trim) > 1:
                files_to_concat = []
                info(f"Generating trimmed tracks for '{fileIn.file.stem}'...", self)
                for i, t in enumerate(trim):
                    trim_start = t[0] or 0
                    pad_start = self._conv(trim_start) if trim_start < 0 and i == 0 else 0.0
                    tout = get_temp_workdir() / f"{fileIn.file.stem}_trimmed_part{i}.wav"
                    trim_file(
                        self.executable,
                        source.file,
                        tout,
                        0.0 if pad_start else self._conv(trim_start),
                        self._conv(t[1]),
                        pad_start,
                        quiet,
                    )
                    files_to_concat.append(tout)

                info("Concatenating the tracks...", self)
                concat_files(self.executable, files_to_concat, out, quiet)
            else:
                info(f"Applying trim to '{fileIn.file.stem}'", self)
                t = trim[0]
                trim_start = t[0] or 0
                pad_start = self._conv(trim_start) if trim_start < 0 else 0.0
                trim_file(
                    self.executable,
                    source.file,
                    out,
                    0.0 if pad_start else self._conv(trim_start),
                    self._conv(t[1]),
                    pad_start,
                    quiet,
                )
            debug("Done", self)
        finally:
            clean_temp_files()

        return AudioFile(out.resolve(), fileIn.container_delay if self.preserve_delay else 0, fileIn.source)
