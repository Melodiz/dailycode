"""Audit recording quality from a browser-recorder ZIP without extracting its contents.

Requires Python 3, NumPy and SciPy. Produces aggregate statistics and calibration
tap timing. No typing snippets, key identities or prompt text are exported.
"""

import argparse
import hashlib
import io
import json
import wave
from pathlib import Path
from zipfile import ZipFile

import numpy as np
from scipy.signal import butter, sosfiltfilt


def dbfs(samples):
    power = np.mean(np.square(samples, dtype=np.float64))
    if power <= 0:
        raise ValueError("Zero-power window has undefined RMS level in dBFS")
    return 10 * np.log10(power)


def rounded(value):
    return round(float(value), 6)


def distribution(values):
    if not len(values):
        return {"count": 0, "p10": None, "median": None, "p90": None}
    quantiles = np.percentile(values, [10, 50, 90])
    return {"count": len(values), **dict(zip(("p10", "median", "p90"), map(rounded, quantiles)))}


def nearest_peak(centers, envelope, center, radius):
    lo, hi = np.searchsorted(centers, [center - radius, center + radius], side="left")
    if hi < len(centers) and centers[hi] == center + radius:
        hi += 1
    if lo == hi:
        raise ValueError("No acoustic frame in search interval")
    pos = lo + int(np.argmax(envelope[lo:hi]))
    return int(centers[pos]), envelope[pos]


def counts_by_gap(values, prev_gap, keep):
    known = np.isfinite(prev_gap)
    return {name: distribution(values[keep & mask]) for name, mask in (
        ("overall", np.ones(len(values), dtype=bool)),
        ("prev_gap_ge_150_ms", prev_gap >= 150),
        ("prev_gap_lt_150_ms", prev_gap < 150),
        ("prev_gap_unknown", ~known),
    )}


def fraction(mask):
    return {"count": int(mask.sum()), "percent": rounded(100 * np.mean(mask))}


