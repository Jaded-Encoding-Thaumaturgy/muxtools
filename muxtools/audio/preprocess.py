import re
from shlex import split as splitcommand
from typing import Annotated, Any
from collections.abc import Sequence
from abc import ABC, abstractmethod
from pydantic import ConfigDict, Field, field_validator
from pydantic.dataclasses import dataclass

from ._dehum import _FLANK_OUTER_HZ, _TARGET_NYQUIST_MARGIN_HZ, DetectedTone, build_dehum_filter, detect_tones
from ..utils.log import error, debug
from ..utils.types import DitherType
from ..muxing.muxfiles import AudioFile
from ..utils.download import get_executable
from ..utils.env import communicate_stdout
from ..utils.files import ensure_path_exists
from ..utils.probe import TrackInfo

__all__ = ["Resample", "Loudnorm", "Downmix", "Pan", "Dehum", "CustomPreprocessor"]

_PositiveFloat = Annotated[float, Field(gt=0, strict=True)]
_PositiveInt = Annotated[int, Field(ge=1, strict=True)]


class Preprocessor(ABC):
    refresh_metadata = False

    def get_filter(self, caller: Any = None) -> str | None:
        return None

    def get_args(self, caller: Any = None) -> Sequence[str]:
        return []

    def analyze(self, file: AudioFile):
        return None

    @abstractmethod
    def can_run(self, track: TrackInfo, preprocessors: Sequence[Any]) -> bool: ...


@dataclass
class Resample(Preprocessor):
    """
    A FFMPEG Resampling preprocessor.
    This is used to dither down to 16 bit and resample to 48kHz by default.
    Uses the sox resampler internally for best results.

    :param dither:          The dither algorithm to use. Uses SoX's default by default.
    :param depth:           The bitdepth to dither to. `None` will not change the depth.
                            You can technically only choose 16 or 32 as 24 is apparently just 32 with padding and needs specific codec support.
    :param sample_rate:     The sample rate to resample to. Defaults to 48kHz because most encoders support it.
    """

    dither: DitherType = DitherType.TRIANGULAR
    depth: int | None = 16
    sample_rate: int = 48000
    refresh_metadata = True

    def can_run(self, track: TrackInfo, preprocessors: Sequence[Any]) -> bool:
        # Run if depth or sample rate differ. Also run if loudnorm is being used.
        return (
            (self.depth and track.bit_depth != self.depth)
            or track.raw_ffprobe.sample_rate != self.sample_rate
            or bool([p for p in preprocessors if isinstance(p, Loudnorm)])
        )

    def get_args(self, caller: Any = None) -> Sequence[str]:
        if caller:
            debug(
                (
                    f"Resampling to {self.depth} bit and {self.sample_rate / 1000} kHz..."
                    if self.depth
                    else f"Resampling to {self.sample_rate / 1000} kHz..."
                ),
                caller,
            )
        return ([] if not self.depth else ["-sample_fmt", f"s{self.depth}"]) + [
            "-ar",
            str(self.sample_rate),
            "-resampler",
            "soxr",
            "-precision",
            "24",
            "-dither_method",
            self.dither.name.lower(),
        ]


class classproperty(object):
    def __init__(self, f):
        self.f = classmethod(f)

    def __get__(self, *a):
        return self.f.__get__(*a)()


@dataclass
class Downmix(Preprocessor):
    """
    A FFMPEG downmixing/pan preprocessor.
    This essentially just uses the [pan](http://ffmpeg.org/ffmpeg-all.html#pan-1) filter and offers a few presets.

    If you're looking for explanations or other infos feel free to read these threads:
    https://superuser.com/questions/852400/properly-downmix-5-1-to-stereo-using-ffmpeg
    https://github.com/mpv-player/mpv/issues/6343

    :param mixing:      The Pan filter string. Defaults to the Dave_750 preset.
                        Honestly no recommendations here. Try them all and use what you prefer.
    :param force:       Force processing even if there are only 2 channels.
    """

    mixing: str | None = None
    force: bool = False
    refresh_metadata = True

    def can_run(self, track: TrackInfo, preprocessors: Sequence[Any]) -> bool:
        return (track.raw_ffprobe.channels or 2) > 2 or self.force

    def get_filter(self, caller: Any = None) -> str:
        if not self.mixing:
            self.mixing = Downmix.Dave_750
        if caller:
            debug("Applying downmix/pan filter...", caller)
        return f"pan={self.mixing}"

    @classproperty
    def ATSC(self) -> str:
        return "stereo|FL<1.0*FL+0.707*FC+0.707*BL+0.707*SL|FR<1.0*FR+0.707*FC+0.707*BR+0.707*SR"

    @classproperty
    def Collier(self) -> str:
        return "stereo|FL=FC+0.30*FL+0.30*BL+0.30*SL|FR=FC+0.30*FR+0.30*BR+0.30*SR"

    @classproperty
    def Dave_750(self) -> str:
        return "stereo|FL=0.5*FC+0.707*FL+0.707*BL+0.707*SL+0.5*LFE|FR=0.5*FC+0.707*FR+0.707*BR+0.707*SR+0.35*LFE"

    @classproperty
    def RFC_7845(self) -> str:
        return "stereo|FL=0.374107*FC+0.529067*FL+0.458186*BL+0.458186*SL+0.264534*BR+0.264534*SR+0.374107*LFE|FR=0.374107*FC+0.529067*FR+0.458186*BR+0.458186*SR+0.264534*BL+0.264534*SL+0.374107*LFE"


