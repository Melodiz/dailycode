"""Positive keystroke-window DSP baselines and SKAID continuous-typing negative control.

Uses the exact same 270-dim DSP feature pipeline (log-PSD + 13 MFCCs, LinearSVC &
LogisticRegression, 5-fold Stratified CV, seed=3025) as `src/audit_leakage.py` so
room-tone leakage scores can be compared directly against true signal baselines.
"""

from __future__ import annotations

import argparse
import csv
import json
import platform
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import pandas as pd
import scipy
import sklearn
import soundfile as sf
from scipy.signal import butter, sosfiltfilt
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import f1_score
from sklearn.model_selection import StratifiedKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import LinearSVC
from threadpoolctl import threadpool_limits

from audit_leakage import (
    FOLDS,
    RATE,
    SEED,
    features,
    mel_filters,
    quiet_starts,
)
from data.build_pretrain import (
    WIN_SAMPLES,
    decode_skaid_audio,
    normalize_key,
    resample_to_target,
)


def evaluate_baseline(conditions: dict[str, np.ndarray], labels: np.ndarray) -> dict:
    """Evaluate 5-fold Stratified CV with primal LinearSVC & LogisticRegression."""
    scores = {"svm": {}, "logistic": {}}
    cv = list(StratifiedKFold(FOLDS, shuffle=True, random_state=SEED).split(labels, labels))
    for name, values in conditions.items():
        for model, make_cls in [
            ("svm", lambda: LinearSVC(C=1.0, dual="auto", tol=1e-3, max_iter=10000, random_state=SEED)),
            ("logistic", lambda: LogisticRegression(C=1.0, tol=1e-3, max_iter=2000)),
        ]:
            hits, sizes, params, iterations = [], [], [], []
            all_y_true, all_y_pred = [], []
            converged = True
            for train, test in cv:
                cls = make_cls()
                pipe = make_pipeline(StandardScaler(), cls)
                pipe.fit(values[train], labels[train])
                pred = pipe.predict(values[test])
                hits.append(int(np.sum(pred == labels[test])))
                sizes.append(len(test))
                all_y_true.append(labels[test])
                all_y_pred.append(pred)
                params.append(int(cls.coef_.size + cls.intercept_.size))
                n_it = int(np.max(cls.n_iter_))
                iterations.append(n_it)
                if n_it >= cls.max_iter:
                    converged = False
            y_true = np.concatenate(all_y_true)
            y_pred = np.concatenate(all_y_pred)
            scores[model][name] = {
                "correct": hits,
                "totals": sizes,
                "accuracy": sum(hits) / sum(sizes),
                "macro_f1": float(f1_score(y_true, y_pred, average="macro")),
                "classifier_parameters": params,
                "iterations": iterations,
                "converged": converged,
            }
    for model in scores.values():
        model["drop_percentage_points"] = 100.0 * (
            model["raw"]["accuracy"] - model["mitigated"]["accuracy"]
        )
    return scores


def run_eval_for_group(
    wins: np.ndarray,
    labels: list[str],
    filters: np.ndarray,
    highpass: np.ndarray,
    min_per_class: int = FOLDS,
) -> dict:
    """Filter classes with >= min_per_class samples and run 5-fold raw vs mitigated CV."""
    counts = Counter(labels)
    keep_classes = sorted(k for k, v in counts.items() if v >= min_per_class)
    if len(keep_classes) < 2:
        return {
            "status": "skipped_insufficient_classes",
            "total_samples": int(len(labels)),
            "eligible_classes": len(keep_classes),
        }

    cls_to_id = {k: i for i, k in enumerate(keep_classes)}
    idx = [i for i, k in enumerate(labels) if k in cls_to_id]
    y = np.array([cls_to_id[labels[i]] for i in idx], dtype=np.int64)

    raw_feats, mit_feats = [], []
    for i in idx:
        x = wins[i].astype(np.float64, copy=False)
        raw_feats.append(features(x, filters))
        hp = sosfiltfilt(highpass, x)
        hp /= max(float(np.sqrt(np.mean(hp ** 2))), 1e-12)
        mit_feats.append(features(hp, filters))

    class_counts = np.bincount(y)
    res = {
        "status": "evaluated",
        "classes": len(keep_classes),
        "samples": int(len(y)),
        "uniform_chance": 1.0 / len(keep_classes),
        "majority_fraction": float(np.max(class_counts) / len(y)),
        "scores": evaluate_baseline(
            {"raw": np.array(raw_feats), "mitigated": np.array(mit_feats)}, y
        ),
    }
    return res


