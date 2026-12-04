"""Compact MacBook Pro (target_mbp_pro_v1) 2-surface evaluation suite.

Reuses already-trained Phase 4 checkpoints from `pretrain_v1` (ZERO pretraining)
and evaluates three focused scientific blocks with deterministic `seed=3025`:
- Block A: Same-surface replication (`table->table`, `pillow->pillow`) across 4 families + 1 ablation
- Block B: Symmetric 2x2 surface coupling shift (zero retrain) + matched-key PSD analysis
- Block C: Continuous Monkeytype decoding (table & pillow, same & cross-surface) + Air->Pro 0-shot control
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.dsp_baselines import (
    extract_dsp_features,
    hpf_wiener_batch,
    linear_classifier_scores,
    make_mel_bank,
    xcorr_template_scores,
)
from eval.metrics import (
    CORE_36,
    LETTERS_26_SPACE,
    aggregate_draws,
    compute_classification_metrics,
    confusion_matrix_dict,
    load_corpus_arrays,
)
from eval.monkeytype_decode import evaluate_monkeytype_decoding
from models.encoders import build_encoder, count_parameters
from models.ssl_extract import extract_ssl_embeddings, get_ssl_extractor
from train.eval_target import (
    cosine_linear_probe_scores,
    cosine_proto_from_embs,
    encode_waveforms,
    lora_adapt_and_eval_draw,
)
from train.train_scratch import train_and_eval_scratch_draw

SR = 44100
F4_RUNS: list[tuple[str, str]] = [
    ("ablation_front_mel", "SupCon Mel-128"),
    ("ablation_front_cqt", "SupCon CQT-120"),
    ("ablation_front_sinc1d", "SupCon Sinc1D"),
    ("ablation_no_antileak_stft", "SupCon STFT (Anti-Leak OFF)"),
]


def _nested_draws_from_pool(
    class_to_indices: dict[str, list[int]],
    classes: list[str],
    k_list: list[int],
    n_draws: int,
    rng: np.random.Generator,
) -> dict[str, list[dict[str, Any]]]:
    """Generate deterministic nested support draws (k=1 subset of k=5, ...)."""
    max_k = max(k_list)
    draws_by_k: dict[str, list[dict[str, Any]]] = {str(k): [] for k in k_list}
    for draw_id in range(n_draws):
        perms = {}
        for cls in classes:
            pool = np.array(class_to_indices[cls], dtype=np.int64)
            if len(pool) < max_k:
                raise ValueError(f"Class {cls} has only {len(pool)} samples (< {max_k})")
            perms[cls] = rng.permutation(pool)[:max_k].tolist()
        for k in k_list:
            sup_idx, sup_y = [], []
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


def build_surface_task(
    df: pd.DataFrame,
    surface: str,
    k_list: list[int],
    n_draws: int,
    rng: np.random.Generator,
) -> dict[str, Any]:
    """Build support/query indices and frozen nested draws for one MBP Pro surface."""
    sup_df = df[(df["split"] == f"{surface}_support") & (df["matched"] == True) & (df["in_36key_core"] == True)]
    qry_df = df[(df["split"] == f"{surface}_query") & (df["matched"] == True) & (df["in_36key_core"] == True)]
    classes = list(CORE_36)
    c2i = {c: i for i, c in enumerate(classes)}

    sup_map = {c: sup_df[sup_df["key_label"] == c].index.to_numpy(dtype=np.int64).tolist() for c in classes}
    draws_by_k = _nested_draws_from_pool(sup_map, classes, k_list, n_draws, rng)
    return {
        "surface": surface,
        "classes": classes,
        "n_classes": len(classes),
        "full_support_indices": sup_df.index.to_numpy(dtype=np.int64).tolist(),
        "full_support_labels": [c2i[k] for k in sup_df["key_label"].tolist()],
        "query_indices": qry_df.index.to_numpy(dtype=np.int64).tolist(),
        "query_labels": [c2i[k] for k in qry_df["key_label"].tolist()],
        "draws_by_k": draws_by_k,
    }


def build_monkeytype_spec(
    df: pd.DataFrame,
    surface: str,
    transcript_json: dict[str, Any],
) -> dict[str, Any]:
    """Build 27-class Monkeytype support + ordered character sequence spec for one surface."""
    mt_classes = list(LETTERS_26_SPACE)
    mt_c2i = {c: i for i, c in enumerate(mt_classes)}

    sup_df = df[
        (df["split"] == f"{surface}_support")
        & (df["matched"] == True)
        & (df["key_label"].isin(mt_classes))
    ]
    mt_df = df[df["split"] == f"{surface}_monkeytype"]
    row_to_global = dict(zip(mt_df["row_idx"].astype(int), mt_df.index.astype(int)))

    by_pc: dict[tuple[int, int], dict[str, Any]] = {}
    for ev in transcript_json["events"]:
        if ev.get("matched") and ev.get("key_label") in mt_c2i:
            by_pc[(int(ev["prompt_id"]), int(ev["char_index"]))] = ev

    seq_indices: list[int] = []
    seq_labels: list[int] = []
    typed_text_per_prompt: list[str] = []
    prompt_boundaries: list[list[int]] = []

    for p in transcript_json["prompts"]:
        pid = int(p["prompt_id"])
        txt = p["text"]
        p_events = [by_pc[(pid, ci)] for ci in range(len(txt)) if (pid, ci) in by_pc]
        if not p_events:
            continue
        start_pos = len(seq_indices)
        chars = []
        for ev in p_events:
            seq_indices.append(int(row_to_global[int(ev["row_idx"])]))
            lbl = ev["key_label"]
            seq_labels.append(mt_c2i[lbl])
            chars.append(" " if lbl == "space" else lbl)
        end_pos = len(seq_indices)
        prompt_boundaries.append([start_pos, end_pos])
        typed_text_per_prompt.append("".join(chars))

    return {
        "surface": surface,
        "classes": mt_classes,
        "n_classes": len(mt_classes),
        "full_support_indices": sup_df.index.to_numpy(dtype=np.int64).tolist(),
        "full_support_labels": [mt_c2i[k] for k in sup_df["key_label"].tolist()],
        "sequence_indices": seq_indices,
        "sequence_labels": seq_labels,
        "typed_text_per_prompt": typed_text_per_prompt,
        "prompt_boundaries": prompt_boundaries,
        "n_prompts": len(typed_text_per_prompt),
        "n_total_prompts": len(transcript_json["prompts"]),
        "n_chars": len(seq_indices),
        "n_words": sum(len(t.split()) for t in typed_text_per_prompt),
    }


def per_key_accuracy(y_true: np.ndarray, y_pred: np.ndarray, classes: list[str]) -> dict[str, float]:
    out = {}
    for cid, cls in enumerate(classes):
        m = y_true == cid
        out[cls] = round(float(np.mean(y_pred[m] == y_true[m])), 6) if np.any(m) else 0.0
    return out


def compute_psd_surface_analysis(df: pd.DataFrame, X_all: np.ndarray) -> tuple[dict[str, Any], dict[str, Any]]:
    """Compute matched-key mean log-PSD (0..22.05 kHz) and band energy shifts for table vs pillow."""
    n_fft = 1024
    hop = 256
    hann = np.hanning(n_fft).astype(np.float64)
    denom = SR * float(np.sum(hann ** 2))
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / SR)
    df_hz = float(freqs[1] - freqs[0])

    bands = {
        "lt_2khz": (freqs > 0.0) & (freqs < 2000.0),
        "band_150_2khz": (freqs >= 150.0) & (freqs < 2000.0),
        "band_2_8khz": (freqs >= 2000.0) & (freqs < 8000.0),
        "gt_8khz": freqs >= 8000.0,
    }
    pos_mask = freqs > 0.0

    core_df = df[(df["matched"] == True) & (df["in_36key_core"] == True) & (df["split"].str.endswith(("_support", "_query")))]

    def _window_psd(W: np.ndarray) -> np.ndarray:
        frames = np.lib.stride_tricks.sliding_window_view(W.astype(np.float64), n_fft, axis=1)[:, ::hop, :]
        spec = np.fft.rfft(frames * hann[None, None, :], axis=2)
        power = (np.abs(spec) ** 2) / denom
        power[:, :, 1:-1] *= 2.0
        return power.mean(axis=1)  # (N, 513)

    summary_out: dict[str, Any] = {}
    curves_out: dict[str, Any] = {"freqs_hz": [round(float(f), 3) for f in freqs], "n_fft": n_fft, "hop": hop, "sr": SR}

    for norm_mode in ("raw", "rms_norm"):
        surf_stats: dict[str, Any] = {}
        for surface in ("table", "pillow"):
            sdf = core_df[core_df["surface"] == surface]
            idx_all = sdf.index.to_numpy(dtype=np.int64)
            W = X_all[idx_all].astype(np.float64)
            rms_dbfs = 10.0 * np.log10(np.maximum(np.mean(W ** 2, axis=1), 1e-18))
            if norm_mode == "rms_norm":
                W = W / np.maximum(np.sqrt(np.mean(W ** 2, axis=1, keepdims=True)), 1e-12)
            P = _window_psd(W)
            logP_db = 10.0 * np.log10(np.maximum(P, 1e-18))

            key_labels = sdf["key_label"].to_numpy()
            key_log_psds = []
            key_lin_psds = []
            key_band_fracs: dict[str, list[float]] = {b: [] for b in bands}
            key_band_db: dict[str, list[float]] = {b: [] for b in bands}

            for k in CORE_36:
                km = key_labels == k
                if not np.any(km):
                    continue
                k_lin = P[km].mean(axis=0)
                k_log = logP_db[km].mean(axis=0)
                key_lin_psds.append(k_lin)
                key_log_psds.append(k_log)

                tot_e = max(float(np.sum(k_lin[pos_mask]) * df_hz), 1e-18)
                for b_name, b_mask in bands.items():
                    be = max(float(np.sum(k_lin[b_mask]) * df_hz), 1e-18)
                    key_band_fracs[b_name].append(be / tot_e)
                    key_band_db[b_name].append(10.0 * np.log10(be))

            mean_log_psd = np.mean(np.stack(key_log_psds, axis=0), axis=0)
            mean_lin_psd = np.mean(np.stack(key_lin_psds, axis=0), axis=0)
            surf_stats[surface] = {
                "n_windows": int(len(idx_all)),
                "n_keys": len(key_log_psds),
                "mean_rms_dbfs": round(float(np.mean(rms_dbfs)), 4),
                "mean_log_psd_db": mean_log_psd,
                "mean_lin_psd": mean_lin_psd,
                "band_energy_fraction_macro": {
                    b: {"mean": round(float(np.mean(v)), 6), "std": round(float(np.std(v, ddof=1)), 6)}
                    for b, v in key_band_fracs.items()
                },
                "band_power_db_macro": {
                    b: {"mean": round(float(np.mean(v)), 4), "std": round(float(np.std(v, ddof=1)), 4)}
                    for b, v in key_band_db.items()
                },
            }

        t_s, p_s = surf_stats["table"], surf_stats["pillow"]
        diff_db = t_s["mean_log_psd_db"] - p_s["mean_log_psd_db"]

        summary_out[norm_mode] = {
            "table": {
                "n_windows": t_s["n_windows"],
                "n_keys": t_s["n_keys"],
                "mean_rms_dbfs": t_s["mean_rms_dbfs"],
                "band_energy_fraction_macro": t_s["band_energy_fraction_macro"],
                "band_power_db_macro": t_s["band_power_db_macro"],
            },
            "pillow": {
                "n_windows": p_s["n_windows"],
                "n_keys": p_s["n_keys"],
                "mean_rms_dbfs": p_s["mean_rms_dbfs"],
                "band_energy_fraction_macro": p_s["band_energy_fraction_macro"],
                "band_power_db_macro": p_s["band_power_db_macro"],
            },
            "shift_table_minus_pillow": {
                "mean_rms_dbfs_delta": round(t_s["mean_rms_dbfs"] - p_s["mean_rms_dbfs"], 4),
                "band_power_db_delta": {
                    b: round(t_s["band_power_db_macro"][b]["mean"] - p_s["band_power_db_macro"][b]["mean"], 4)
                    for b in bands
                },
                "band_fraction_delta": {
                    b: round(t_s["band_energy_fraction_macro"][b]["mean"] - p_s["band_energy_fraction_macro"][b]["mean"], 6)
                    for b in bands
                },
            },
        }
        curves_out[norm_mode] = {
            "table_log_psd_db": [round(float(v), 4) for v in t_s["mean_log_psd_db"]],
            "pillow_log_psd_db": [round(float(v), 4) for v in p_s["mean_log_psd_db"]],
            "diff_table_minus_pillow_db": [round(float(v), 4) for v in diff_db],
        }

    return summary_out, curves_out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mbp-dir", type=Path, required=True)
    parser.add_argument("--m2-dir", type=Path, required=True)
    parser.add_argument("--ckpt-dir", type=Path, required=True)
    parser.add_argument("--wordlists", type=Path, default=Path("tools/recorder/wordlists.js"))
    parser.add_argument("--cache-dir", type=Path, default=Path("/content/cache"))
    parser.add_argument("--out-results", type=Path, required=True)
    parser.add_argument("--out-psd", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=3025)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()

    t0 = time.time()
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    gpu_name = torch.cuda.get_device_name(0) if device.type == "cuda" else "cpu"

    k_shots = [5, 20] if args.smoke else [1, 5, 10, 20]
    r_fast = 1 if args.smoke else 10
    r_heavy = 1 if args.smoke else 5
    lora_epochs = 2 if args.smoke else 35
    scratch_epochs_k = 2 if args.smoke else 80
    scratch_epochs_full = 2 if args.smoke else 100

    print(f"[MBP_PRO] Starting eval (smoke={args.smoke}, device={gpu_name}, k={k_shots}, R_fast={r_fast}, R_heavy={r_heavy})", flush=True)

    # Load datasets cleanly into RAM (~120 MB total)
    mbp_df, X_mbp = load_corpus_arrays(args.mbp_dir, preload_ram=True)
    m2_df, X_m2 = load_corpus_arrays(args.m2_dir, preload_ram=True)

    rng = np.random.default_rng(args.seed)
    tasks = {
        "table": build_surface_task(mbp_df, "table", k_shots, r_fast, rng),
        "pillow": build_surface_task(mbp_df, "pillow", k_shots, r_fast, rng),
    }

    q_idx = {s: np.asarray(tasks[s]["query_indices"], dtype=np.int64) for s in ("table", "pillow")}
    q_y = {s: np.asarray(tasks[s]["query_labels"], dtype=np.int64) for s in ("table", "pillow")}
    full_s_idx = {s: np.asarray(tasks[s]["full_support_indices"], dtype=np.int64) for s in ("table", "pillow")}
    full_s_y = {s: np.asarray(tasks[s]["full_support_labels"], dtype=np.int64) for s in ("table", "pillow")}

    # Active subset mask for mbp_pro (table_support, table_query, pillow_support, pillow_query) -> faster DSP & SSL extraction
    sq_idx = np.unique(np.concatenate([full_s_idx["table"], q_idx["table"], full_s_idx["pillow"], q_idx["pillow"]]))
    g2sq = {int(g): int(l) for l, g in enumerate(sq_idx)}

    def to_loc(arr: np.ndarray | list[int]) -> np.ndarray:
        return np.asarray([g2sq[int(x)] for x in arr], dtype=np.int64)

    # ------------------------------------------------------------------
    # Containers for Block A and Block B
    # ------------------------------------------------------------------
    block_a: dict[str, dict[str, Any]] = {
        "table_to_table": {"f1_dsp": {}, "f2_scratch": {}, "f3_ssl": {}, "f4_ours": {}},
        "pillow_to_pillow": {"f1_dsp": {}, "f2_scratch": {}, "f3_ssl": {}, "f4_ours": {}},
    }
    block_b_store: dict[str, dict[str, dict[str, Any]]] = {"k20": {}, "full": {}}

    def record_b(k_tag: str, model_key: str, pair_name: str, val: dict[str, Any]) -> None:
        block_b_store[k_tag].setdefault(model_key, {})[pair_name] = val

    # ------------------------------------------------------------------
    # 1. Family 1: Classic DSP (HPF+Wiener) on sq_idx
    # ------------------------------------------------------------------
    print("[F1] Computing HPF+Wiener + Classic DSP features...", flush=True)
    mel_fb = make_mel_bank()
    W_sq_mit = hpf_wiener_batch(X_mbp[sq_idx])
    F_sq_dsp = extract_dsp_features(W_sq_mit, mel_fb)["combined_dsp"]

    for method_name, feat_arr, clf_type in [
        ("xcorr_template__hpf_wiener", W_sq_mit, "xcorr"),
        ("combined_dsp_ridge__hpf_wiener", F_sq_dsp, "ridge"),
    ]:
        for src in ("table", "pillow"):
            dst_same = src
            dst_cross = "pillow" if src == "table" else "table"
            same_key = f"{src}_to_{dst_same}"
            cross_key = f"{src}_to_{dst_cross}"

            m_same_res: dict[str, Any] = {}
            qi_s, qi_c = to_loc(q_idx[dst_same]), to_loc(q_idx[dst_cross])
            qy_s, qy_c = q_y[dst_same], q_y[dst_cross]
            X_both_loc = np.concatenate([feat_arr[qi_s], feat_arr[qi_c]], axis=0)
            n_qs = len(qi_s)

            for k_str in [str(k) for k in k_shots]:
                dm_same, dm_cross = [], []
                for d in tasks[src]["draws_by_k"][k_str]:
                    si = to_loc(d["support_indices"])
                    sy = np.asarray(d["support_labels"], dtype=np.int64)
                    if clf_type == "xcorr":
                        sc = xcorr_template_scores(feat_arr[si], sy, X_both_loc, 36)
                    else:
                        sc = linear_classifier_scores("ridge", feat_arr[si], sy, X_both_loc, 36, seed=args.seed)
                    dm_same.append(compute_classification_metrics(qy_s, sc[:n_qs], 36))
                    dm_cross.append(compute_classification_metrics(qy_c, sc[n_qs:], 36))
                m_same_res[k_str] = aggregate_draws(dm_same)
                if k_str == "20":
                    record_b("k20", method_name, same_key, m_same_res[k_str])
                    record_b("k20", method_name, cross_key, aggregate_draws(dm_cross))

            # Full support
            si_f = to_loc(full_s_idx[src])
            sy_f = full_s_y[src]
            sc_f = (
                xcorr_template_scores(feat_arr[si_f], sy_f, X_both_loc, 36)
                if clf_type == "xcorr"
                else linear_classifier_scores("ridge", feat_arr[si_f], sy_f, X_both_loc, 36, seed=args.seed)
            )
            m_same_res["full"] = compute_classification_metrics(qy_s, sc_f[:n_qs], 36)
            m_cross_full = compute_classification_metrics(qy_c, sc_f[n_qs:], 36)
            block_a[same_key]["f1_dsp"][method_name] = m_same_res
            record_b("full", method_name, same_key, m_same_res["full"])
            record_b("full", method_name, cross_key, m_cross_full)
            print(f"  [F1:{method_name}] {same_key} full={m_same_res['full']['top1']*100:.2f}% | {cross_key} full={m_cross_full['top1']*100:.2f}%", flush=True)

    # ------------------------------------------------------------------
    # 2. Family 2: DL from Scratch (`cnn2d_stft`, `cnn1d_raw`)
    # ------------------------------------------------------------------
    f2_params: dict[str, Any] = {}
    for model_tag, frontend in [("cnn2d_stft", "stft"), ("cnn1d_raw", "raw1d")]:
        print(f"[F2] Scratch DL: {model_tag}...", flush=True)
        for src in ("table", "pillow"):
            dst_cross = "pillow" if src == "table" else "table"
            same_key, cross_key = f"{src}_to_{src}", f"{src}_to_{dst_cross}"
            X_both = np.concatenate([X_mbp[q_idx[src]], X_mbp[q_idx[dst_cross]]], axis=0)
            n_qs = len(q_idx[src])
            qy_s, qy_c = q_y[src], q_y[dst_cross]

            m_same_res = {}
            for k_str in [str(k) for k in k_shots]:
                dm_same, dm_cross = [], []
                for di, d in enumerate(tasks[src]["draws_by_k"][k_str][:r_heavy]):
                    si = np.asarray(d["support_indices"], dtype=np.int64)
                    sy = np.asarray(d["support_labels"], dtype=np.int64)
                    sc, _, p_info = train_and_eval_scratch_draw(
                        frontend, X_mbp[si], sy, X_both, 36, device,
                        seed=args.seed + di * 17 + int(k_str), epochs=scratch_epochs_k,
                    )
                    f2_params[model_tag] = p_info
                    dm_same.append(compute_classification_metrics(qy_s, sc[:n_qs], 36))
                    dm_cross.append(compute_classification_metrics(qy_c, sc[n_qs:], 36))
                m_same_res[k_str] = aggregate_draws(dm_same)
                print(
                    f"  [F2:{model_tag}] {same_key} k={k_str}: top1={m_same_res[k_str]['top1']['mean']*100:.2f}% "
                    f"(cross={aggregate_draws(dm_cross)['top1']['mean']*100:.2f}%)",
                    flush=True,
                )
                if k_str == "20":
                    record_b("k20", model_tag, same_key, m_same_res[k_str])
                    record_b("k20", model_tag, cross_key, aggregate_draws(dm_cross))

            # Full support
            sc_f, _, p_info = train_and_eval_scratch_draw(
                frontend, X_mbp[full_s_idx[src]], full_s_y[src], X_both, 36, device,
                seed=args.seed + 555, epochs=scratch_epochs_full,
            )
            f2_params[model_tag] = p_info
            m_same_res["full"] = compute_classification_metrics(qy_s, sc_f[:n_qs], 36)
            m_cross_full = compute_classification_metrics(qy_c, sc_f[n_qs:], 36)
            block_a[same_key]["f2_scratch"][model_tag] = m_same_res
            record_b("full", model_tag, same_key, m_same_res["full"])
            record_b("full", model_tag, cross_key, m_cross_full)
            print(f"  [F2:{model_tag}] {same_key} full={m_same_res['full']['top1']*100:.2f}% | {cross_key} full={m_cross_full['top1']*100:.2f}%", flush=True)

    # ------------------------------------------------------------------
    # 3. Family 3: Frozen SSL (`BEATs_iter3+`, 16 kHz)
    # ------------------------------------------------------------------
    print("[F3] Extracting BEATs_iter3+ embeddings on mbp_pro support+query...", flush=True)
    beats_ext = get_ssl_extractor("beats", cache_dir=args.cache_dir)
    beats_params = count_parameters(beats_ext)
    E_sq_beats = extract_ssl_embeddings(beats_ext, X_mbp[sq_idx], device=device, batch_size=64)
    del beats_ext
    if device.type == "cuda":
        torch.cuda.empty_cache()

    for src in ("table", "pillow"):
        dst_cross = "pillow" if src == "table" else "table"
        same_key, cross_key = f"{src}_to_{src}", f"{src}_to_{dst_cross}"
        qi_s, qi_c = to_loc(q_idx[src]), to_loc(q_idx[dst_cross])
        qy_s, qy_c = q_y[src], q_y[dst_cross]

        beats_out: dict[str, Any] = {"cosine_proto": {}, "cosine_linear_probe": {}}
        for k_str in [str(k) for k in k_shots]:
            mp_s, ml_s, mp_c, ml_c = [], [], [], []
            c_reg = 5.0 if int(k_str) == 1 else 10.0
            for d in tasks[src]["draws_by_k"][k_str]:
                si = to_loc(d["support_indices"])
                sy = np.asarray(d["support_labels"], dtype=np.int64)
                mp_s.append(compute_classification_metrics(qy_s, cosine_proto_from_embs(E_sq_beats[si], sy, E_sq_beats[qi_s], 36), 36))
                ml_s.append(compute_classification_metrics(qy_s, cosine_linear_probe_scores(E_sq_beats[si], sy, E_sq_beats[qi_s], 36, C=c_reg), 36))
                if k_str == "20":
                    mp_c.append(compute_classification_metrics(qy_c, cosine_proto_from_embs(E_sq_beats[si], sy, E_sq_beats[qi_c], 36), 36))
                    ml_c.append(compute_classification_metrics(qy_c, cosine_linear_probe_scores(E_sq_beats[si], sy, E_sq_beats[qi_c], 36, C=c_reg), 36))
            beats_out["cosine_proto"][k_str] = aggregate_draws(mp_s)
            beats_out["cosine_linear_probe"][k_str] = aggregate_draws(ml_s)
            if k_str == "20":
                record_b("k20", "beats_16khz__cosine_proto", same_key, beats_out["cosine_proto"]["20"])
                record_b("k20", "beats_16khz__cosine_proto", cross_key, aggregate_draws(mp_c))
                record_b("k20", "beats_16khz__cosine_linear_probe", same_key, beats_out["cosine_linear_probe"]["20"])
                record_b("k20", "beats_16khz__cosine_linear_probe", cross_key, aggregate_draws(ml_c))

        si_f, sy_f = to_loc(full_s_idx[src]), full_s_y[src]
        beats_out["cosine_proto"]["full"] = compute_classification_metrics(qy_s, cosine_proto_from_embs(E_sq_beats[si_f], sy_f, E_sq_beats[qi_s], 36), 36)
        beats_out["cosine_linear_probe"]["full"] = compute_classification_metrics(qy_s, cosine_linear_probe_scores(E_sq_beats[si_f], sy_f, E_sq_beats[qi_s], 36, C=10.0), 36)
        cross_proto_full = compute_classification_metrics(qy_c, cosine_proto_from_embs(E_sq_beats[si_f], sy_f, E_sq_beats[qi_c], 36), 36)
        cross_probe_full = compute_classification_metrics(qy_c, cosine_linear_probe_scores(E_sq_beats[si_f], sy_f, E_sq_beats[qi_c], 36, C=10.0), 36)

        block_a[same_key]["f3_ssl"]["beats_16khz"] = beats_out
        record_b("full", "beats_16khz__cosine_proto", same_key, beats_out["cosine_proto"]["full"])
        record_b("full", "beats_16khz__cosine_proto", cross_key, cross_proto_full)
        record_b("full", "beats_16khz__cosine_linear_probe", same_key, beats_out["cosine_linear_probe"]["full"])
        record_b("full", "beats_16khz__cosine_linear_probe", cross_key, cross_probe_full)
        print(
            f"  [F3:BEATs] {same_key} full probe={beats_out['cosine_linear_probe']['full']['top1']*100:.2f}% | "
            f"{cross_key}={cross_probe_full['top1']*100:.2f}%",
            flush=True,
        )

    # ------------------------------------------------------------------
    # 4. Family 4: Pretrained Phase 4 Metric Encoders (ZERO pretraining)
    # ------------------------------------------------------------------
    f4_ckpts: dict[str, dict[str, Any]] = {}
    best_diag: dict[str, dict[str, Any]] = {
        "table_to_table": {"best_top1": -1.0, "best_model": "", "confusion": None, "per_key_accuracy": None, "lora_full_neighbor_rates": {}},
        "pillow_to_pillow": {"best_top1": -1.0, "best_model": "", "confusion": None, "per_key_accuracy": None, "lora_full_neighbor_rates": {}},
    }
    lora_k_list = [str(k) for k in k_shots if k >= 10]  # [10, 20] (or [20] in smoke)

    for run_name, label in F4_RUNS:
        ckpt_path = args.ckpt_dir / run_name / "checkpoint.pt"
        if not ckpt_path.exists():
            raise FileNotFoundError(f"Missing Phase 4 checkpoint: {ckpt_path}")
        ck = torch.load(ckpt_path, map_location="cpu", weights_only=False)
        enc = build_encoder(frontend=ck["frontend"], emb_dim=int(ck["emb_dim"])).to(device)
        enc.load_state_dict(ck["encoder"])
        enc.eval()

        p_info = count_parameters(enc)
        c_meta = {
            "run_name": run_name,
            "label": label,
            "frontend": ck["frontend"],
            "emb_dim": int(ck["emb_dim"]),
            "objective": ck.get("objective", "supcon"),
            "anti_leakage": bool(ck.get("anti_leakage", True)),
            "pretrain_step": int(ck.get("step", -1)),
            "params": p_info,
        }
        f4_ckpts[run_name] = c_meta
        print(f"[F4:{run_name}] Loaded checkpoint (frontend={ck['frontend']}, step={c_meta['pretrain_step']}, anti_leak={c_meta['anti_leakage']})", flush=True)

        # Extract frozen embeddings for sq_idx once
        E_sq = encode_waveforms(enc, X_mbp[sq_idx], device=device)

        for src in ("table", "pillow"):
            dst_cross = "pillow" if src == "table" else "table"
            same_key, cross_key = f"{src}_to_{src}", f"{src}_to_{dst_cross}"
            qi_s, qi_c = to_loc(q_idx[src]), to_loc(q_idx[dst_cross])
            qy_s, qy_c = q_y[src], q_y[dst_cross]

            m_out: dict[str, Any] = {
                "meta": c_meta,
                "cosine_proto": {},
                "cosine_linear_probe": {},
                "lora_ft": {},
            }

            # Frozen probes across k_shots (R=10)
            for k_str in [str(k) for k in k_shots]:
                mp_s, ml_s, mp_c, ml_c = [], [], [], []
                c_reg = 5.0 if int(k_str) == 1 else 10.0
                for d in tasks[src]["draws_by_k"][k_str]:
                    si = to_loc(d["support_indices"])
                    sy = np.asarray(d["support_labels"], dtype=np.int64)
                    mp_s.append(compute_classification_metrics(qy_s, cosine_proto_from_embs(E_sq[si], sy, E_sq[qi_s], 36), 36))
                    ml_s.append(compute_classification_metrics(qy_s, cosine_linear_probe_scores(E_sq[si], sy, E_sq[qi_s], 36, C=c_reg), 36))
                    if k_str == "20":
                        mp_c.append(compute_classification_metrics(qy_c, cosine_proto_from_embs(E_sq[si], sy, E_sq[qi_c], 36), 36))
                        ml_c.append(compute_classification_metrics(qy_c, cosine_linear_probe_scores(E_sq[si], sy, E_sq[qi_c], 36, C=c_reg), 36))
                m_out["cosine_proto"][k_str] = aggregate_draws(mp_s)
                m_out["cosine_linear_probe"][k_str] = aggregate_draws(ml_s)
                if k_str == "20":
                    record_b("k20", f"{run_name}__cosine_proto", same_key, m_out["cosine_proto"]["20"])
                    record_b("k20", f"{run_name}__cosine_proto", cross_key, aggregate_draws(mp_c))
                    record_b("k20", f"{run_name}__cosine_linear_probe", same_key, m_out["cosine_linear_probe"]["20"])
                    record_b("k20", f"{run_name}__cosine_linear_probe", cross_key, aggregate_draws(ml_c))

            # Full-support frozen probes
            si_f, sy_f = to_loc(full_s_idx[src]), full_s_y[src]
            m_out["cosine_proto"]["full"] = compute_classification_metrics(qy_s, cosine_proto_from_embs(E_sq[si_f], sy_f, E_sq[qi_s], 36), 36)
            m_out["cosine_linear_probe"]["full"] = compute_classification_metrics(qy_s, cosine_linear_probe_scores(E_sq[si_f], sy_f, E_sq[qi_s], 36, C=10.0), 36)
            record_b("full", f"{run_name}__cosine_proto", same_key, m_out["cosine_proto"]["full"])
            record_b("full", f"{run_name}__cosine_proto", cross_key, compute_classification_metrics(qy_c, cosine_proto_from_embs(E_sq[si_f], sy_f, E_sq[qi_c], 36), 36))
            record_b("full", f"{run_name}__cosine_linear_probe", same_key, m_out["cosine_linear_probe"]["full"])
            record_b("full", f"{run_name}__cosine_linear_probe", cross_key, compute_classification_metrics(qy_c, cosine_linear_probe_scores(E_sq[si_f], sy_f, E_sq[qi_c], 36, C=10.0), 36))

            # LoRA fine-tuning at k >= 10 (R=5) + full support
            X_both_q = np.concatenate([X_mbp[q_idx[src]], X_mbp[q_idx[dst_cross]]], axis=0)
            n_qs = len(q_idx[src])
            for k_str in lora_k_list:
                dm_same, dm_cross = [], []
                for di, d in enumerate(tasks[src]["draws_by_k"][k_str][:r_heavy]):
                    si = np.asarray(d["support_indices"], dtype=np.int64)
                    sy = np.asarray(d["support_labels"], dtype=np.int64)
                    sc, _ = lora_adapt_and_eval_draw(
                        enc, X_mbp[si], sy, X_both_q, 36, device,
                        epochs=lora_epochs, seed=args.seed + di * 31 + int(k_str),
                    )
                    dm_same.append(compute_classification_metrics(qy_s, sc[:n_qs], 36))
                    dm_cross.append(compute_classification_metrics(qy_c, sc[n_qs:], 36))
                m_out["lora_ft"][k_str] = aggregate_draws(dm_same)
                print(
                    f"  [F4:{run_name}] {same_key} lora k={k_str}: top1={m_out['lora_ft'][k_str]['top1']['mean']*100:.2f}%",
                    flush=True,
                )
                if k_str == "20":
                    record_b("k20", f"{run_name}__lora_ft", same_key, m_out["lora_ft"]["20"])
                    record_b("k20", f"{run_name}__lora_ft", cross_key, aggregate_draws(dm_cross))

            sc_lora_f, _ = lora_adapt_and_eval_draw(
                enc, X_mbp[full_s_idx[src]], full_s_y[src], X_both_q, 36, device,
                epochs=lora_epochs, seed=args.seed + 101,
            )
            m_out["lora_ft"]["full"] = compute_classification_metrics(qy_s, sc_lora_f[:n_qs], 36)
            m_cross_lora_f = compute_classification_metrics(qy_c, sc_lora_f[n_qs:], 36)
            record_b("full", f"{run_name}__lora_ft", same_key, m_out["lora_ft"]["full"])
            record_b("full", f"{run_name}__lora_ft", cross_key, m_cross_lora_f)

            # Diagnostics: QWERTY neighbor locality + best model confusion/per-key accuracy
            pred_s_f = np.argmax(sc_lora_f[:n_qs], axis=1)
            cm_lora = confusion_matrix_dict(qy_s, pred_s_f, tasks[src]["classes"])
            best_diag[same_key]["lora_full_neighbor_rates"][run_name] = {
                "top1": m_out["lora_ft"]["full"]["top1"],
                "total_errors": cm_lora["total_errors"],
                "total_samples": cm_lora["total_samples"],
                "neighbor_le_1p5_error_rate": cm_lora["neighbor_le_1p5_error_rate"],
                "mean_error_qwerty_dist": cm_lora["mean_error_qwerty_dist"],
            }
            if m_out["lora_ft"]["full"]["top1"] > best_diag[same_key]["best_top1"]:
                best_diag[same_key]["best_top1"] = m_out["lora_ft"]["full"]["top1"]
                best_diag[same_key]["best_model"] = f"{run_name}__lora_ft"
                best_diag[same_key]["confusion"] = cm_lora
                best_diag[same_key]["per_key_accuracy"] = per_key_accuracy(qy_s, pred_s_f, tasks[src]["classes"])

            block_a[same_key]["f4_ours"][run_name] = m_out
            print(
                f"  [F4:{run_name}] {same_key}: proto_full={m_out['cosine_proto']['full']['top1']*100:.1f}% "
                f"probe_full={m_out['cosine_linear_probe']['full']['top1']*100:.1f}% "
                f"lora_full={m_out['lora_ft']['full']['top1']*100:.1f}% | cross_lora={m_cross_lora_f['top1']*100:.1f}%",
                flush=True,
            )

        del enc
        if device.type == "cuda":
            torch.cuda.empty_cache()

    for same_key in ("table_to_table", "pillow_to_pillow"):
        block_a[same_key]["diagnostics"] = best_diag[same_key]

    # ------------------------------------------------------------------
    # Compute explicit Block B cross-surface deltas & Acoustic PSD
    # ------------------------------------------------------------------
    block_b_deltas: dict[str, dict[str, Any]] = {}
    for k_tag in ("k20", "full"):
        block_b_deltas[k_tag] = {}
        for model_key, pairs in block_b_store[k_tag].items():
            def _t1(d: dict[str, Any]) -> float:
                return float(d["top1"]["mean"] if isinstance(d["top1"], dict) else d["top1"])
            t2t = _t1(pairs["table_to_table"])
            t2p = _t1(pairs["table_to_pillow"])
            p2p = _t1(pairs["pillow_to_pillow"])
            p2t = _t1(pairs["pillow_to_table"])
            block_b_deltas[k_tag][model_key] = {
                **pairs,
                "delta_table_to_pillow_top1": round(t2p - t2t, 6),
                "delta_pillow_to_table_top1": round(p2t - p2p, 6),
                "mean_cross_delta_top1": round(0.5 * ((t2p - t2t) + (p2t - p2p)), 6),
            }

    print("[Block B] Computing matched-key acoustic PSD & band energy ratios (table vs pillow)...", flush=True)
    psd_summary, psd_curves = compute_psd_surface_analysis(mbp_df, X_mbp)

    # ------------------------------------------------------------------
    # 5. Block C: Continuous Monkeytype (table & pillow) + Air->Pro 0-shot
    # ------------------------------------------------------------------
    print("[Block C] Evaluating 27-class Monkeytype decoding (4 surface pairs)...", flush=True)
    mt_transcripts = {
        s: json.loads((args.mbp_dir / f"monkeytype_transcript_{s}.json").read_text())
        for s in ("table", "pillow")
    }
    mt_specs = {s: build_monkeytype_spec(mbp_df, s, mt_transcripts[s]) for s in ("table", "pillow")}
    mt_results: dict[str, Any] = {}

    # C1. Classic DSP baseline (combined_dsp hpf_wiener + logistic)
    for src in ("table", "pillow"):
        dst_cross = "pillow" if src == "table" else "table"
        si = np.asarray(mt_specs[src]["full_support_indices"], dtype=np.int64)
        sy = np.asarray(mt_specs[src]["full_support_labels"], dtype=np.int64)
        qi_s = np.asarray(mt_specs[src]["sequence_indices"], dtype=np.int64)
        qi_c = np.asarray(mt_specs[dst_cross]["sequence_indices"], dtype=np.int64)

        W_cat = hpf_wiener_batch(np.concatenate([X_mbp[si], X_mbp[qi_s], X_mbp[qi_c]], axis=0))
        F_cat = extract_dsp_features(W_cat, mel_fb)["combined_dsp"]
        ns, nqs = len(si), len(qi_s)
        sc = linear_classifier_scores("logistic", F_cat[:ns], sy, F_cat[ns:], mt_specs[src]["n_classes"], seed=args.seed)

        for dst, sl, qy in [
            (src, sc[:nqs], np.asarray(mt_specs[src]["sequence_labels"], dtype=np.int64)),
            (dst_cross, sc[nqs:], np.asarray(mt_specs[dst_cross]["sequence_labels"], dtype=np.int64)),
        ]:
            pkey = f"{src}_to_{dst}"
            mt_results.setdefault("combined_dsp__hpf_wiener_logistic", {})[pkey] = {
                "char_metrics": compute_classification_metrics(qy, sl, mt_specs[dst]["n_classes"]),
                "decoding": evaluate_monkeytype_decoding(sl, mt_specs[dst], wordlists_js=args.wordlists, temperature=1.0),
            }

    # C2. F4 CQT-120 & Mel-128 + LoRA on Monkeytype + Air->Pro 0-shot negative control
    m2_sup_df = m2_df[(m2_df["split"] == "support") & (m2_df["matched"] == True) & (m2_df["in_36key_core"] == True)]
    m2_qry_df = m2_df[(m2_df["split"] == "query") & (m2_df["matched"] == True) & (m2_df["in_36key_core"] == True)]
    c2i_36 = {c: i for i, c in enumerate(CORE_36)}
    m2_si = m2_sup_df.index.to_numpy(dtype=np.int64)
    m2_sy = np.asarray([c2i_36[k] for k in m2_sup_df["key_label"].tolist()], dtype=np.int64)
    m2_qi = m2_qry_df.index.to_numpy(dtype=np.int64)
    m2_qy = np.asarray([c2i_36[k] for k in m2_qry_df["key_label"].tolist()], dtype=np.int64)

    air_to_pro_results: dict[str, Any] = {"uniform_chance": round(1.0 / 36.0, 6), "models": {}}

    for run_name in ("ablation_front_cqt", "ablation_front_mel"):
        ck = torch.load(args.ckpt_dir / run_name / "checkpoint.pt", map_location="cpu", weights_only=False)
        enc = build_encoder(frontend=ck["frontend"], emb_dim=int(ck["emb_dim"])).to(device)
        enc.load_state_dict(ck["encoder"])
        enc.eval()

        # Monkeytype LoRA (adapt once per support surface, evaluate same + cross Monkeytype sequences)
        mkey = f"{run_name}__lora_ft"
        mt_results[mkey] = {}
        for src in ("table", "pillow"):
            dst_cross = "pillow" if src == "table" else "table"
            si = np.asarray(mt_specs[src]["full_support_indices"], dtype=np.int64)
            sy = np.asarray(mt_specs[src]["full_support_labels"], dtype=np.int64)
            qi_s = np.asarray(mt_specs[src]["sequence_indices"], dtype=np.int64)
            qi_c = np.asarray(mt_specs[dst_cross]["sequence_indices"], dtype=np.int64)
            X_both_mt = np.concatenate([X_mbp[qi_s], X_mbp[qi_c]], axis=0)
            nqs = len(qi_s)
            sc_mt, _ = lora_adapt_and_eval_draw(
                enc, X_mbp[si], sy, X_both_mt, mt_specs[src]["n_classes"], device,
                epochs=lora_epochs, seed=args.seed + 99,
            )
            for dst, sl, qy in [
                (src, sc_mt[:nqs], np.asarray(mt_specs[src]["sequence_labels"], dtype=np.int64)),
                (dst_cross, sc_mt[nqs:], np.asarray(mt_specs[dst_cross]["sequence_labels"], dtype=np.int64)),
            ]:
                pkey = f"{src}_to_{dst}"
                mt_results[mkey][pkey] = {
                    "char_metrics": compute_classification_metrics(qy, sl, mt_specs[dst]["n_classes"]),
                    "decoding": evaluate_monkeytype_decoding(sl, mt_specs[dst], wordlists_js=args.wordlists, temperature=1.4),
                }
                dec = mt_results[mkey][pkey]["decoding"]
                print(
                    f"  [Monkeytype:{mkey}] {pkey}: char_top1={mt_results[mkey][pkey]['char_metrics']['top1']*100:.1f}% | "
                    f"openDict CER={dec['beam_open_dict_lm']['cer']*100:.1f}% WER={dec['beam_open_dict_lm']['wer']*100:.1f}%",
                    flush=True,
                )

        # Air -> Pro 0-shot negative control
        print(f"[Block C] Air->Pro 0-shot control: {run_name}...", flush=True)
        E_m2_s = encode_waveforms(enc, X_m2[m2_si], device=device)
        E_m2_q = encode_waveforms(enc, X_m2[m2_qi], device=device)
        E_pro_tq = encode_waveforms(enc, X_mbp[q_idx["table"]], device=device)
        E_pro_pq = encode_waveforms(enc, X_mbp[q_idx["pillow"]], device=device)

        X_all_q = np.concatenate([X_m2[m2_qi], X_mbp[q_idx["table"]], X_mbp[q_idx["pillow"]]], axis=0)
        sc_lora_air, _ = lora_adapt_and_eval_draw(
            enc, X_m2[m2_si], m2_sy, X_all_q, 36, device,
            epochs=lora_epochs, seed=args.seed + 202,
        )
        n_m2q, n_ptq = len(m2_qi), len(q_idx["table"])

        a2p_m = {
            "cosine_proto": {
                "m2_air_query": compute_classification_metrics(m2_qy, cosine_proto_from_embs(E_m2_s, m2_sy, E_m2_q, 36), 36),
                "mbp_pro_table_query": compute_classification_metrics(q_y["table"], cosine_proto_from_embs(E_m2_s, m2_sy, E_pro_tq, 36), 36),
                "mbp_pro_pillow_query": compute_classification_metrics(q_y["pillow"], cosine_proto_from_embs(E_m2_s, m2_sy, E_pro_pq, 36), 36),
            },
            "cosine_linear_probe": {
                "m2_air_query": compute_classification_metrics(m2_qy, cosine_linear_probe_scores(E_m2_s, m2_sy, E_m2_q, 36, C=10.0), 36),
                "mbp_pro_table_query": compute_classification_metrics(q_y["table"], cosine_linear_probe_scores(E_m2_s, m2_sy, E_pro_tq, 36, C=10.0), 36),
                "mbp_pro_pillow_query": compute_classification_metrics(q_y["pillow"], cosine_linear_probe_scores(E_m2_s, m2_sy, E_pro_pq, 36, C=10.0), 36),
            },
            "lora_ft": {
                "m2_air_query": compute_classification_metrics(m2_qy, sc_lora_air[:n_m2q], 36),
                "mbp_pro_table_query": compute_classification_metrics(q_y["table"], sc_lora_air[n_m2q : n_m2q + n_ptq], 36),
                "mbp_pro_pillow_query": compute_classification_metrics(q_y["pillow"], sc_lora_air[n_m2q + n_ptq :], 36),
            },
        }
        air_to_pro_results["models"][run_name] = a2p_m
        print(
            f"  [Air->Pro:{run_name}] m2_air={a2p_m['lora_ft']['m2_air_query']['top1']*100:.1f}% | "
            f"mbp_table={a2p_m['lora_ft']['mbp_pro_table_query']['top1']*100:.2f}% | "
            f"mbp_pillow={a2p_m['lora_ft']['mbp_pro_pillow_query']['top1']*100:.2f}%",
            flush=True,
        )

        del enc
        if device.type == "cuda":
            torch.cuda.empty_cache()

    elapsed = round(time.time() - t0, 2)
    results_payload = {
        "metadata": {
            "seed": args.seed,
            "smoke": args.smoke,
            "device": str(device),
            "gpu_name": gpu_name,
            "k_shots": k_shots,
            "r_fast": r_fast,
            "r_heavy": r_heavy,
            "epochs": {"lora_ft": lora_epochs, "scratch_k": scratch_epochs_k, "scratch_full": scratch_epochs_full},
            "mbp_pro_counts": {
                "table_support": len(full_s_idx["table"]),
                "table_query": len(q_idx["table"]),
                "pillow_support": len(full_s_idx["pillow"]),
                "pillow_query": len(q_idx["pillow"]),
            },
            "m2_air_counts": {
                "support": len(m2_si),
                "query": len(m2_qi),
            },
            "model_params": {
                "f2_scratch": f2_params,
                "f3_beats": beats_params,
                "f4_ours": {k: v["params"] for k, v in f4_ckpts.items()},
            },
            "f4_checkpoints": f4_ckpts,
        },
        "block_a_same_surface": block_a,
        "block_b_surface_shift": {
            "conditions": block_b_deltas,
            "psd_summary": psd_summary,
        },
        "block_c_monkeytype_and_zero_shot": {
            "monkeytype": {
                "prompts_summary": {
                    s: {
                        "n_prompts": mt_specs[s]["n_prompts"],
                        "n_total_prompts": mt_specs[s]["n_total_prompts"],
                        "n_chars": mt_specs[s]["n_chars"],
                        "n_words": mt_specs[s]["n_words"],
                        "support_size": len(mt_specs[s]["full_support_indices"]),
                    }
                    for s in ("table", "pillow")
                },
                "models": mt_results,
            },
            "air_to_pro_zero_shot": air_to_pro_results,
        },
        "elapsed_sec": elapsed,
    }

    args.out_results.parent.mkdir(parents=True, exist_ok=True)
    args.out_psd.parent.mkdir(parents=True, exist_ok=True)
    args.out_results.write_text(json.dumps(results_payload, indent=2) + "\n")
    args.out_psd.write_text(json.dumps(psd_curves, indent=2) + "\n")
    print(f"MBP_PRO_EVAL_COMPLETE ({elapsed}s) -> {args.out_results} & {args.out_psd}", flush=True)


if __name__ == "__main__":
    main()