Pan = Downmix


@dataclass
class Loudnorm(Preprocessor):
    """
    A FFMPEG normalization preprocessor according to EBU-R128 standards.
    It's strongly recommended to also put a `Resample` preprocessor into the chain as this filter needs to upsample to 192kHz and we don't want to encode that after.

    This will do a dynamic pass first to measure various values and then do the proper pass so it might take a while.

    :param i:           The integrated loudness target. Range is `-70.0` - `-5.0`. Default value is `-24.0`.
    :param lra:         The loudness range target. Range is `1.0` - `50.0`. Default value is `7.0`.
    :param tp:          The maximum true peak. Range is `-9.0` - `+0.0`. Default value is `-2.0`.
    :param offset:      Offset gain. Gain is applied before the true-peak limiter.
                        Will be taken from the analysis in the first pass if None.
    """

    i: float = -24.0
    lra: float = 7.0
    tp: float = -2.0
    offset: float | None = None

    @dataclass
    class Measurements:
        i: float
        lra: float
        tp: float
        thresh: float
        target_offset: float

    def can_run(self, track: TrackInfo, preprocessors: Sequence[Any]) -> bool:
        return True

    def analyze(self, file: AudioFile):
        debug("Analyzing file loudness...", self)
        ffmpeg = get_executable("ffmpeg")
        args = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-i",
            str(ensure_path_exists(file.file, self).resolve()),
            "-map",
            "0:a:0",
            "-filter:a",
            f"loudnorm=I={self.i}:LRA={self.lra}:TP={self.tp}:print_format=json",
            "-f",
            "null",
            "-",
        ]
        rc, output = communicate_stdout(args)
        if rc != 0:
            raise error("Could not properly measure the input file!", self)
        output = output.replace("\n", "").replace("\r", "")
        i_match = re.findall(r"input_i.+?(-?\d+(?:\.\d+)?)", output, re.I)
        tp_match = re.findall(r"input_tp.+?(-?\d+(?:\.\d+)?)", output, re.I)
        lra_match = re.findall(r"input_lra.+?(-?\d+(?:\.\d+)?)", output, re.I)
        thresh_match = re.findall(r"input_thresh.+?(-?\d+(?:\.\d+)?)", output, re.I)
        offset_match = re.findall(r"target_offset.+?(-?\d+(?:\.\d+)?)", output, re.I)
        if not all([i_match, tp_match, lra_match, thresh_match, offset_match]):
            raise error("Could not properly measure the input file!", self)

        self.measurements = self.Measurements(
            float(i_match[0]),
            float(lra_match[0]),
            float(tp_match[0]),
            float(thresh_match[0]),
            float(offset_match[0]),
        )

    def get_filter(self, caller: Any = None) -> str | None:
        if caller:
            debug("Applying loudnorm...", caller)
        if not hasattr(self, "measurements"):
            # Ideally shouldn't run into this lmfao
            return ""
        return (
            f"loudnorm=linear=true:i={self.i}:lra={self.lra}:tp={self.tp}:offset={self.offset if self.offset else self.measurements.target_offset}"
            f":measured_I={self.measurements.i}:measured_tp={self.measurements.tp}:measured_LRA={self.measurements.lra}:measured_thresh={self.measurements.thresh}"
        )