def analyze(path):
    with ZipFile(path) as archive:
        log = json.loads(archive.read("events.json"))
        with wave.open(io.BytesIO(archive.read("audio.wav"))) as audio:
            if (audio.getnchannels(), audio.getsampwidth()) != (1, 2):
                raise ValueError("Expected mono 16-bit recorder PCM")
            rate = audio.getframerate()
            pcm = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2")
    if (rate, len(pcm)) != (log["audio"]["sample_rate"], log["audio"]["total_samples"]):
        raise ValueError("Recorder metadata and decoded WAV disagree")
    raw = pcm.astype(np.float64) / 32768
    cal = log["calibration"]
    silence = cal["room_silence"]
    start, stop = silence["start_sample"], silence["end_sample"]
    nominal_stop = start + round(silence["target_sec"] * rate)
    if not 0 <= start < nominal_stop <= stop <= len(raw):
        raise ValueError("Logged baseline does not contain the target silence duration")
    floor = dbfs(raw[start:nominal_stop])

    taps = [e for e in log["events"] if e["phase"] == "sync_calibration" and
            e["type"] == "keydown" and e["code"] == "Space" and e["matched"]]
    if len(taps) != cal["sync_taps_completed"] or len(taps) != cal["sync_taps_target"] or not taps:
        raise ValueError("Missing or incomplete sync calibration")
    frame = round(rate / 1000)
    filtered = sosfiltfilt(butter(3, 500, btype="highpass", fs=rate, output="sos"), raw)
    bins = filtered[:len(filtered) // frame * frame].reshape(-1, frame)
    envelope = np.sqrt(np.einsum("ij,ij->i", bins, bins) / frame)
    centers = np.arange(len(envelope)) * frame + frame // 2
    floor_env = np.percentile(envelope[(centers >= start + frame // 2) &
                                       (centers <= nominal_stop - frame / 2)], 99)
    rows, offsets = [], []
    for event in taps:
        down = event["sample_index"]
        peak, amplitude = nearest_peak(centers, envelope, down, rate * 0.100)
        offsets.append(peak - down)
        rows.append({"keydown_sample": down, "peak_sample": peak, "offset_ms": rounded((peak - down) * 1000 / rate),
                     "peak_vs_room_p99_db": rounded(20 * np.log10(amplitude / floor_env))})
    offset_ms = np.array(offsets) * 1000 / rate
    sync = {"taps": rows, "mean_ms": rounded(np.mean(offset_ms)), "median_ms": rounded(np.median(offset_ms)),
            "iqr_ms": rounded(np.diff(np.percentile(offset_ms, [25, 75])).item()), "std_population_ms": rounded(np.std(offset_ms))}

    typing = [e for e in log["events"] if e["phase"] == "typing" and e["type"] == "keydown"]
    times = np.array([e["sample_index"] for e in typing])
    if not len(times) or np.any(np.diff(times) < 0):
        raise ValueError("Missing or unordered typing events")
    matched = np.array([e["matched"] for e in typing], dtype=bool)
    if not matched.any():
        raise ValueError("No matched typing events")
    prev_gap = np.array([e["prev_keydown_gap_ms"] for e in typing], dtype=float)
    before, after = round(rate * 0.015), round(rate * 0.085)
    # Accumulate QA scalars only. Raw typing audio stays in the archive.
    window_starts, levels, peaks = [], [], []
    median_offset = np.median(offsets)
    for t in times:
        peak, amplitude = nearest_peak(centers, envelope, t + median_offset, rate * 0.015)
        if peak - before < 0 or peak + after > len(raw):
            raise ValueError("Incomplete typing window at recording boundary")
        window_starts.append(peak - before)
        levels.append(dbfs(raw[peak - before:peak + after]))
        peaks.append(amplitude)
    windows = np.array(window_starts)
    levels = np.array(levels)
    gaps = np.diff(times) * 1000 / rate
    prev = np.r_[np.inf, gaps][matched]
    following = np.r_[gaps, np.inf][matched]
    overlap = {}
    for limit in (50, 80, 100, 150):
        p, n = prev < limit, following < limit
        overlap[str(limit)] = {k: fraction(m) for k, m in (
            ("previous", p), ("next", n), ("either", p | n), ("both", p & n))}
    # Two windows of fixed length intersect when their centers are closer than their length.
    actual_overlap = np.zeros(len(windows), dtype=bool)
    order = np.argsort(windows)
    intersect = np.diff(windows[order]) < before + after
    actual_overlap[order[:-1][intersect]] = True
    actual_overlap[order[1:][intersect]] = True

    # encodeBlock rounds float amplitudes on asymmetric positive and negative scales.
    # The recorder count resolves the ambiguous codes if all or none crossed the threshold.
    neg_edge = round(-0.99 * 32768)
    pos_edge = round(0.99 * 32767)
    definite = (pcm < neg_edge) | (pcm > pos_edge)
    boundary = (pcm == neg_edge) | (pcm == pos_edge)
    uncertain = int(boundary.sum())
    included = int(log["audio"]["clip_count"] - definite.sum())
    if included == 0:
        near = np.flatnonzero(definite)
    elif included == uncertain:
        near = np.flatnonzero(definite | boundary)
    else:
        raise ValueError("Exported PCM and recorder count cannot uniquely locate all near-rail samples")
    runs = np.split(near, np.flatnonzero(np.diff(near) > 1) + 1) if near.size else []
    bursts = np.split(near, np.flatnonzero(np.diff(near) > rate * 0.020) + 1) if near.size else []
    hits = np.zeros(len(windows), dtype=bool)
    covered = np.zeros(len(near), dtype=bool)
    for i, lo in enumerate(windows):
        which = (near >= lo) & (near < lo + before + after)
        hits[i] = which.any()
        covered |= which
    phase_start = min(e["sample_index"] for e in log["events"] if e["phase"] == "typing")
    last_cal = max(e["sample_index"] for e in log["events"] if e["phase"] == "sync_calibration")
    clip = {"recorder_count": log["audio"]["clip_count"], "pcm_near_rail_count": len(near),
            "boundary_code_samples": uncertain, "boundary_samples_counted_by_recorder": included, "pcm_full_rail_count": int(np.sum((pcm == -32768) | (pcm == 32767))),
            "in_logged_room_silence": int(np.sum((near >= start) & (near < stop))),
            "through_last_calibration_event": int(np.sum(near <= last_cal)),
            "between_calibration_and_first_typing_event": int(np.sum((near > last_cal) & (near < phase_start))),
            "from_first_typing_event": int(np.sum(near >= phase_start)),
            "max_consecutive_samples": max(map(len, runs), default=0),
            "distinct_typing_windows": int(hits.sum()), "distinct_matched_windows": int((hits & matched).sum()),
            "in_any_typing_window": int(covered.sum()), "outside_typing_windows": int((~covered).sum()),
            "bursts": [{"first_s": rounded(b[0] / rate), "last_s": rounded(b[-1] / rate), "samples": len(b)} for b in bursts]}

    all_events = np.ones(len(times), dtype=bool)
    return {"archive_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "sample_rate_hz": rate,
            "duration_s": rounded(len(raw) / rate), "window_ms": [-15, 85], "hp_filter_order": 3,
            "hp_cutoff_hz": 500, "rms_frame_samples": frame, "rms_frame_ms": rounded(frame * 1000 / rate),
            "sync_search_radius_ms": 100, "typing_search_radius_ms": 15, "n_pilot_sessions": 1,
            "gap_group_threshold_ms": 150, "room_peak_percentile": 99, "clip_fraction_fs": 0.99,
            "clip_burst_spacing_ms": 20, "summary_percentiles": [10, 50, 90],
            "sync": sync, "baseline": {"start_sample": start, "target_end_sample": nominal_stop, "logged_end_sample": stop,
            "target_duration_s": rounded((nominal_stop - start) / rate), "target_rms_dbfs": rounded(floor),
            "logged_duration_s": rounded((stop - start) / rate), "logged_rms_dbfs": rounded(dbfs(raw[start:stop]))},
            "typing": {"count": len(typing), "matched_count": int(matched.sum()),
                       "peak_at_or_below_room_p99_count": int(np.sum(np.asarray(peaks) <= floor_env)),
                       "window_rms_dbfs": distribution(levels), "snr_db": counts_by_gap(levels - floor, prev_gap, all_events),
                       "matched_snr_db": counts_by_gap(levels - floor, prev_gap, matched)},
            "clipping": clip, "matched_keydown_overlap": overlap,
            "matched_windows_intersect_another": fraction(actual_overlap[matched]),
            "nominal_neighbor_onset_inside_asymmetric_window": fraction((prev <= 15) | (following < 85))}


def report(result):
    sync = result["sync"]
    baseline = result["baseline"]
    typing = result["typing"]
    clip = result["clipping"]
    tap_lines = [f"| {tap['keydown_sample']} | {tap['peak_sample']} | {tap['offset_ms']:+} | {tap['peak_vs_room_p99_db']} |"
                 for tap in sync["taps"]]
    snr_lines = []
    for group, label in [("snr_db", "All"), ("matched_snr_db", "Matched")]:
        for key, name in [("overall", "any"), ("prev_gap_ge_150_ms", "≥150 ms"), ("prev_gap_lt_150_ms", "<150 ms")]:
            row = typing[group][key]
            snr_lines.append(f"| {label} | {name} | {row['count']} | {row['p10']} | {row['median']} | {row['p90']} |")
    near_lines = []
    for limit, row in result["matched_keydown_overlap"].items():
        near_lines.append("| " + " | ".join([limit] + [f"{row[k]['count']} ({row[k]['percent']}%)"
                          for k in ("previous", "next", "either", "both")]) + " |")
    burst_lines = [f"| {b['first_s']} | {b['last_s']} | {b['samples']} |" for b in clip["bursts"]]
    intersects = result["matched_windows_intersect_another"]
    nominal_inside = result["nominal_neighbor_onset_inside_asymmetric_window"]
    rms = typing["window_rms_dbfs"]
    caveat = ("Reduce input gain where adjustable and repeat a short take to check the loudest impacts."
              if clip["pcm_full_rail_count"] else "The WAV has headroom at both PCM rails.")
    return "\n".join([
        "# Pilot recording audit", "",
        f"One {result['duration_s']} s pilot at {result['sample_rate_hz']} Hz. The WAV and event log were read directly from the recorder archive. [Measurements](artifacts/pilot_audit.json) · [Audit script](../src/audit_pilot.py)", "",
        "## Calibration", "",
        "Each accepted Space keydown was compared with the center of the strongest acoustic transient frame within ±100 ms of its logged sample. A zero-phase third-order 500 Hz Butterworth high-pass isolates the tap from low-frequency background. Non-overlapping 1 ms RMS frames start at sample zero. Peak levels are relative to the 99th percentile of the filtered silence frames. The offset measures peak timing, so its precision is limited by the frame width.", "",
        "| Keydown sample | Acoustic peak sample | Peak − keydown (ms) | Peak above room p99 (dB) |",
        "| ---: | ---: | ---: | ---: |", *tap_lines, "",
        f"Median **{sync['median_ms']:+} ms**, mean {sync['mean_ms']:+} ms, IQR {sync['iqr_ms']} ms, population SD {sync['std_population_ms']} ms.", "",
        "## Unfiltered levels", "",
        f"The exact {baseline['target_duration_s']} s room reference, samples [{baseline['start_sample']}, {baseline['target_end_sample']}), measured **{baseline['target_rms_dbfs']} dBFS**. The complete recorder interval ends at sample {baseline['logged_end_sample']} ({baseline['logged_duration_s']} s) and measured {baseline['logged_rms_dbfs']} dBFS.", "",
        "For typing, the audit selects the strongest transient frame within ±15 ms of the calibrated time for each logged keydown. It measures broadband RMS on the original PCM from 15 ms before that peak to 85 ms after it, excluding the right endpoint. The SNR column statistics express window RMS minus the nominal room RMS, both in dBFS. They include background during typing. Percentiles use linear interpolation. The gap split uses the recorder’s prev_keydown_gap_ms field.", "",
        f"All typing windows measured {rms['p10']} / {rms['median']} / {rms['p90']} dBFS at p10 / median / p90. In {typing['peak_at_or_below_room_p99_count']} windows the selected high-pass peak was at or below the room p99. Those windows remain in the distribution.", "",
        "| Keydowns | Previous gap | Windows | SNR p10 (dB) | Median (dB) | p90 (dB) |", "| --- | --- | ---: | ---: | ---: | ---: |",
        *snr_lines, "",
        "## Clipping", "",
        f"The recorder counted {clip['recorder_count']} samples at |amplitude| ≥ 0.99. The PCM contains {clip['pcm_full_rail_count']} full-rail samples. Quantization placed {clip['boundary_code_samples']} sample(s) on a threshold-ambiguous code. The recorder total resolves how many crossed the threshold ({clip['boundary_samples_counted_by_recorder']}). The longest consecutive near-rail run was {clip['max_consecutive_samples']} samples.", "",
        f"Through the last calibration event there were {clip['through_last_calibration_event']} near-rail samples, including {clip['in_logged_room_silence']} in room silence. There were {clip['between_calibration_and_first_typing_event']} in the transition and {clip['from_first_typing_event']} from the first typing event onward. The samples below are grouped whenever successive near-rail samples are ≤20 ms apart.", "",
        "| First sample time (s) | Last sample time (s) | Near-rail samples |", "| ---: | ---: | ---: |", *burst_lines, "",
        f"Of these samples, {clip['in_any_typing_window']} occur inside {clip['distinct_typing_windows']} distinct typing windows ({clip['distinct_matched_windows']} prompt-matched). The remaining {clip['outside_typing_windows']} fall outside all typing windows. Window membership establishes temporal association only.", "",
        "## Overlap and capture decision", "",
        f"Each of the {typing['matched_count']} prompt-matched typing keydowns is checked against all {typing['count']} typing keydowns, including mismatches. The distances below use the sample clock and strict less-than thresholds. Missing neighbors count as outside. The recorder’s clean-gap metric also considers releases and answers a different question.", "",
        "| Threshold (ms) | Previous | Next | Either side | Both sides |", "| ---: | ---: | ---: | ---: | ---: |",
        *near_lines, "",
        f"With a common latency offset, a neighboring keydown would place another onset inside the asymmetric window for {nominal_inside['count']} centers ({nominal_inside['percent']}%). Using the measured peak locations, {intersects['count']} matched windows ({intersects['percent']}%) actually share samples with another typing window. Releases and resonant tails can add energy even when the windows are disjoint.", "",
        f"**Recorder verdict.** The Air pilot supports keeping the recorder code and the Space-tap procedure. Address gain and pacing before full capture. {caveat} For isolated measurements, ask the participant to leave a short pause on both sides of each press. Natural-paced takes should retain their observed overlap rates. Repeat calibration on each laptop before full capture. This pilot alone establishes timing only for the measured take.", "",
        "Codex wrote and ran the audit. Human listening and hardware verification are pending.", "",
    ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--json", type=Path, default=Path("research/artifacts/pilot_audit.json"))
    parser.add_argument("--report", type=Path, default=Path("research/pilot-audit.md"))
    args = parser.parse_args()
    result = analyze(args.archive)
    for path, content in [(args.json, json.dumps(result, indent=2, allow_nan=False) + "\n"),
                          (args.report, report(result))]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


if __name__ == "__main__":
    main()