def skaid_continuous_negative_control(
    raw_root: Path,
    sync_audit: dict,
    filters: np.ndarray,
    highpass: np.ndarray,
) -> dict:
    """Extract pure inter-keystroke silence gaps from synced SKAID sessions.

    Gaps must be >= 150 ms away from BOTH detected acoustic frames AND every logged
    CSV press/release timestamp (shifted by calibrated delta_ms). Each gap is
    labeled by its nearest preceding in-core keystroke.
    """
    log_root = raw_root / "skaid/extracted/Keystroke_Logs_zip/Keystroke Logs"
    accepted = [r for r in sync_audit["records"] if r["status"] == "accepted"]

    all_gaps = []
    all_labels = []
    per_session = defaultdict(lambda: ([], []))
    files_with_gaps = 0

    for rec in accepted:
        sid = rec["session_id"]
        phase = rec["phase"]
        delta_ms = rec["delta_ms"]
        af = raw_root / rec["file"]
        csv_path = log_root / f"{sid}.csv"

        all_ev_ms = []
        press_ev = []
        with csv_path.open(encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if (row.get("Phase") or "").strip() != phase:
                    continue
                ts = float(row["Timestamp (ms)"])
                ev_type = (row.get("Event") or "").strip().lower()
                all_ev_ms.append(ts)
                if ev_type == "press":
                    press_ev.append((ts, row.get("Key") or ""))
        if not press_ev:
            continue
        press_ev.sort(key=lambda x: x[0])
        t0_ms = press_ev[0][0]

        # Shift all logged press/release events to audio time (samples @ 44.1 kHz)
        ev_samples = np.sort(
            np.array([(ts - t0_ms + delta_ms) * RATE / 1000.0 for ts in all_ev_ms], dtype=np.float64)
        )
        press_samples = np.array(
            [(ts - t0_ms + delta_ms) * RATE / 1000.0 for ts, _ in press_ev], dtype=np.float64
        )

        mono_nat, orig_sr, _ = decode_skaid_audio(af)
        mono_44k = resample_to_target(mono_nat, orig_sr).astype(np.float64)
        starts = quiet_starts(mono_44k, RATE)
        if not starts:
            continue

        guard_samples = 0.15 * RATE
        clean_starts = []
        for pos in starts:
            win_end = pos + WIN_SAMPLES
            # Check >= 150 ms away from every logged press/release event
            i_lo = np.searchsorted(ev_samples, pos - guard_samples)
            i_hi = np.searchsorted(ev_samples, win_end + guard_samples)
            if i_hi > i_lo:
                continue
            # Find nearest preceding press to assign a hypothetical neighbor key label
            p_idx = int(np.searchsorted(press_samples, pos)) - 1
            if p_idx < 0:
                continue
            tok, in_core = normalize_key(press_ev[p_idx][1])
            if not in_core:
                continue
            x = mono_44k[pos : pos + WIN_SAMPLES]
            if len(x) == WIN_SAMPLES and np.any(x):
                clean_starts.append((x, tok))

        if clean_starts:
            files_with_gaps += 1
        # Cap per file to avoid one quiet typist dominating
        if len(clean_starts) > 100:
            idxs = np.linspace(0, len(clean_starts) - 1, 100, dtype=int)
            clean_starts = [clean_starts[i] for i in idxs]

        for x, tok in clean_starts:
            all_gaps.append(x.astype(np.float32))
            all_labels.append(tok)
            per_session[sid][0].append(x.astype(np.float32))
            per_session[sid][1].append(tok)

    top_sid = max(per_session, key=lambda k: len(per_session[k][0])) if per_session else None
    out = {
        "accepted_files_scanned": len(accepted),
        "files_contributing_gaps": files_with_gaps,
        "total_clean_gaps": len(all_gaps),
        "pooled_core36": (
            run_eval_for_group(np.stack(all_gaps), all_labels, filters, highpass)
            if all_gaps
            else {"status": "no_gaps"}
        ),
        "top_session_id": top_sid,
        "top_session_core36": (
            run_eval_for_group(np.stack(per_session[top_sid][0]), per_session[top_sid][1], filters, highpass)
            if top_sid and per_session[top_sid][0]
            else {"status": "no_gaps"}
        ),
    }
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, default=Path("datasets/raw"))
    parser.add_argument("--processed", type=Path, default=Path("datasets/processed/pretrain_v1"))
    parser.add_argument("--out", type=Path, default=Path("datasets/processed/pretrain_v1/keystroke_baselines.json"))
    args = parser.parse_args()

    df = pd.read_parquet(args.processed / "manifest.parquet")
    sync_audit = json.loads((args.processed / "skaid_sync_audit.json").read_text())

    # Load shards once into dict
    shards = {
        sf_name: np.load(args.processed / sf_name, mmap_mode="r")
        for sf_name in df["shard_file"].unique()
    }

    filters = mel_filters()
    highpass = butter(4, 150, "highpass", fs=RATE, output="sos")

    core_df = df[df["in_36key_core"] == True].copy()
    keystroke_results = {}

    with threadpool_limits(limits=1):
        # 1. Per isolated / platform device_id (exclude individual skaid sessions here; evaluate skaid pooled & top sessions separately)
        non_skaid_devs = sorted(d for d in core_df["device_id"].unique() if not d.startswith("skaid_"))
        for dev in non_skaid_devs:
            sub = core_df[core_df["device_id"] == dev]
            wins = np.stack([shards[r.shard_file][r.row_idx] for r in sub.itertuples()])
            labels = sub["key_label"].tolist()
            keystroke_results[dev] = run_eval_for_group(wins, labels, filters, highpass)
            print("baseline", dev, keystroke_results[dev].get("status"),
                  round(keystroke_results[dev].get("scores", {}).get("logistic", {}).get("mitigated", {}).get("accuracy", 0.0) * 100, 2),
                  flush=True)

        # 2. SKAID pooled keystroke baseline (deterministic cap <= 400 samples/class for fast linear CV) + top single session
        sk_sub = core_df[core_df["source_dataset"] == "skaid"]
        if len(sk_sub) > 0:
            sk_capped = (
                sk_sub.groupby("key_label", group_keys=False)
                .apply(lambda g: g.sample(n=min(len(g), 400), random_state=SEED), include_groups=False)
            )
            # Re-attach key_label since include_groups=False drops grouping column
            sk_capped = sk_sub.loc[sk_capped.index]
            sk_wins = np.stack([shards[r.shard_file][r.row_idx] for r in sk_capped.itertuples()])
            keystroke_results["skaid_pooled_capped400"] = run_eval_for_group(
                sk_wins, sk_capped["key_label"].tolist(), filters, highpass
            )
            print("baseline skaid_pooled_capped400", keystroke_results["skaid_pooled_capped400"].get("status"),
                  round(keystroke_results["skaid_pooled_capped400"].get("scores", {}).get("logistic", {}).get("mitigated", {}).get("accuracy", 0.0) * 100, 2),
                  flush=True)

            # Also top single SKAID session by sample count
            top_sid = sk_sub["device_id"].value_counts().index[0]
            top_sub = sk_sub[sk_sub["device_id"] == top_sid]
            top_wins = np.stack([shards[r.shard_file][r.row_idx] for r in top_sub.itertuples()])
            keystroke_results[f"{top_sid}_single"] = run_eval_for_group(
                top_wins, top_sub["key_label"].tolist(), filters, highpass
            )
            print("baseline", top_sid, keystroke_results[f"{top_sid}_single"].get("status"),
                  round(keystroke_results[f"{top_sid}_single"].get("scores", {}).get("logistic", {}).get("mitigated", {}).get("accuracy", 0.0) * 100, 2),
                  flush=True)

        # 3. SKAID continuous-typing silence negative control
        skaid_neg = skaid_continuous_negative_control(args.raw, sync_audit, filters, highpass)
        print("skaid_neg_control", skaid_neg.get("total_clean_gaps"),
              skaid_neg.get("pooled_core36", {}).get("status"),
              round(skaid_neg.get("pooled_core36", {}).get("scores", {}).get("logistic", {}).get("mitigated", {}).get("accuracy", 0.0) * 100, 2),
              flush=True)

    payload = {
        "seed": SEED,
        "folds": FOLDS,
        "feature_rate": RATE,
        "highpass_hz": 150,
        "features": 270,
        "both_models_C": 1.0,
        "versions": {
            "python": platform.python_version(),
            "numpy": np.__version__,
            "scipy": scipy.__version__,
            "sklearn": sklearn.__version__,
            "soundfile": sf.__version__,
        },
        "keystroke_signal_baselines": keystroke_results,
        "skaid_continuous_negative_control": skaid_neg,
    }
    args.out.write_text(json.dumps(payload, indent=2) + "\n")
    print("KEYSTROKE_BASELINES_DONE ->", args.out)


if __name__ == "__main__":
    main()
