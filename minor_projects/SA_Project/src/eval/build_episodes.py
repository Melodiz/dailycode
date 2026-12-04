"""Freeze deterministic Phase 4 evaluation episodes (`episodes_v1.json`) and SKAID noise bank.

Run where `pretrain_v1`, `target_m2_air_v1`, and raw `skaid` live:
  .venv/bin/python src/eval/build_episodes.py \
      --pretrain datasets/processed/pretrain_v1 \
      --target datasets/processed/target_m2_air_v1 \
      --raw datasets/raw \
      --out-episodes datasets/processed/episodes_v1.json \
      --out-noise-dir datasets/processed/noise_bank_v1
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from audit_leakage import RATE, quiet_starts
from data.build_pretrain import WIN_SAMPLES, decode_skaid_audio, resample_to_target
from eval.metrics import CORE_36, LETTERS_26_SPACE

SEED = 3025
K_SHOTS = [1, 3, 5, 10, 20]
N_DRAWS = 20

# Pinned LODO devices: 1 mechanical keyboard (36 keys) + 3 multi-session SKAID devices
# spanning Laptop & Desktop with >= 21 common keys across email_1 (phase1) -> free_form (phase2).
LODO_SKAID_DEVICES = [
    {"device_id": "skaid_qt_1749405175802", "hardware_type": "Laptop", "typing_method": "Standard"},
    {"device_id": "skaid_qt_1749404117992", "hardware_type": "Desktop", "typing_method": "Standard"},
    {"device_id": "skaid_qt_1753275076740", "hardware_type": "Laptop", "typing_method": "Standard"},
]


def _nested_draws_from_pool(
    class_to_indices: dict[str, list[int]],
    classes: list[str],
    k_list: list[int],
    n_draws: int,
    rng: np.random.Generator,
) -> dict[str, list[dict[str, Any]]]:
    """Generate nested support draws so k=1 is a subset of k=3, ..., k=20 within each draw."""
    max_k = max(k_list)
    draws_by_k: dict[str, list[dict[str, Any]]] = {str(k): [] for k in k_list}
    for draw_id in range(n_draws):
        # Sample a permutation per class once per draw
        perms = {}
        for cls in classes:
            pool = np.array(class_to_indices[cls], dtype=np.int64)
            if len(pool) < max_k:
                raise ValueError(f"Class {cls} has only {len(pool)} support samples (< {max_k})")
            perms[cls] = rng.permutation(pool)[:max_k].tolist()
        for k in k_list:
            sup_idx = []
            sup_y = []
            for cid, cls in enumerate(classes):
                chosen = perms[cls][:k]
                sup_idx.extend(chosen)
                sup_y.extend([cid] * k)
            draws_by_k[str(k)].append({
                "draw_id": draw_id,
                "support_indices": sup_idx,
                "support_labels": sup_y,
            })
    return draws_by_k


def build_m2_air_tasks(
    tgt_df: pd.DataFrame,
    monkeytype_json: dict[str, Any],
    rng: np.random.Generator,
) -> dict[str, Any]:
    """Freeze m2_air primary support->query, pilot_taxi stress, and monkeytype text tasks."""
    # 1. Support -> Query (36 CORE_36 keys, strictly matched & session-disjoint)
    sup_df = tgt_df[(tgt_df["split"] == "support") & (tgt_df["matched"] == True) & (tgt_df["in_36key_core"] == True)]
    qry_df = tgt_df[(tgt_df["split"] == "query") & (tgt_df["matched"] == True) & (tgt_df["in_36key_core"] == True)]
    taxi_df = tgt_df[(tgt_df["split"] == "pilot_taxi") & (tgt_df["matched"] == True) & (tgt_df["in_36key_core"] == True)]

    classes = list(CORE_36)
    cls_to_id = {c: i for i, c in enumerate(classes)}

    sup_map = {c: sup_df[sup_df["key_label"] == c].index.to_numpy(dtype=np.int64).tolist() for c in classes}
    qry_indices = qry_df.index.to_numpy(dtype=np.int64).tolist()
    qry_labels = [cls_to_id[k] for k in qry_df["key_label"].tolist()]

    taxi_indices = taxi_df.index.to_numpy(dtype=np.int64).tolist()
    taxi_labels = [cls_to_id[k] for k in taxi_df["key_label"].tolist()]

    draws_by_k = _nested_draws_from_pool(sup_map, classes, K_SHOTS, N_DRAWS, rng)
    full_sup_indices = sup_df.index.to_numpy(dtype=np.int64).tolist()
    full_sup_labels = [cls_to_id[k] for k in sup_df["key_label"].tolist()]

    m2_air_core36 = {
        "name": "m2_air_core36",
        "corpus": "target_m2_air_v1",
        "protocol": "session_disjoint_support_to_query",
        "classes": classes,
        "n_classes": len(classes),
        "support_pool_size": len(full_sup_indices),
        "query_size": len(qry_indices),
        "query_indices": qry_indices,
        "query_labels": qry_labels,
        "full_support_indices": full_sup_indices,
        "full_support_labels": full_sup_labels,
        "draws_by_k": draws_by_k,
    }

    m2_air_pilot_taxi = {
        "name": "m2_air_pilot_taxi",
        "corpus": "target_m2_air_v1",
        "protocol": "zero_retrain_support_to_real_taxi_noise",
        "classes": classes,
        "n_classes": len(classes),
        "support_pool_size": len(full_sup_indices),
        "query_size": len(taxi_indices),
        "query_indices": taxi_indices,
        "query_labels": taxi_labels,
        "full_support_indices": full_sup_indices,
        "full_support_labels": full_sup_labels,
        "draws_by_k": draws_by_k,  # reuse exact same m2_air support draws
    }

    # 2. Monkeytype continuous text (27 classes: a-z + space)
    mt_classes = list(LETTERS_26_SPACE)
    mt_c2i = {c: i for i, c in enumerate(mt_classes)}
    sup_mt_df = tgt_df[
        (tgt_df["split"] == "support")
        & (tgt_df["matched"] == True)
        & (tgt_df["key_label"].isin(mt_classes))
    ]
    sup_mt_map = {c: sup_mt_df[sup_mt_df["key_label"] == c].index.to_numpy(dtype=np.int64).tolist() for c in mt_classes}
    mt_full_sup_indices = sup_mt_df.index.to_numpy(dtype=np.int64).tolist()
    mt_full_sup_labels = [mt_c2i[k] for k in sup_mt_df["key_label"].tolist()]
    mt_draws_by_k = _nested_draws_from_pool(sup_mt_map, mt_classes, [5, 10, 20], 5, rng)

    # Map monkeytype manifest rows by shard row_idx -> global manifest index
    mt_df = tgt_df[tgt_df["split"] == "monkeytype"]
    row_to_global = dict(zip(mt_df["row_idx"].astype(int), mt_df.index.astype(int)))

    # Keep last matched event per (prompt_id, char_index) so backspaced typos are cleanly resolved
    by_pc: dict[tuple[int, int], dict[str, Any]] = {}
    for ev in monkeytype_json["events"]:
        if ev.get("matched") and ev.get("key_label") in mt_c2i:
            by_pc[(int(ev["prompt_id"]), int(ev["char_index"]))] = ev

    prompts_eval = []
    seq_indices = []
    seq_labels = []
    seq_chars = []
    prompt_boundaries = []
    for p in monkeytype_json["prompts"]:
        pid = int(p["prompt_id"])
        txt = p["text"]
        p_events = [by_pc[(pid, ci)] for ci in range(len(txt)) if (pid, ci) in by_pc]
        if not p_events:
            # Prompt 20 had 0 typed events before recording stopped; log explicitly, do not pad silently
            prompts_eval.append({
                "prompt_id": pid,
                "prompt_text": txt,
                "typed_text": "",
                "n_chars": 0,
                "included": False,
                "note": "no_matched_keydowns_recorded",
            })
            continue
        start_pos = len(seq_indices)
        typed_chars = []
        for ev in p_events:
            g_idx = int(row_to_global[int(ev["row_idx"])])
            lbl = ev["key_label"]
            ch = " " if lbl == "space" else lbl
            seq_indices.append(g_idx)
            seq_labels.append(mt_c2i[lbl])
            seq_chars.append(ch)
            typed_chars.append(ch)
        typed_text = "".join(typed_chars)
        end_pos = len(seq_indices)
        prompt_boundaries.append([start_pos, end_pos])
        prompts_eval.append({
            "prompt_id": pid,
            "prompt_text": txt,
            "typed_text": typed_text,
            "n_chars": end_pos - start_pos,
            "exact_match_prompt": typed_text == txt,
            "included": True,
        })

    n_included_prompts = sum(1 for p in prompts_eval if p["included"])
    total_typed_words = sum(len(p["typed_text"].split()) for p in prompts_eval if p["included"])
    m2_air_monkeytype = {
        "name": "m2_air_monkeytype",
        "corpus": "target_m2_air_v1",
        "protocol": "continuous_text_27class_letters_plus_space",
        "classes": mt_classes,
        "n_classes": len(mt_classes),
        "support_pool_size": len(mt_full_sup_indices),
        "support_space_count": len(sup_mt_map["space"]),
        "full_support_indices": mt_full_sup_indices,
        "full_support_labels": mt_full_sup_labels,
        "draws_by_k": mt_draws_by_k,
        "sequence_indices": seq_indices,
        "sequence_labels": seq_labels,
        "typed_text_per_prompt": [p["typed_text"] for p in prompts_eval if p["included"]],
        "prompt_boundaries": prompt_boundaries,
        "prompts_meta": prompts_eval,
        "n_included_prompts": n_included_prompts,
        "n_total_prompts": len(prompts_eval),
        "n_typed_chars": len(seq_indices),
        "n_typed_words": total_typed_words,
        "all_147_prompt_words": len(" ".join(p["text"] for p in monkeytype_json["prompts"]).split()),
    }

    return {
        "m2_air_core36": m2_air_core36,
        "m2_air_pilot_taxi": m2_air_pilot_taxi,
        "m2_air_monkeytype": m2_air_monkeytype,
    }


def build_lodo_tasks(pre_df: pd.DataFrame, rng: np.random.Generator) -> dict[str, Any]:
    """Freeze LODO public hardware tasks: kad_mech + 3 session-disjoint SKAID devices."""
    lodo: dict[str, Any] = {}

    # 1. KAD mechanical keyboard (36 keys x 25 presses -> 20 support pool / 5 query per draw)
    kad_df = pre_df[(pre_df["device_id"] == "kad_mech") & (pre_df["in_36key_core"] == True)]
    classes = list(CORE_36)
    cls_to_id = {c: i for i, c in enumerate(classes)}
    kad_map = {c: kad_df[kad_df["key_label"] == c].index.to_numpy(dtype=np.int64).tolist() for c in classes}

    draws_by_k: dict[str, list[dict[str, Any]]] = {str(k): [] for k in K_SHOTS}
    for draw_id in range(N_DRAWS):
        perms = {c: rng.permutation(np.array(kad_map[c], dtype=np.int64)).tolist() for c in classes}
        qry_idx, qry_y = [], []
        for cid, c in enumerate(classes):
            qry_idx.extend(perms[c][20:25])
            qry_y.extend([cid] * 5)
        for k in K_SHOTS:
            sup_idx, sup_y = [], []
            for cid, c in enumerate(classes):
                sup_idx.extend(perms[c][:k])
                sup_y.extend([cid] * k)
            draws_by_k[str(k)].append({
                "draw_id": draw_id,
                "support_indices": sup_idx,
                "support_labels": sup_y,
                "query_indices": qry_idx,
                "query_labels": qry_y,
            })

    lodo["kad_mech"] = {
        "name": "lodo_kad_mech",
        "held_out_device_id": "kad_mech",
        "hardware_type": "Mechanical keyboard (phone mic)",
        "corpus": "pretrain_v1",
        "protocol": "within_device_20sup_5qry_per_draw",
        "caveat": "Single WAV recording per key; support and query share recording room tone (8.61% silence leakage in audit). Evaluated for cross-switch mechanical transfer only.",
        "classes": classes,
        "n_classes": len(classes),
        "total_samples": int(len(kad_df)),
        "draws_by_k": draws_by_k,
    }

    # 2. Multi-session SKAID devices (strictly session-disjoint email_1/phase1 -> free_form/phase2)
    for spec in LODO_SKAID_DEVICES:
        dev = spec["device_id"]
        sub = pre_df[(pre_df["device_id"] == dev) & (pre_df["in_36key_core"] == True)]
        p1 = sub[sub["session_id"].str.endswith("phase1")]
        p2 = sub[sub["session_id"].str.endswith("phase2")]
        p1_counts = p1["key_label"].value_counts()
        p2_counts = p2["key_label"].value_counts()

        by_k_spec: dict[str, Any] = {}
        for k in K_SHOTS:
            eligible = sorted(
                c for c in set(p1_counts.index) & set(p2_counts.index)
                if p1_counts[c] >= k and p2_counts[c] >= 5
            )
            c2i = {c: i for i, c in enumerate(eligible)}
            p1_map = {c: p1[p1["key_label"] == c].index.to_numpy(dtype=np.int64).tolist() for c in eligible}
            p2_sub = p2[p2["key_label"].isin(eligible)]
            qry_idx = p2_sub.index.to_numpy(dtype=np.int64).tolist()
            qry_y = [c2i[c] for c in p2_sub["key_label"].tolist()]

            draws = []
            for draw_id in range(N_DRAWS):
                sup_idx, sup_y = [], []
                for cid, c in enumerate(eligible):
                    chosen = rng.choice(np.array(p1_map[c], dtype=np.int64), size=k, replace=False).tolist()
                    sup_idx.extend(chosen)
                    sup_y.extend([cid] * k)
                draws.append({
                    "draw_id": draw_id,
                    "support_indices": sup_idx,
                    "support_labels": sup_y,
                })
            by_k_spec[str(k)] = {
                "classes": eligible,
                "n_classes": len(eligible),
                "query_size": len(qry_idx),
                "query_indices": qry_idx,
                "query_labels": qry_y,
                "draws": draws,
            }

        lodo[dev] = {
            "name": f"lodo_{dev}",
            "held_out_device_id": dev,
            "hardware_type": spec["hardware_type"],
            "typing_method": spec["typing_method"],
            "corpus": "pretrain_v1",
            "protocol": "session_disjoint_phase1_email1_to_phase2_freeform",
            "phase1_samples": int(len(p1)),
            "phase2_samples": int(len(p2)),
            "by_k": by_k_spec,
        }

    return lodo


def build_skaid_noise_bank(
    raw_root: Path,
    pretrain_dir: Path,
    out_dir: Path,
    max_per_file: int = 80,
) -> dict[str, Any]:
    """Extract clean inter-keystroke ambient/quiet clips from accepted SKAID recordings.

    Tagged with `device_id` so LODO pretraining strictly excludes noise from the held-out device.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    sync_audit = json.loads((pretrain_dir / "skaid_sync_audit.json").read_text())
    log_root = raw_root / "skaid/extracted/Keystroke_Logs_zip/Keystroke Logs"
    accepted = [r for r in sync_audit["records"] if r["status"] == "accepted"]

    clips: list[np.ndarray] = []
    meta_rows: list[dict[str, Any]] = []
    guard_samples = 0.15 * RATE

    for rec in accepted:
        sid = rec["session_id"]
        dev_id = f"skaid_{sid}"
        phase = rec["phase"]
        delta_ms = rec["delta_ms"]
        af = raw_root / rec["file"]
        csv_path = log_root / f"{sid}.csv"

        all_ev_ms = []
        press_ms = []
        with csv_path.open(encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if (row.get("Phase") or "").strip() != phase:
                    continue
                ts = float(row["Timestamp (ms)"])
                all_ev_ms.append(ts)
                if (row.get("Event") or "").strip().lower() == "press":
                    press_ms.append(ts)
        if not press_ms:
            continue
        t0_ms = min(press_ms)
        ev_samples = np.sort(
            np.array([(ts - t0_ms + delta_ms) * RATE / 1000.0 for ts in all_ev_ms], dtype=np.float64)
        )

        mono_nat, orig_sr, _ = decode_skaid_audio(af)
        mono_44k = resample_to_target(mono_nat, orig_sr).astype(np.float64)
        starts = quiet_starts(mono_44k, RATE)
        if not starts:
            continue

        clean = []
        for pos in starts:
            win_end = pos + WIN_SAMPLES
            i_lo = np.searchsorted(ev_samples, pos - guard_samples)
            i_hi = np.searchsorted(ev_samples, win_end + guard_samples)
            if i_hi > i_lo:
                continue
            x = mono_44k[pos:win_end]
            if len(x) == WIN_SAMPLES and np.isfinite(x).all():
                rms = float(np.sqrt(np.mean(x ** 2)))
                if rms > 1e-6:
                    clean.append((pos, (x / rms).astype(np.float32), rms))

        if len(clean) > max_per_file:
            idxs = np.linspace(0, len(clean) - 1, max_per_file, dtype=int)
            clean = [clean[i] for i in idxs]

        for pos, x_norm, rms in clean:
            clips.append(x_norm)
            meta_rows.append({
                "device_id": dev_id,
                "session_id": sid,
                "phase": phase,
                "start_sample": int(pos),
                "orig_rms": rms,
            })

    arr = np.stack(clips, axis=0).astype(np.float32)
    np.save(out_dir / "skaid_noise_bank.npy", arr)
    meta = {
        "n_clips": int(len(arr)),
        "window_samples": int(arr.shape[1]),
        "sample_rate": RATE,
        "unique_devices": len({m["device_id"] for m in meta_rows}),
        "unit_rms_normalized": True,
        "device_ids": [m["device_id"] for m in meta_rows],
    }
    (out_dir / "skaid_noise_meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    return meta


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pretrain", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--raw", type=Path, default=None)
    parser.add_argument("--out-episodes", type=Path, required=True)
    parser.add_argument("--out-noise-dir", type=Path, default=None)
    args = parser.parse_args()

    pre_df = pd.read_parquet(args.pretrain / "manifest.parquet").reset_index(drop=True)
    tgt_df = pd.read_parquet(args.target / "manifest.parquet").reset_index(drop=True)
    mt_json = json.loads((args.target / "monkeytype_transcript.json").read_text())

    rng = np.random.default_rng(SEED)
    m2_tasks = build_m2_air_tasks(tgt_df, mt_json, rng)
    lodo_tasks = build_lodo_tasks(pre_df, rng)

    payload: dict[str, Any] = {
        "version": "episodes_v1",
        "seed": SEED,
        "k_shots": K_SHOTS,
        "n_draws": N_DRAWS,
        "pretrain_rows": int(len(pre_df)),
        "target_rows": int(len(tgt_df)),
        "tasks": {
            **m2_tasks,
            "lodo": lodo_tasks,
        },
    }
    raw_bytes = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    payload["sha256_preview"] = hashlib.sha256(raw_bytes).hexdigest()[:16]

    args.out_episodes.parent.mkdir(parents=True, exist_ok=True)
    args.out_episodes.write_text(json.dumps(payload, indent=2) + "\n")
    print(
        f"EPISODES_FROZEN -> {args.out_episodes} | "
        f"m2_air={m2_tasks['m2_air_core36']['support_pool_size']}->{m2_tasks['m2_air_core36']['query_size']} | "
        f"pilot_taxi={m2_tasks['m2_air_pilot_taxi']['query_size']} | "
        f"monkeytype={m2_tasks['m2_air_monkeytype']['n_typed_chars']} chars ({m2_tasks['m2_air_monkeytype']['n_typed_words']} words, {m2_tasks['m2_air_monkeytype']['n_included_prompts']}/{m2_tasks['m2_air_monkeytype']['n_total_prompts']} prompts) | "
        f"lodo={list(lodo_tasks.keys())}",
        flush=True,
    )

    if args.raw is not None and args.out_noise_dir is not None:
        nmeta = build_skaid_noise_bank(args.raw, args.pretrain, args.out_noise_dir)
        print(
            f"SKAID_NOISE_BANK -> {args.out_noise_dir} | clips={nmeta['n_clips']} devices={nmeta['unique_devices']}",
            flush=True,
        )


if __name__ == "__main__":
    main()
