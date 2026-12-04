"""Independent validation gate for pretrain_v1 shards, manifest, and source reconciliation."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.signal import butter, sosfiltfilt


TARGET_SR = 44100
WIN_SAMPLES = 4410


def window_md5(win: np.ndarray) -> str:
    q = np.rint(win * 32768.0).clip(-32768, 32767).astype("<i2")
    return hashlib.md5(q.tobytes()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--processed", type=Path, default=Path("datasets/processed/pretrain_v1"))
    parser.add_argument("--out", type=Path, default=Path("datasets/processed/pretrain_v1/pretrain_validation.json"))
    args = parser.parse_args()

    df = pd.read_parquet(args.processed / "manifest.parquet")
    sync_audit = json.loads((args.processed / "skaid_sync_audit.json").read_text())

    required_cols = [
        "sample_id", "source_dataset", "device_id", "channel_id", "session_id",
        "raw_file", "key_label", "in_36key_core", "orig_sr", "orig_channels",
        "peak_time_s", "window_start_s", "window_end_s", "prev_gap_ms",
        "next_gap_ms", "rms_dbfs", "peak_abs", "snr_db", "clip_count",
        "shard_file", "row_idx",
    ]
    missing_cols = [c for c in required_cols if c not in df.columns]

    # 1. Shard integrity: shape, dtype, finiteness, all-zero, row_idx consistency, duplicate hashes
    shard_stats = {}
    shards = {}
    for sf_name in sorted(df["shard_file"].unique()):
        arr = np.load(args.processed / sf_name)
        shards[sf_name] = arr
        shard_stats[sf_name] = {
            "shape": list(arr.shape),
            "dtype": str(arr.dtype),
            "nan_count": int(np.isnan(arr).sum()),
            "inf_count": int(np.isinf(arr).sum()),
            "all_zero_rows": int(np.sum(np.all(arr == 0.0, axis=1))),
        }

    # Row-level checks
    seen_hashes = {}
    duplicate_pairs = 0
    row_mismatch = 0
    sos = butter(3, 500.0, btype="highpass", fs=TARGET_SR, output="sos")
    peak_ms_by_row = np.zeros(len(df), dtype=np.float64)
    rms_peak_ms_by_row = np.zeros(len(df), dtype=np.float64)

    for sf_name, grp in df.groupby("shard_file"):
        arr = shards[sf_name]
        # Verify row_idx matches 0..len(arr)-1
        if list(grp["row_idx"]) != list(range(len(arr))) or len(grp) != len(arr):
            row_mismatch += 1
        # Batch high-pass across rows for peak position check
        hp = sosfiltfilt(sos, arr, axis=1)
        pk_idx = np.argmax(np.abs(hp), axis=1)
        peak_ms_by_row[grp.index.to_numpy()] = pk_idx * 1000.0 / TARGET_SR
        n_f = arr.shape[1] // 44
        rms1 = np.sqrt(np.mean(hp[:, : n_f * 44].reshape(len(arr), n_f, 44) ** 2, axis=2))
        rms_pk_idx = np.argmax(rms1, axis=1) * 44 + 22
        rms_peak_ms_by_row[grp.index.to_numpy()] = rms_pk_idx * 1000.0 / TARGET_SR

        for i in range(len(arr)):
            h = window_md5(arr[i])
            if h in seen_hashes:
                duplicate_pairs += 1
            else:
                seen_hashes[h] = f"{sf_name}:{i}"

    isolated_mask = (df["source_dataset"] != "skaid").to_numpy()
    non_overlap_mask = isolated_mask | (
        (df["prev_gap_ms"].fillna(999.0).to_numpy() >= 25.0)
        & (df["next_gap_ms"].fillna(999.0).to_numpy() >= 100.0)
    )

    def frac_in(arr_ms, mask, lo, hi):
        sub = arr_ms[mask]
        return float(np.mean((sub >= lo) & (sub <= hi)))

    all_mask = np.ones(len(df), dtype=bool)
    within_10_20_all = frac_in(peak_ms_by_row, all_mask, 10.0, 20.0)
    within_10_20_isolated = frac_in(peak_ms_by_row, isolated_mask, 10.0, 20.0)
    within_10_20_non_overlap = frac_in(peak_ms_by_row, non_overlap_mask, 10.0, 20.0)
    within_5_25_isolated = frac_in(peak_ms_by_row, isolated_mask, 5.0, 25.0)
    within_5_25_non_overlap = frac_in(peak_ms_by_row, non_overlap_mask, 5.0, 25.0)
    rms_10_20_isolated = frac_in(rms_peak_ms_by_row, isolated_mask, 10.0, 20.0)
    rms_10_20_non_overlap = frac_in(rms_peak_ms_by_row, non_overlap_mask, 10.0, 20.0)
    rms_10_20_all = frac_in(rms_peak_ms_by_row, all_mask, 10.0, 20.0)

    # 2. Reconcile all 6089 audio files in source_files.jsonl
    ledger_path = args.processed / "source_files.jsonl"
    ingested_files = set(df["raw_file"].unique())
    skaid_q_map = {r["file"]: r.get("reason", r["status"]) for r in sync_audit["records"] if r["status"] != "accepted" and r.get("file")}

    reconcile = Counter()
    unaccounted = []
    audio_total = 0
    with ledger_path.open() as f:
        for line in f:
            rec = json.loads(line)
            if rec.get("pcm16_md5") is None:
                continue  # non-audio ancillary file
            audio_total += 1
            rel = rec["file"]
            status = rec.get("source_status")
            if rel in ingested_files:
                reconcile["ingested"] += 1
            elif rel in skaid_q_map:
                reconcile[f"skaid_{skaid_q_map[rel].split('(')[0]}"] += 1
            elif status == "excluded_duplicate":
                reconcile["excluded_duplicate"] += 1
            elif status == "excluded":
                reconcile["excluded_outside_scope"] += 1
            elif rel.startswith("mka_v3/") and "/Sound Segment(wav)/" in rel:
                reconcile["excluded_mka_precut_using_raw_instead"] += 1
            elif rel.startswith("pinto_v8/") or rel.startswith("skaid/"):
                reconcile["other_zero_extracted"] += 1
            else:
                unaccounted.append((rel, status))

    # 3. 5 random spot-checks per source_dataset (seed=3025)
    rng = np.random.default_rng(3025)
    spot_checks = {}
    for src, grp in df.groupby("source_dataset"):
        picks = rng.choice(grp.index.to_numpy(), size=min(5, len(grp)), replace=False)
        items = []
        for ix in picks:
            r = df.loc[ix]
            w = shards[r["shard_file"]][int(r["row_idx"])]
            hp_w = sosfiltfilt(sos, w)
            pk_ms = float(np.argmax(np.abs(hp_w)) * 1000.0 / TARGET_SR)
            items.append({
                "sample_id": r["sample_id"],
                "device_id": r["device_id"],
                "key_label": r["key_label"],
                "recomputed_peak_ms": round(pk_ms, 3),
                "snr_db": float(r["snr_db"]),
                "rms_dbfs": float(r["rms_dbfs"]),
                "nonzero": bool(np.any(w != 0.0)),
                "finite": bool(np.isfinite(w).all()),
            })
        spot_checks[src] = items

    total_nan = sum(v["nan_count"] for v in shard_stats.values())
    total_inf = sum(v["inf_count"] for v in shard_stats.values())
    total_zero = sum(v["all_zero_rows"] for v in shard_stats.values())
    all_shapes_ok = all(
        len(v["shape"]) == 2 and v["shape"][1] == WIN_SAMPLES and v["dtype"] == "float32"
        for v in shard_stats.values()
    )

    gates = {
        "schema_complete": len(missing_cols) == 0,
        "shapes_and_float32_ok": all_shapes_ok and row_mismatch == 0,
        "zero_nan_inf_allzero": (total_nan == 0 and total_inf == 0 and total_zero == 0),
        "zero_duplicate_waveforms": duplicate_pairs == 0,
        "all_6089_sources_reconciled": (audio_total == 6089 and len(unaccounted) == 0),
        "rms1ms_peak_isolated_within_10_20ms_ge_95pct": rms_10_20_isolated >= 0.95,
        "sample_peak_isolated_within_5_25ms_ge_95pct": within_5_25_isolated >= 0.95,
    }

    report = {
        "overall_pass": all(gates.values()),
        "gates": gates,
        "total_rows": int(len(df)),
        "core_36_rows": int(df["in_36key_core"].sum()),
        "missing_cols": missing_cols,
        "duplicate_waveform_pairs": duplicate_pairs,
        "row_mismatch": row_mismatch,
        "peak_ms_quantiles": {
            "p05": round(float(np.percentile(peak_ms_by_row, 5)), 3),
            "p50": round(float(np.percentile(peak_ms_by_row, 50)), 3),
            "p95": round(float(np.percentile(peak_ms_by_row, 95)), 3),
            "frac_sample_10_20ms_all": round(within_10_20_all, 6),
            "frac_sample_10_20ms_isolated": round(within_10_20_isolated, 6),
            "frac_sample_10_20ms_non_overlap": round(within_10_20_non_overlap, 6),
            "frac_sample_5_25ms_isolated": round(within_5_25_isolated, 6),
            "frac_sample_5_25ms_non_overlap": round(within_5_25_non_overlap, 6),
            "frac_rms1ms_10_20ms_all": round(rms_10_20_all, 6),
            "frac_rms1ms_10_20ms_isolated": round(rms_10_20_isolated, 6),
            "frac_rms1ms_10_20ms_non_overlap": round(rms_10_20_non_overlap, 6),
        },
        "snr_db_quantiles": {
            "p10": round(float(df["snr_db"].quantile(0.10)), 3),
            "p50": round(float(df["snr_db"].quantile(0.50)), 3),
            "p90": round(float(df["snr_db"].quantile(0.90)), 3),
        },
        "source_reconciliation": {
            "audio_files_in_ledger": audio_total,
            "counts": dict(reconcile),
            "unaccounted": unaccounted[:20],
        },
        "shards": shard_stats,
        "spot_checks": spot_checks,
    }
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    print("VALIDATION_DONE overall_pass=", report["overall_pass"], "gates=", gates)


if __name__ == "__main__":
    main()
