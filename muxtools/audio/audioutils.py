import os
import re
import subprocess
from datetime import timedelta
from typing import Any, Literal, overload
from collections.abc import Sequence

from ._ffmpeg import pcm_codec_for_depth
from .preprocess import Preprocessor, Resample
from ..utils.files import make_output, ensure_path_exists
from ..muxing.muxfiles import AudioFile
from ..utils.log import debug, warn, error, danger
from ..utils.download import get_executable
from ..utils.env import get_temp_workdir, communicate_stdout
from ..utils.types import Trim, ValidInputType, PathLike
from ..utils.subprogress import run_cmd_pb, ProgressBarConfig
from ..utils.probe import TrackInfo
from ..utils.formats import AudioFormat

__all__ = ["ensure_valid_in", "sanitize_trims", "qaac_compatcheck", "has_libFDK"]


def sanitize_pre(preprocess: Preprocessor | Sequence[Preprocessor] | None = None) -> list[Preprocessor]:
    if not preprocess:
        return []
    return list(preprocess) if isinstance(preprocess, Sequence) else [preprocess]


@overload
def ensure_valid_in(
    fileIn: AudioFile,
    supports_pipe: Literal[True] = ...,
    preprocess: Preprocessor | Sequence[Preprocessor] | None = None,
    valid_type: ValidInputType = ValidInputType.FLAC,
    caller: Any = None,
) -> AudioFile | subprocess.Popen: ...


@overload
def ensure_valid_in(
    fileIn: AudioFile,
    supports_pipe: Literal[False] = ...,
    preprocess: Preprocessor | Sequence[Preprocessor] | None = None,
    valid_type: ValidInputType = ValidInputType.FLAC,
    caller: Any = None,
) -> AudioFile: ...


def ensure_valid_in(
    fileIn: AudioFile,
    supports_pipe: bool = True,
    preprocess: Preprocessor | Sequence[Preprocessor] | None = None,
    valid_type: ValidInputType = ValidInputType.FLAC,
    caller: Any = None,
) -> AudioFile | subprocess.Popen:
    """
    Ensures valid input for any encoder that accepts flac (all of them).
    Passes existing file if no need to dither and is either wav or flac.
    """
    if fileIn.has_multiple_tracks(caller):
        msg = f"'{fileIn.file.name}' is a container with multiple tracks.\n"
        msg += f"The first audio track will be {'piped' if supports_pipe else 'extracted'} using default ffmpeg."
        warn(msg, caller)
    trackinfo = fileIn.get_trackinfo()
    container = fileIn.get_containerinfo()
    preprocess = sanitize_pre(preprocess)

    form = trackinfo.get_audio_format()
    if form:
        if form.is_lossy:
            danger(f"It's strongly recommended to not reencode lossy audio! ({trackinfo.codec_name})", caller)
        elif form.should_not_transcode():
            warn("Encoding tracks with special DTS Features or Atmos is very much discouraged.", caller)

    wont_process = not any([p.can_run(trackinfo, preprocess) for p in preprocess])

    if (form == AudioFormat.PCM and container.format_name.lower() == "wav") and wont_process:
        return fileIn
    if (
        (valid_type == ValidInputType.FLAC or valid_type.allows_flac())
        and (form == AudioFormat.FLAC and container.format_name.lower() == "flac")
        and wont_process
    ):
        return fileIn
    if valid_type.allows_flac():
        valid_type = valid_type.remove_flac()

    if valid_type == ValidInputType.FLAC:
        from .encoders import FF_FLAC

        if supports_pipe:
            return FF_FLAC(preprocess=preprocess).get_pipe(fileIn)
        else:
            return FF_FLAC(compression_level=0, preprocess=preprocess, output=os.path.join(get_temp_workdir(), "tempflac")).encode_audio(
                fileIn, temp=True
            )
    else:
        return get_pcm(fileIn, trackinfo, supports_pipe, preprocess, valid_type, caller)


