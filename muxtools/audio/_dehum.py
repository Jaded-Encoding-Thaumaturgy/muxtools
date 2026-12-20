from collections.abc import Sequence
from dataclasses import dataclass
import math
import subprocess
import threading
from typing import Any

from ..muxing.muxfiles import AudioFile
from ..utils.log import debug, error
from ..utils.probe import TrackInfo

_MIN_LEVEL_DB = -96.0
_TRACK_LEVEL_DB = -104.0
_FLANK_INNER_HZ = 40.0
_FLANK_OUTER_HZ = 250.0
_TARGET_NYQUIST_MARGIN_HZ = 50.0
_NMS_RADIUS_HZ = 15.0
_MAX_CLEAN_PEAKS = 3
_MAX_GAP_S = 8.0
_MERGE_GAP_S = 25.0
_PAD_S = 1.0
_FREQ_GROUP_HZ = 6.0
_FULL_COVERAGE_RATIO = 0.85
_STATIC_EQ_CUT_DB = -24.0
_MIN_CUT_DB = 14.0
_MAX_CUT_DB = 45.0
_DYNEQ_DQ = 30.0
_DYNEQ_THR_MULT = 3.0


@dataclass(slots=True)
class DetectedSegment:
    frequency: float
    start: float
    end: float
    active_duration: float
    prominence: float = 20.0
    band_rms: float = 1e-3


@dataclass(slots=True)
class DetectedTone:
    frequency: float
    segments: list[DetectedSegment]
    active_duration: float
    total_duration: float
    prominence: float = 20.0
    band_rms: float = 1e-3