@dataclass(config=ConfigDict(allow_inf_nan=False))
class Dehum(Preprocessor):
    """
    Remove persistent narrowband tonal interference (such as CRT flyback hum).

    By default (`adaptive=True`), the audio is analyzed first—even when manual `frequencies`
    are provided—so notches are only enabled on time ranges where each tone is actually present.
    Set `adaptive=False` to apply notches continuously across the entire track (which also skips
    FFT analysis when manual `frequencies` are supplied).

    :param frequencies:     Frequencies to remove in Hz (or presets `Dehum.NTSC`, `Dehum.PAL`, `Dehum.CRT`).
                            Automatically detected within `frequency_range` if `None`.
    :param bandwidth:       Nominal attenuation bandwidth in Hz.
    :param frequency_range: Frequency range `(low, high)` in Hz for automatic detection.
    :param threshold:       Minimum peak prominence in dB above the local spectral floor.
    :param min_duration:    Minimum total active persistence in seconds for a tone to be filtered.
    :param adaptive:        Restrict filtering to affected sections via FFmpeg `enable` expressions.
                            When `False`, detected or manual frequencies are filtered continuously.
    :param max_tones:       Maximum number of automatically detected tones to remove.
    """

    frequencies: _PositiveFloat | Sequence[_PositiveFloat] | None = None
    bandwidth: _PositiveFloat = 50.0
    frequency_range: tuple[_PositiveFloat, _PositiveFloat] = (12000.0, 20000.0)
    threshold: _PositiveFloat = 15.0
    min_duration: _PositiveFloat = 10.0
    adaptive: bool = True
    max_tones: _PositiveInt = 3

    _sample_rate: int = Field(default=48000, init=False, repr=False)
    _filter_sample_rate: int | None = Field(default=None, init=False, repr=False)
    _detected: list[DetectedTone] | None = Field(default=None, init=False, repr=False)

    @field_validator("frequency_range")
    @classmethod
    def _validate_range(cls, v: tuple[float, float]) -> tuple[float, float]:
        if v[1] <= v[0]:
            raise ValueError("frequency_range must be a valid (low, high) pair with 0 < low < high")
        return v

    def _target_frequencies(self) -> list[float] | None:
        if self.frequencies is None:
            return None
        return [float(self.frequencies)] if isinstance(self.frequencies, (int, float)) else [float(f) for f in self.frequencies]

    @classproperty
    def NTSC(self) -> float:
        return 15734.26

    @classproperty
    def PAL(self) -> float:
        return 15625.0

    @classproperty
    def CRT(self) -> tuple[float, float]:
        return (15625.0, 15734.26)

    def can_run(self, track: TrackInfo, preprocessors: Sequence[Any]) -> bool:
        sr = track.raw_ffprobe.sample_rate or 48000
        nyquist = sr / 2.0
        # Loudnorm upsamples the filtergraph to 192 kHz, so warping must match the active filtergraph rate.
        self._filter_sample_rate = None
        for pre in preprocessors:
            if pre is self:
                break
            if isinstance(pre, Loudnorm):
                self._filter_sample_rate = 192000
                break
        if (targets := self._target_frequencies()) is not None:
            margin = _TARGET_NYQUIST_MARGIN_HZ if self.adaptive else 0.0
            ok = any(0.0 < f < nyquist - margin for f in targets)
        else:
            ok = self.frequency_range[0] < nyquist - _FLANK_OUTER_HZ
        if not ok:
            self._detected = None
        return ok

    def analyze(self, file: AudioFile) -> None:
        self._detected = None
        track_info = file.get_trackinfo()
        self._sample_rate = track_info.raw_ffprobe.sample_rate or 48000
        targets = self._target_frequencies()
        if targets is not None and not self.adaptive:
            return
        debug("Analyzing audio for tonal interference...", self)
        self._detected = detect_tones(
            file,
            track_info,
            frequency_range=self.frequency_range,
            target_frequencies=targets,
            threshold=self.threshold,
            min_duration=self.min_duration,
            bandwidth=self.bandwidth,
            max_tones=self.max_tones,
            caller=self,
        )

    def get_filter(self, caller: Any = None) -> str | None:
        targets = self._target_frequencies()
        items: Sequence[DetectedTone | float] | None = targets if (targets is not None and not self.adaptive) else self._detected
        if not items:
            return None
        sr = self._filter_sample_rate or self._sample_rate
        filt = build_dehum_filter(items, bandwidth=self.bandwidth, sample_rate=sr, adaptive=self.adaptive)
        if filt and caller:
            debug("Applying dehum filter...", caller)
        return filt


@dataclass
class CustomPreprocessor(Preprocessor):
    """
    A custom preprocessor class to pass arbitrary filters or arguments to ffmpeg.

    :param filt:        Audio filter to append to the filterchain. Don't include any flags or whatever.
                        It should look like this `afade=t=in:ss=0:d=15`
    :param args:        Other args you may want to pass to ffmpeg.
    """

    filt: str | None = None
    args: str | Sequence[str] | None = None

    def can_run(self, track: TrackInfo, preprocessors: Sequence[Any]) -> bool:
        return True

    def get_filter(self, caller: Any = None) -> str | None:
        return self.filt

    def get_args(self, caller: Any = None) -> Sequence[str]:
        if isinstance(self.args, str):
            return splitcommand(self.args)
        return list(self.args) if self.args else []