def get_preprocess_args(
    fileIn: AudioFile, preprocessors: Preprocessor | Sequence[Preprocessor] | None, track_info: TrackInfo, caller: Any = None
) -> list[str]:
    preprocessors = sanitize_pre(preprocessors)
    args = list[str]()
    if any([p.can_run(track_info, preprocessors) for p in preprocessors]):
        filters = list[str]()
        for pre in [p for p in preprocessors if p.can_run(track_info, preprocessors)]:
            pre.analyze(fileIn)
            args.extend(pre.get_args(caller=caller))
            filt = pre.get_filter(caller=caller)
            if filt:
                filters.append(filt)
        if filters:
            args.extend(["-filter:a", ",".join(filters)])
    return args


@overload
def get_pcm(
    fileIn: AudioFile,
    track_info: TrackInfo | None = None,
    supports_pipe: Literal[True] = ...,
    preprocess: Sequence[Preprocessor] | None = None,
    valid_type: ValidInputType = ValidInputType.RF64,
    caller: Any = None,
    *,
    pcm_codec: str | None = None,
    output_format: str | None = None,
    sample_rate: int | None = None,
) -> subprocess.Popen[bytes]: ...


@overload
def get_pcm(
    fileIn: AudioFile,
    track_info: TrackInfo | None = None,
    supports_pipe: Literal[False] = ...,
    preprocess: Sequence[Preprocessor] | None = None,
    valid_type: ValidInputType = ValidInputType.RF64,
    caller: Any = None,
    *,
    pcm_codec: str | None = None,
    output_format: str | None = None,
    sample_rate: int | None = None,
) -> AudioFile: ...


@overload
def get_pcm(
    fileIn: AudioFile,
    track_info: TrackInfo | None = None,
    supports_pipe: bool = True,
    preprocess: Sequence[Preprocessor] | None = None,
    valid_type: ValidInputType = ValidInputType.RF64,
    caller: Any = None,
    *,
    pcm_codec: str | None = None,
    output_format: str | None = None,
    sample_rate: int | None = None,
) -> AudioFile | subprocess.Popen[bytes]: ...


def get_pcm(
    fileIn: AudioFile,
    track_info: TrackInfo | None = None,
    supports_pipe: bool = True,
    preprocess: Sequence[Preprocessor] | None = None,
    valid_type: ValidInputType = ValidInputType.RF64,
    caller: Any = None,
    *,
    pcm_codec: str | None = None,
    output_format: str | None = None,
    sample_rate: int | None = None,
) -> AudioFile | subprocess.Popen[bytes]:
    ffmpeg = get_executable("ffmpeg")
    track_info = track_info or fileIn.get_trackinfo()
    preprocess = sanitize_pre(preprocess)
    args = [ffmpeg, "-y", "-i", str(fileIn.file), "-map", "0:a:0"]
    args.extend(get_preprocess_args(fileIn, preprocess, track_info, caller))
    if sample_rate:
        args.extend(["-ar", str(sample_rate), "-resampler", "soxr", "-precision", "24"])
    if pcm_codec:
        args.extend(["-c:a", pcm_codec])
    else:
        target_depth = track_info.bit_depth or 16
        for pre in preprocess:
            if isinstance(pre, Resample) and pre.can_run(track_info, preprocess) and pre.depth:
                target_depth = pre.depth
        args.extend(["-c:a", pcm_codec_for_depth(target_depth)])
    if output_format:
        fmt = output_format
    elif valid_type == ValidInputType.RF64:
        args.extend(["-rf64", "auto"])
        fmt = "wav"
    else:
        fmt = "w64"

    if supports_pipe:
        if not output_format:
            debug("Piping audio to ensure valid input using ffmpeg...", caller)
        args[1:1] = ["-hide_banner", "-nostats", "-loglevel", "error"]
        args.extend(["-f", fmt, "-"])
        return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=False)
    else:
        debug("Preparing audio to ensure valid input using ffmpeg...", caller)
        output = make_output(fileIn.file, fmt, "ffmpeg", temp=True)
        if output_format:
            args.extend(["-f", fmt])
        args.append(str(output))
        if not run_cmd_pb(args, pbc=ProgressBarConfig("Preparing...", duration_from_file(fileIn))):
            return AudioFile(output, fileIn.container_delay, fileIn.source)
        else:
            raise error("Failed to convert to desired intermediary!", ensure_valid_in)


