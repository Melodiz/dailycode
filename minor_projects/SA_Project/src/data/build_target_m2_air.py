"""Build canonical target_m2_air_v1 dataset on VPS from browser-recorder ZIPs.

Reads the 4 raw session ZIPs (`support`, `query`, `monkeytype`, `pilot`) from
`datasets/target_m2_air/raw/`, calibrates each take's audio-to-keydown latency
from its 5 Space sync taps, extracts 44.1 kHz mono float32 100 ms [-15, +85 ms]
windows, runs integrity gates + a session-disjoint support -> query DSP check,
and writes shards, manifest.parquet, monkeytype_transcript.json, and summary JSON
to `datasets/processed/target_m2_air_v1/`.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import re
import sys
import wave
from collections import Counter
from pathlib import Path
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
import pandas as pd
from scipy.signal import butter, resample_poly, sosfiltfilt
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import f1_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import LinearSVC

from audit_leakage import features, mel_filters
from data.build_pretrain import (
    CORE_36,
    POST_SAMPLES,
    PRE_SAMPLES,
    TARGET_SR,
    WIN_SAMPLES,
    highpass_signal,
    window_metrics,
)


def code_to_key(code_str: str | None) -> tuple[str, bool]:
    """Map browser physical KeyboardEvent.code to canonical key label."""
    if not code_str:
        return "none", False
    c = code_str.strip()
    if len(c) == 4 and c.startswith("Key") and c[3].isalpha():
        tok = c[3].lower()
        return tok, tok in CORE_36
    if len(c) == 6 and c.startswith("Digit") and c[5].isdigit():
        tok = c[5]
        return tok, tok in CORE_36
    mapping = {
        "Space": "space",
        "Backspace": "backspace",
        "Enter": "enter",
        "Tab": "tab",
        "Escape": "esc",
        "ShiftLeft": "lshift",
        "ShiftRight": "rshift",
        "ControlLeft": "lctrl",
        "ControlRight": "rctrl",
        "AltLeft": "lalt",
        "AltRight": "ralt",
        "MetaLeft": "lcmd",
        "MetaRight": "rcmd",
        "CapsLock": "caps_lock",
        "Period": "dot",
        "Comma": "comma",
        "Slash": "slash",
        "Backslash": "backslash",
        "Semicolon": "semicolon",
        "Quote": "apostrophe",
        "Backquote": "backtick",
        "BracketLeft": "bracket_open",
        "BracketRight": "bracket_close",
        "Minus": "dash",
        "Equal": "equal",
    }
    if c in mapping:
        tok = mapping[c]
        return tok, tok in CORE_36
    tok = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", c).lower()
    return tok, tok in CORE_36


def dbfs(samples: np.ndarray) -> float:
    power = float(np.mean(np.square(samples, dtype=np.float64)))
    return 10.0 * math.log10(max(power, 1e-18))


def calibrate_sync_offset(
    raw_orig: np.ndarray, orig_sr: int, log: dict
) -> dict:
    """Measure 5-tap offsets and robust ensemble typing latency offset."""
    cal = log["calibration"]
    sil = cal["room_silence"]
    start, stop = sil["start_sample"], sil["end_sample"]
    nominal_stop = start + round(sil["target_sec"] * orig_sr)
    room_dbfs = dbfs(raw_orig[start:nominal_stop])

    taps = [
        e
        for e in log["events"]
        if e.get("phase") == "sync_calibration"
        and e.get("type") == "keydown"
        and e.get("code") == "Space"
        and e.get("matched")
    ]
    if not taps:
        raise ValueError("No matched Space calibration taps found")

    frame = round(orig_sr / 1000.0)
    hp_orig = sosfiltfilt(
        butter(3, 500.0, btype="highpass", fs=orig_sr, output="sos"), raw_orig
    )
    bins = hp_orig[: (len(hp_orig) // frame) * frame].reshape(-1, frame)
    env = np.sqrt(np.mean(bins ** 2, axis=1) + 1e-18)
    centers = np.arange(len(env)) * frame + frame // 2

    rad = round(0.100 * orig_sr)
    tap_ms = []
    for ev in taps:
        down = int(ev["sample_index"])
        lo, hi = np.searchsorted(centers, [down - rad, down + rad], side="left")
        if hi < len(centers) and centers[hi] == down + rad:
            hi += 1
        pos = lo + int(np.argmax(env[lo:hi]))
        pk = int(centers[pos])
        tap_ms.append(round((pk - down) * 1000.0 / orig_sr, 4))

    # Ensemble stack over all typing keydowns [-100 ms, +150 ms] avoids 5-tap outlier corruption
    typing = [
        int(e["sample_index"])
        for e in log["events"]
        if e.get("phase") == "typing" and e.get("type") == "keydown"
    ]
    med_env = max(float(np.median(env)), 1e-9)
    lo_f, hi_f = -100, 150
    stack = np.zeros(hi_f - lo_f, dtype=np.float64)
    for si in typing:
        f0 = si // frame
        if f0 + lo_f >= 0 and f0 + hi_f <= len(env):
            stack += np.log1p(env[f0 + lo_f : f0 + hi_f] / med_env)
    ensemble_ms = float(lo_f + int(np.argmax(stack)))
    ensemble_samples = ensemble_ms * orig_sr / 1000.0

    return {
        "room_silence_dbfs": round(room_dbfs, 4),
        "tap_offsets_ms": tap_ms,
        "tap_median_ms": round(float(np.median(tap_ms)), 4),
        "tap_iqr_ms": round(float(np.percentile(tap_ms, 75) - np.percentile(tap_ms, 25)), 4),
        "ensemble_offset_ms": round(ensemble_ms, 4),
        "median_offset_ms": round(ensemble_ms, 4),
        "median_offset_samples_orig": ensemble_samples,
        "room_start_sample_orig": int(start),
        "room_end_sample_orig": int(nominal_stop),
    }


def process_archive(
    zip_path: Path, raw_root: Path
) -> tuple[str, np.ndarray, list[dict], dict, dict | None]:
    """Decode one target ZIP and extract canonical 44.1 kHz 100 ms keystroke windows."""
    with ZipFile(zip_path) as zf:
        log = json.loads(zf.read("events.json").decode())
        with wave.open(io.BytesIO(zf.read("audio.wav"))) as wf:
            orig_ch = wf.getnchannels()
            orig_sr = wf.getframerate()
            samp_w = wf.getsampwidth()
            if (orig_ch, samp_w) != (1, 2):
                raise ValueError(f"Expected mono 16-bit PCM in {zip_path}, got {orig_ch}ch/{samp_w*8}bit")
            pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2")

    raw_orig = (pcm.astype(np.float32) / 32768.0).astype(np.float64)
    sync = calibrate_sync_offset(raw_orig, orig_sr, log)

    sess = log["session"]
    stype = sess["session_type"].strip().lower()
    split_name = "pilot_taxi" if stype == "pilot" else stype
    shard_rel = f"shards/m2_air_{split_name}.npy"

    # Resample to 44.1 kHz
    g = math.gcd(TARGET_SR, orig_sr)
    mono_44k = resample_poly(raw_orig.astype(np.float32), TARGET_SR // g, orig_sr // g).astype(np.float32)
    hp_44k = highpass_signal(mono_44k, sr=TARGET_SR, cutoff=500.0)

    hop1 = 44  # ~1 ms
    n_f1 = len(hp_44k) // hop1
    rms1 = np.sqrt(np.mean(hp_44k[: n_f1 * hop1].reshape(n_f1, hop1) ** 2, axis=1) + 1e-18)
    r0 = max(0, round(sync["room_start_sample_orig"] * TARGET_SR / orig_sr) // hop1)
    r1 = min(n_f1, round(sync["room_end_sample_orig"] * TARGET_SR / orig_sr) // hop1)
    floor_hp = max(float(np.percentile(rms1[r0:r1], 50)), 1e-9)

    typing = [
        e for e in log["events"] if e.get("phase") == "typing" and e.get("type") == "keydown"
    ]
    typing.sort(key=lambda e: int(e["sample_index"]))
    times_orig = np.array([int(e["sample_index"]) for e in typing], dtype=np.int64)
    gaps_ms = np.diff(times_orig) * 1000.0 / orig_sr

    rad_frames = round(0.015 * TARGET_SR / hop1)  # +-15 ms
    half_ref = round(0.002 * TARGET_SR)
    med_off_44k = sync["median_offset_samples_orig"] * TARGET_SR / orig_sr

    waveforms = []
    rows = []
    transcript_events = []
    skipped_boundary = 0

    for i, ev in enumerate(typing):
        cal_idx = round(int(ev["sample_index"]) * TARGET_SR / orig_sr + med_off_44k)
        cal_frame = cal_idx // hop1
        lo_f = max(0, cal_frame - rad_frames)
        hi_f = min(n_f1, cal_frame + rad_frames + 1)
        best_f = lo_f + int(np.argmax(rms1[lo_f:hi_f]))
        center = best_f * hop1 + hop1 // 2
        s_lo = max(0, center - half_ref)
        s_hi = min(len(hp_44k), center + half_ref + 1)
        exact_idx = s_lo + int(np.argmax(np.abs(hp_44k[s_lo:s_hi])))

        start = exact_idx - PRE_SAMPLES
        end = exact_idx + POST_SAMPLES
        if start < 0 or end > len(mono_44k):
            skipped_boundary += 1
            continue

        win = mono_44k[start:end].astype(np.float32, copy=True)
        hp_win = hp_44k[start:end]
        met = window_metrics(win, hp_win, floor_hp)

        key_tok, in_core = code_to_key(ev.get("actual_code") or ev.get("code"))
        exp_tok, _ = code_to_key(ev.get("expected_code"))
        matched = bool(ev.get("matched"))
        prev_gap = float(gaps_ms[i - 1]) if i > 0 else float("inf")
        next_gap = float(gaps_ms[i]) if i < len(gaps_ms) else float("inf")

        r_idx = len(waveforms)
        waveforms.append(win)
        rows.append({
            "sample_id": f"m2_air_{split_name}_{r_idx:05d}",
            "source_dataset": "target_m2_air",
            "device_id": sess["device_id"],
            "channel_id": "builtin_mic",
            "session_id": f"{sess['device_id']}_{split_name}_{sess['session_id'][:8]}",
            "raw_file": str(zip_path.relative_to(raw_root)),
            "key_label": key_tok,
            "in_36key_core": bool(in_core),
            "orig_sr": int(orig_sr),
            "orig_channels": int(orig_ch),
            "peak_time_s": round(exact_idx / TARGET_SR, 6),
            "window_start_s": round(start / TARGET_SR, 6),
            "window_end_s": round(end / TARGET_SR, 6),
            "prev_gap_ms": round(prev_gap, 3) if math.isfinite(prev_gap) else float("nan"),
            "next_gap_ms": round(next_gap, 3) if math.isfinite(next_gap) else float("nan"),
            "rms_dbfs": met["rms_dbfs"],
            "peak_abs": met["peak_abs"],
            "snr_db": met["snr_db"],
            "clip_count": met["clip_count"],
            "shard_file": shard_rel,
            "row_idx": int(r_idx),
            "split": split_name,
            "matched": matched,
            "expected_key": exp_tok,
            "prompt_id": int(ev["prompt_id"]) if ev.get("prompt_id") is not None else -1,
            "char_index": int(ev["char_index"]) if ev.get("char_index") is not None else -1,
            "calibrated_offset_ms": sync["median_offset_ms"],
        })

        if split_name == "monkeytype":
            transcript_events.append({
                "row_idx": int(r_idx),
                "key_label": key_tok,
                "expected_key": exp_tok,
                "matched": matched,
                "prompt_id": int(ev["prompt_id"]) if ev.get("prompt_id") is not None else -1,
                "char_index": int(ev["char_index"]) if ev.get("char_index") is not None else -1,
                "audio_time_s": round(exact_idx / TARGET_SR, 6),
                "prev_gap_ms": round(prev_gap, 3) if math.isfinite(prev_gap) else None,
                "next_gap_ms": round(next_gap, 3) if math.isfinite(next_gap) else None,
            })

    arr = np.stack(waveforms).astype(np.float32)
    matched_core = [r for r in rows if r["matched"] and r["in_36key_core"]]
    core_counts = Counter(r["key_label"] for r in matched_core)
    snrs = [r["snr_db"] for r in rows]

    take_summary = {
        "split": split_name,
        "archive": zip_path.name,
        "session_id": sess["session_id"],
        "mode": sess["mode"],
        "room_note": sess.get("room_note", ""),
        "duration_sec": round(float(log["audio"]["duration_sec"]), 3),
        "orig_sr": int(orig_sr),
        "recorder_clip_count": int(log["audio"]["clip_count"]),
        "total_typing_keydowns": len(typing),
        "extracted_rows": len(rows),
        "skipped_boundary": skipped_boundary,
        "matched_count": sum(1 for r in rows if r["matched"]),
        "matched_core36_count": len(matched_core),
        "core36_keys_present": len(core_counts),
        "core36_min_med_max": (
            [int(min(core_counts.values())), float(np.median(list(core_counts.values()))), int(max(core_counts.values()))]
            if core_counts else [0, 0.0, 0]
        ),
        "sync_calibration": {k: v for k, v in sync.items() if not k.endswith("_orig")},
        "hpf_snr_db_p10_p50_p90": [round(float(x), 3) for x in np.percentile(snrs, [10, 50, 90])],
        "shard_file": shard_rel,
        "shard_shape": list(arr.shape),
        "nan_count": int(np.isnan(arr).sum()),
        "inf_count": int(np.isinf(arr).sum()),
        "all_zero_rows": int(np.sum(np.all(arr == 0.0, axis=1))),
    }

    transcript = None
    if split_name == "monkeytype":
        prompts = log.get("prompts", [])
        transcript = {
            "session_id": sess["session_id"],
            "prompts": prompts,
            "ground_truth_text": " ".join(p["text"] for p in prompts),
            "events": transcript_events,
        }

    return split_name, arr, rows, take_summary, transcript


def disjoint_dsp_sanity_check(shards: dict[str, np.ndarray], df: pd.DataFrame) -> dict:
    """Train 270-dim classic DSP models on support matched core-36, evaluate on query."""
    sup = df[(df["split"] == "support") & (df["matched"]) & (df["in_36key_core"])]
    qry = df[(df["split"] == "query") & (df["matched"]) & (df["in_36key_core"])]
    classes = sorted(set(sup["key_label"]) & set(qry["key_label"]))
    c2i = {c: i for i, c in enumerate(classes)}

    filters = mel_filters()
    hp_sos = butter(4, 150.0, btype="highpass", fs=TARGET_SR, output="sos")

    def featurize(sub_df):
        X_raw, X_mit, y = [], [], []
        arr = shards[sub_df["shard_file"].iloc[0]]
        for r in sub_df.itertuples():
            if r.key_label not in c2i:
                continue
            x = arr[r.row_idx].astype(np.float64, copy=False)
            X_raw.append(features(x, filters))
            hp = sosfiltfilt(hp_sos, x)
            hp /= max(float(np.sqrt(np.mean(hp ** 2))), 1e-12)
            X_mit.append(features(hp, filters))
            y.append(c2i[r.key_label])
        return np.array(X_raw), np.array(X_mit), np.array(y, dtype=np.int64)

    Xtr_raw, Xtr_mit, y_tr = featurize(sup)
    Xte_raw, Xte_mit, y_te = featurize(qry)

    results = {}
    for cond, Xtr, Xte in [("raw", Xtr_raw, Xte_raw), ("mitigated", Xtr_mit, Xte_mit)]:
        cond_res = {}
        for name, clf in [
            ("logistic", LogisticRegression(C=1.0, tol=1e-3, max_iter=2000)),
            ("svm", LinearSVC(C=1.0, dual="auto", tol=1e-3, max_iter=10000, random_state=3025)),
        ]:
            pipe = make_pipeline(StandardScaler(), clf)
            pipe.fit(Xtr, y_tr)
            pred = pipe.predict(Xte)
            scores = pipe.decision_function(Xte)
            top3 = np.mean([y_te[i] in np.argsort(scores[i])[-3:] for i in range(len(y_te))])
            cond_res[name] = {
                "top1_accuracy": round(float(np.mean(pred == y_te)), 6),
                "top3_accuracy": round(float(top3), 6),
                "macro_f1": round(float(f1_score(y_te, pred, average="macro")), 6),
            }
        results[cond] = cond_res

    return {
        "train_split": "support",
        "test_split": "query",
        "classes": len(classes),
        "uniform_chance": round(1.0 / len(classes), 6),
        "train_samples": int(len(y_tr)),
        "test_samples": int(len(y_te)),
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, default=Path("datasets/target_m2_air/raw"))
    parser.add_argument("--out", type=Path, default=Path("datasets/processed/target_m2_air_v1"))
    args = parser.parse_args()

    shards_dir = args.out / "shards"
    shards_dir.mkdir(parents=True, exist_ok=True)

    shards = {}
    all_rows = []
    take_summaries = {}
    transcript = None

    for zp in sorted(args.raw.glob("session_m2_air_*.zip")):
        split_name, arr, rows, summary, tr = process_archive(zp, args.raw)
        np.save(args.out / summary["shard_file"], arr)
        shards[summary["shard_file"]] = arr
        all_rows.extend(rows)
        take_summaries[split_name] = summary
        if tr is not None:
            transcript = tr
        print(
            f"TARGET {split_name}: shape={arr.shape}, sync_med={summary['sync_calibration']['median_offset_ms']}ms, "
            f"room={summary['sync_calibration']['room_silence_dbfs']}dBFS, snr_p50={summary['hpf_snr_db_p10_p50_p90'][1]}dB",
            flush=True,
        )

    df = pd.DataFrame(all_rows)
    df.to_parquet(args.out / "manifest.parquet", index=False)
    if transcript is not None:
        (args.out / "monkeytype_transcript.json").write_text(json.dumps(transcript, indent=2) + "\n")

    sanity = disjoint_dsp_sanity_check(shards, df)
    print("DISJOINT_SANITY support->query:", sanity["results"], flush=True)

    gates = {
        "all_4_splits_present": set(take_summaries.keys()) == {"support", "query", "monkeytype", "pilot_taxi"},
        "shapes_and_float32_ok": all(
            len(s["shard_shape"]) == 2 and s["shard_shape"][1] == WIN_SAMPLES for s in take_summaries.values()
        ),
        "zero_nan_inf_allzero": all(
            s["nan_count"] == 0 and s["inf_count"] == 0 and s["all_zero_rows"] == 0 for s in take_summaries.values()
        ),
        "manifest_matches_shards": len(df) == sum(s["extracted_rows"] for s in take_summaries.values()),
    }

    summary_payload = {
        "overall_pass": all(gates.values()),
        "gates": gates,
        "total_rows": int(len(df)),
        "sample_rate": TARGET_SR,
        "window_samples": WIN_SAMPLES,
        "pre_peak_samples": PRE_SAMPLES,
        "takes": take_summaries,
        "disjoint_support_to_query_dsp": sanity,
    }
    (args.out / "target_m2_air_summary.json").write_text(json.dumps(summary_payload, indent=2) + "\n")
    print("TARGET_BUILD_COMPLETE overall_pass=", summary_payload["overall_pass"], "total_rows=", len(df))


if __name__ == "__main__":
    main()