def detect_tones(
    file: AudioFile,
    track_info: TrackInfo,
    *,
    frequency_range: tuple[float, float] = (12000.0, 20000.0),
    target_frequencies: Sequence[float] | None = None,
    threshold: float = 15.0,
    min_duration: float = 10.0,
    bandwidth: float = 50.0,
    max_tones: int = 3,
    caller: Any = None,
) -> list[DetectedTone]:
    import numpy as np
    from numpy.lib.stride_tricks import sliding_window_view
    from .audioutils import get_pcm

    sr = track_info.raw_ffprobe.sample_rate or 48000
    ch = track_info.raw_ffprobe.channels or 2
    nyquist = sr / 2.0
    n_fft = 1 << max(12, round(math.log2(sr * 0.34)))
    dt = n_fft / sr
    bin_hz = sr / n_fft
    track_half = max(bandwidth * 0.5, 15.0) if target_frequencies is not None else max(15.0, min(30.0, bandwidth * 0.5))

    if target_frequencies is not None:
        targets = [float(f) for f in target_frequencies if 0.0 < f < nyquist - _TARGET_NYQUIST_MARGIN_HZ]
        if not targets:
            return []
        f_lo = max(bin_hz * 2.0, min(targets) - track_half - 20.0)
        f_hi = min(nyquist - _TARGET_NYQUIST_MARGIN_HZ, max(targets) + track_half + 20.0)
    else:
        targets = None
        f_lo = max(bin_hz * 2.0, frequency_range[0])
        f_hi = min(frequency_range[1], nyquist - _FLANK_OUTER_HZ)
    if f_lo >= f_hi:
        return []

    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    u_svf = np.tan(np.pi * np.minimum(freqs, nyquist * 0.999) / sr).astype(np.float32)
    i0 = int(np.searchsorted(freqs, max(0.0, f_lo - _FLANK_OUTER_HZ - 10.0), side="left"))
    i1 = int(np.searchsorted(freqs, min(nyquist, f_hi + _FLANK_OUTER_HZ + 10.0), side="right"))
    f_band = freqs[i0:i1]
    v0 = int(np.searchsorted(f_band, f_lo, side="left"))
    v1 = int(np.searchsorted(f_band, f_hi, side="right"))
    if v1 <= v0:
        return []
    f_v = f_band[v0:v1]

    excl = max(2, round(_FLANK_INNER_HZ / bin_hz))
    outer = max(excl + 4, round(_FLANK_OUTER_HZ / bin_hz))
    v_idx = np.arange(v0, v1)
    lo_idx = np.clip(v_idx[:, None] + np.linspace(-outer, -excl, 9, dtype=int)[None, :], 0, len(f_band) - 1)
    hi_idx = np.clip(v_idx[:, None] + np.linspace(excl, outer, 9, dtype=int)[None, :], 0, len(f_band) - 1)
    # Require full non-DC / non-Nyquist flank span before trusting that side's median.
    has_left = (i0 + v_idx - outer) >= 2
    has_right = (i0 + v_idx + outer) < len(freqs) - 1
    nms_r = max(2, round(_NMS_RADIUS_HZ / bin_hz))
    track_thresh = max(threshold - 3.0, 6.0)
    max_clean_peaks = max(_MAX_CLEAN_PEAKS, len(targets) if targets is not None else max_tones)

    win = np.hanning(n_fft).astype(np.float32)
    win_norm = float(win.sum()) * 0.5
    win_3d = win[None, :, None]

    proc = get_pcm(file, track_info, supports_pipe=True, pcm_codec="pcm_f32le", output_format="f32le", caller=caller)
    stderr_chunks: list[bytes] = []
    stderr_thread: threading.Thread | None = None
    if proc.stderr is not None:
        # Drain stderr concurrently so noisy FFmpeg decode logs cannot fill the pipe and deadlock stdout.
        stderr_pipe = proc.stderr
        stderr_thread = threading.Thread(target=lambda: stderr_chunks.append(stderr_pipe.read()), daemon=True)
        stderr_thread.start()

    frame_bytes = n_fft * ch * 4
    buf = b""
    total_frames = 0
    p_frames: list[Any] = []
    p_freqs: list[Any] = []
    p_proms: list[Any] = []
    p_levels: list[Any] = []
    p_brms: list[Any] = []
    clean_chunks: list[Any] = []
    read_completed = False

    try:
        assert proc.stdout is not None
        while data := proc.stdout.read(frame_bytes * 64):
            buf += data
            n = len(buf) // frame_bytes
            if n == 0:
                continue
            arr = np.frombuffer(buf[: n * frame_bytes], dtype=np.float32).reshape(n, n_fft, ch)
            buf = buf[n * frame_bytes :]

            # Max across channels preserves single-channel surround hums and avoids phase cancellation.
            spec_full = (np.max(np.abs(np.fft.rfft(arr * win_3d, axis=1)), axis=2) / win_norm).astype(np.float32)
            mag = spec_full[:, i0:i1]
            db = (20.0 * np.log10(np.maximum(mag, np.float32(1e-12)))).astype(np.float32)
            db_v = db[:, v0:v1]

            # Two-sided flank max rejects lossy codec brickwall cutoff cliffs; partition gives O(n) median of 9 samples.
            med_l = np.partition(db[:, lo_idx], 4, axis=2)[:, :, 4]
            med_r = np.partition(db[:, hi_idx], 4, axis=2)[:, :, 4]
            floor = np.where(has_left[None, :] & has_right[None, :], np.maximum(med_l, med_r), np.where(has_left[None, :], med_l, med_r))
            prom = np.where(db_v >= _TRACK_LEVEL_DB, db_v - floor, np.float32(0.0))

            padded = np.pad(prom, ((0, 0), (nms_r, nms_r)), mode="constant")
            local_max = sliding_window_view(padded, 2 * nms_r + 1, axis=1).max(axis=2)
            is_peak = (prom >= track_thresh) & (prom == local_max)
            # Break flat ties strictly on the left edge so adjacent equal bins do not double-count.
            is_peak[:, 1:] &= prom[:, 1:] > prom[:, :-1]

            clean_chunks.append(np.sum(is_peak & (prom >= threshold) & (db_v >= _MIN_LEVEL_DB), axis=1) <= max_clean_peaks)
            ti, ki = np.nonzero(is_peak)
            if len(ti):
                bi = v0 + ki
                y0 = db[ti, np.clip(bi - 1, 0, len(f_band) - 1)]
                y1 = db[ti, bi]
                y2 = db[ti, np.clip(bi + 1, 0, len(f_band) - 1)]
                denom = y0 - 2.0 * y1 + y2
                safe_denom = np.where(np.abs(denom) > 1e-9, denom, 1.0)
                delta = np.where(np.abs(denom) > 1e-9, np.clip(0.5 * (y0 - y2) / safe_denom, -0.5, 0.5), 0.0)
                # Exact Cytomic SVF bandpass RMS (including -6 dB/oct skirts) matching adynamicequalizer's detector.
                u0 = np.tan(np.pi * f_v[ki] / sr).astype(np.float32)
                ratio = u_svf[None, :] / u0[:, None]
                h2 = 1.0 / (1.0 + (_DYNEQ_DQ * (ratio - 1.0 / np.maximum(ratio, np.float32(1e-6)))) ** 2)
                spec_sq = spec_full[ti] * spec_full[ti]
                band_rms = np.sqrt(np.sum(spec_sq * h2, axis=1, dtype=np.float64) / 3.0)
                p_frames.append(ti + total_frames)
                p_freqs.append(f_v[ki] + delta * bin_hz)
                p_proms.append(prom[ti, ki])
                p_levels.append(db_v[ti, ki])
                p_brms.append(band_rms)
            total_frames += n
        read_completed = True
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        if not read_completed and proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if stderr_thread is not None:
            stderr_thread.join(timeout=2.0)
        if proc.stderr is not None:
            proc.stderr.close()

    stderr_out = b"".join(stderr_chunks).decode("utf-8", errors="ignore").strip()
    if read_completed and proc.returncode != 0:
        raise error(f"FFmpeg failed while analyzing audio for dehum!\n{stderr_out}", caller)
    if not p_frames:
        return []

    pf = np.concatenate(p_frames)
    pq = np.concatenate(p_freqs)
    pp = np.concatenate(p_proms)
    pl = np.concatenate(p_levels)
    pb = np.concatenate(p_brms)
    is_clean = np.concatenate(clean_chunks)
    total_dur = (total_frames * n_fft + len(buf) // (ch * 4)) / sr
    min_hits = max(2, int(min_duration / dt * 0.5))

    if targets is not None:
        candidate_modes = targets
    else:
        # Require >= _MIN_LEVEL_DB for blind discovery so sub--96 dBFS codec/dither noise never spawns new tones.
        clean_strong = (pp >= threshold) & (pl >= _MIN_LEVEL_DB) & is_clean[pf]
        if int(np.sum(clean_strong)) < min_hits:
            return []
        lo_int = int(math.floor(f_lo))
        n_hz = int(math.ceil(f_hi)) - lo_int + 1
        hist, _ = np.histogram(pq[clean_strong], bins=n_hz, range=(lo_int, lo_int + n_hz))
        kernel = np.bartlett(13)
        half = len(kernel) // 2
        smooth = np.convolve(hist, kernel, mode="full")[half : half + n_hz]
        sep_hz = max(int(round(bandwidth * 1.1)), 55)
        candidate_modes = []
        min_smooth = min_hits * 0.5
        for _ in range(max_tones * 2):
            idx = int(np.argmax(smooth))
            if smooth[idx] < min_smooth:
                break
            candidate_modes.append(float(lo_int + idx))
            smooth[max(0, idx - sep_hz) : min(n_hz, idx + sep_hz + 1)] = 0.0

    max_gap_frames = max(1, round(_MAX_GAP_S / dt))
    min_clean_ratio = 0.3 if targets is not None else 0.5
    tones: list[DetectedTone] = []

    for mode_hz in candidate_modes:
        in_win = np.abs(pq - mode_hz) <= track_half
        if not np.any(in_win):
            continue
        # Keep the strongest peak per frame inside this mode's tracking window.
        wf, wq, wp, wl, wb = pf[in_win], pq[in_win], pp[in_win], pl[in_win], pb[in_win]
        order = np.lexsort((-wp, wf))
        _, first_idx = np.unique(wf[order], return_index=True)
        sel = order[first_idx]
        wf, wq, wp, wl, wb = wf[sel], wq[sel], wp[sel], wl[sel], wb[sel]

        strong_mask = (wp >= threshold) & (wl >= (_TRACK_LEVEL_DB if targets is not None else _MIN_LEVEL_DB))
        n_strong = int(np.sum(strong_mask))
        if n_strong < min_hits or int(np.sum(strong_mask & is_clean[wf])) < n_strong * min_clean_ratio:
            continue

        # Split into runs on gaps > 3 frames, then bridge masking gaps between real runs (>= 3 frames) at matching frequency.
        raw_splits = np.flatnonzero(np.diff(wf) > 3) + 1
        runs = [r for r in np.split(np.arange(len(wf)), raw_splits) if len(r) >= 3]
        if not runs:
            continue
        merged_runs: list[Any] = [runs[0]]
        for run in runs[1:]:
            prev = merged_runs[-1]
            gap = int(wf[run[0]] - wf[prev[-1]])
            if gap <= max_gap_frames and abs(float(np.median(wq[prev])) - float(np.median(wq[run]))) <= _FREQ_GROUP_HZ:
                merged_runs[-1] = np.concatenate([prev, run])
            else:
                merged_runs.append(run)

        seg_min = min(min_duration, 5.0)
        segments: list[DetectedSegment] = []
        has_solid_anchor = False
        for run in merged_runs:
            strong_in_run = wp[run] >= threshold
            active_s = len(run) * dt
            span_s = (int(wf[run[-1]] - wf[run[0]]) + 1) * dt
            if span_s < seg_min or active_s < seg_min * 0.75 or active_s < span_s * 0.30 or int(np.sum(strong_in_run)) * dt < seg_min * 0.5:
                continue
            if active_s >= span_s * 0.45:
                has_solid_anchor = True
            strong_idx = run[strong_in_run]
            segments.append(
                DetectedSegment(
                    frequency=float(np.median(wq[strong_idx])),
                    start=max(0.0, float(wf[run[0]]) * dt - _PAD_S),
                    end=min(total_dur, float(wf[run[-1]] + 1) * dt + _PAD_S),
                    active_duration=active_s,
                    prominence=float(np.median(wp[strong_idx])),
                    band_rms=float(np.percentile(wb[strong_idx], 95)),
                )
            )

        if segments and has_solid_anchor and (total_active := sum(s.active_duration for s in segments)) >= min_duration:
            merged_segs = _merge_segments(segments)
            tone_freq = sum(s.frequency * s.active_duration for s in merged_segs) / total_active
            if any(abs(tone_freq - existing.frequency) <= _FREQ_GROUP_HZ for existing in tones):
                continue
            tone_prom = sum(s.prominence * s.active_duration for s in merged_segs) / total_active
            tone_brms = max(s.band_rms for s in merged_segs)
            tones.append(
                DetectedTone(
                    frequency=tone_freq,
                    segments=merged_segs,
                    active_duration=total_active,
                    total_duration=total_dur,
                    prominence=tone_prom,
                    band_rms=tone_brms,
                )
            )

    tones.sort(key=lambda t: t.active_duration, reverse=True)
    if targets is None:
        tones = tones[:max_tones]
    for tone in tones:
        seg_desc = ", ".join(f"{s.frequency:.1f}Hz [{s.start:.1f}-{s.end:.1f}s]" for s in tone.segments)
        debug(f"Detected tonal hum ~{tone.frequency:.1f} Hz ({tone.active_duration:.1f}s active): {seg_desc}", caller)
    return tones


def _group_by_freq(segments: Sequence[DetectedSegment]) -> list[list[DetectedSegment]]:
    groups: list[list[DetectedSegment]] = []
    for seg in sorted(segments, key=lambda s: s.start):
        for grp in groups:
            if abs(seg.frequency - grp[0].frequency) <= _FREQ_GROUP_HZ:
                grp.append(seg)
                break
        else:
            groups.append([seg])
    return groups


def _merge_segments(segments: Sequence[DetectedSegment]) -> list[DetectedSegment]:
    # Post-validation merge: bridge brief masked dips between already-verified same-frequency segments.
    merged: list[DetectedSegment] = []
    for grp in _group_by_freq(segments):
        buckets: list[list[DetectedSegment]] = [[grp[0]]]
        for seg in grp[1:]:
            if seg.start <= buckets[-1][-1].end + _MERGE_GAP_S:
                buckets[-1].append(seg)
            else:
                buckets.append([seg])
        for cur in buckets:
            total_active = sum(s.active_duration for s in cur)
            merged.append(
                DetectedSegment(
                    frequency=sum(s.frequency * s.active_duration for s in cur) / total_active,
                    start=min(s.start for s in cur),
                    end=max(s.end for s in cur),
                    active_duration=total_active,
                    prominence=sum(s.prominence * s.active_duration for s in cur) / total_active,
                    band_rms=max(s.band_rms for s in cur),
                )
            )
    merged.sort(key=lambda s: s.start)
    return merged


def _join_enable(terms: Sequence[str]) -> str:
    # Balanced binary tree avoids FFmpeg libavutil/eval.c's 100-deep left-associative '+' stack limit.
    nodes = list(terms)
    while len(nodes) > 1:
        nodes = [f"({nodes[i]}+{nodes[i + 1]})" if i + 1 < len(nodes) else nodes[i] for i in range(0, len(nodes), 2)]
    return nodes[0]


def _warped_width(freq: float, bandwidth: float, sample_rate: int) -> float:
    nyquist = sample_rate / 2.0
    bw = min(bandwidth, nyquist * 0.99)
    sin_w0 = math.sin(2.0 * math.pi * freq / sample_rate)
    w_ff = 2.0 * freq * math.tan(math.pi * bw / sample_rate) / sin_w0 if sin_w0 > 1e-6 else bw
    return max(0.01, min(w_ff, nyquist, 99999.0))


def _static_eq(freq: float, bandwidth: float, sample_rate: int) -> str | None:
    if not (0.0 < freq < sample_rate / 2.0):
        return None
    # equalizer width is half-gain (g/2 dB); 0.6x keeps the -3 dB skirt compact while catching mild flutter.
    w_ff = max(0.01, _warped_width(freq, bandwidth, sample_rate) * 0.6)
    return f"equalizer=f={freq:.2f}:t=h:w={w_ff:.2f}:g={_STATIC_EQ_CUT_DB:.2f}"


def _dynamic_eq(
    freq: float,
    bandwidth: float,
    sample_rate: int,
    prominence: float,
    band_rms: float,
    enable: str | None = None,
) -> str | None:
    if not (0.0 < freq < sample_rate / 2.0):
        return None
    # Wide detection band (dq=30) opens the gate on broadband transients; tight bell (tq) cuts only the hum.
    # adynamicequalizer range=R applies -2*R dB max attenuation (Cytomic SVF sqrt-gain convention).
    w_ff = _warped_width(freq, bandwidth, sample_rate) * 0.75
    tq = max(0.5, min(freq / w_ff, 1000.0))
    cut_db = max(_MIN_CUT_DB, min(_MAX_CUT_DB, prominence + 2.0))
    thr = max(1e-6, min(1.0, band_rms * _DYNEQ_THR_MULT))
    filt = (
        f"adynamicequalizer=dfrequency={freq:.2f}:dqfactor={_DYNEQ_DQ:g}:tfrequency={freq:.2f}:tqfactor={tq:.2f}"
        f":threshold={thr:.6f}:ratio=6:range={cut_db / 2.0:.2f}:mode=cutbelow:dftype=bandpass:tftype=bell"
        f":attack=5:release=60"
    )
    if enable:
        filt += f":enable='{enable}'"
    return filt


def build_dehum_filter(
    tones: Sequence[DetectedTone | float],
    *,
    bandwidth: float,
    sample_rate: int,
    adaptive: bool,
) -> str | None:
    filters: list[str] = []
    uses_enable = False

    for item in tones:
        if not isinstance(item, DetectedTone):
            if flt := _static_eq(float(item), bandwidth, sample_rate):
                filters.append(flt)
            continue
        if not adaptive:
            if flt := _dynamic_eq(item.frequency, bandwidth, sample_rate, item.prominence, item.band_rms):
                filters.append(flt)
            continue

        for grp in _group_by_freq(item.segments):
            total_act = sum(s.active_duration for s in grp)
            freq = sum(s.frequency * s.active_duration for s in grp) / total_act
            prom = sum(s.prominence * s.active_duration for s in grp) / total_act
            brms = max(s.band_rms for s in grp)
            merged: list[list[float]] = []
            for seg in grp:
                if merged and seg.start <= merged[-1][1] + _MERGE_GAP_S:
                    merged[-1][1] = max(merged[-1][1], seg.end)
                else:
                    merged.append([seg.start, seg.end])
            covered = sum(e - s for s, e in merged)
            if item.total_duration > 0 and covered >= item.total_duration * _FULL_COVERAGE_RATIO:
                if flt := _dynamic_eq(freq, bandwidth, sample_rate, prom, brms):
                    filters.append(flt)
            else:
                enable = _join_enable([f"between(t,{s:.2f},{e:.2f})" for s, e in merged])
                if flt := _dynamic_eq(freq, bandwidth, sample_rate, prom, brms, enable=enable):
                    filters.append(flt)
                    uses_enable = True

    if not filters:
        return None
    # Align FFmpeg frame PTS to 0-based raw PCM analysis timestamps when time-gating is active.
    if uses_enable:
        filters.insert(0, "asetpts=PTS-STARTPTS")
    return ",".join(filters)