def sanitize_trims(
    trims: Trim | list[Trim] | None, total_frames: int = 0, uses_frames: bool = True, allow_negative_start: bool = False, caller: Any = None
) -> list[Trim]:
    caller = caller if caller else sanitize_trims
    if trims is None:
        return []
    if not isinstance(trims, (list, tuple)):
        raise error("Trims must be a list of 2-tuples (or just one 2-tuple)", caller)
    if not isinstance(trims, list):
        trims = [trims]
    for index, trim in enumerate(trims):
        if not isinstance(trim, tuple):
            raise error(f"The trim {trim} is not a tuple", caller)
        if len(trim) != 2:
            raise error(f"The trim {trim} needs 2 elements", caller)
        for i in trim:
            if not isinstance(i, (int, type(None))):
                raise error(f"The trim {trim} must have 2 ints or None's", caller)
        if trim[-1] == 0:
            raise error("Slices cannot end with 0, if attempting to use an empty slice, use `None`", caller)

        start, end = trim
        if start and start < 0 and not allow_negative_start and index == 0:
            raise error("The first part of a trim cannot be negative.", caller)

        is_prepend_start = allow_negative_start and index == 0 and start is not None and start < 0
        needs_total_frames = (end is not None and end < 0) or (start is not None and start < 0 and not is_prepend_start)

        if needs_total_frames:
            if not uses_frames:
                raise error("If you use milliseconds to trim you cannot use negative values.", caller)
            if not total_frames:
                raise error("If you want to use negative trims you gotta pass a total frame number.", caller)

        if end is not None and end < 0:
            end = total_frames + end
            if end <= 0:
                raise error(f"The trim {trim} resolves to a non-positive end frame ({end}).", caller)
            trims[index] = (start, end)

        if start is not None and start < 0 and not is_prepend_start:
            start = total_frames + start
            if start < 0:
                raise error(f"The trim {trim} resolves to a negative start frame ({start}).", caller)
            trims[index] = (start, end)

    return trims


def duration_from_file(fileIn: PathLike | AudioFile, track: int = 0, caller: Any = None) -> timedelta:
    from ..utils.parsing import timedelta_from_formatted

    if isinstance(fileIn, AudioFile):
        if fileIn.duration:
            return fileIn.duration
        else:
            fileIn = fileIn.file

    args = [
        get_executable("ffprobe"),
        "-v",
        "error",
        "-select_streams",
        str(track),
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        "-sexagesimal",
        str(ensure_path_exists(fileIn, duration_from_file)),
    ]

    try:
        p = subprocess.run(args, capture_output=True, text=True)
        if p.returncode != 0:
            raise Exception("Failed to parse")
        return timedelta_from_formatted((p.stderr + p.stdout).strip())
    except:
        warn("Could not parse duration from track. Will assume 24 minutes.", caller)
        return timedelta(minutes=24)


def has_libFDK() -> bool:
    """
    Returns if whatever installation of ffmpeg being used has been compiled with libFDK
    """
    exe = get_executable("ffmpeg")
    _, readout = communicate_stdout([exe, "-encoders"])
    for line in readout.splitlines():
        if "libfdk_aac" in line.lower():
            return True
    return False


def qaac_compatcheck() -> str:
    """
    Checks if the qAAC installation has libflac and returns the qaac version.
    """
    exe = get_executable("qaac")
    _, readout = communicate_stdout([exe, "--check"])
    if "libflac" not in readout.lower():
        raise error(
            "Your installation of qaac does not have libFLAC.\nIt is needed for proper piping from ffmpeg etc."
            + "\nYou can download it from https://github.com/xiph/flac/releases or run muxtools deps"
            + "\nFor installation check https://github.com/nu774/qaac/wiki/Installation",
            "QAAC",
        )

    if match := re.search(r"qaac (\d+\.\d+(?:\.\d+)?)", readout, re.I):
        return match.group(1)

    return "Unknown version"
