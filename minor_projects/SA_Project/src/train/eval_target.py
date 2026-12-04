"""Unified Phase 4 target evaluator for metric encoders, naive-CE controls, and frozen SSL.

Evaluates any embedding representation across `episodes_v1.json`:
- Zero-train cosine prototypes (0 gradient steps)
- Cosine linear probe (regularized Logistic / Ridge on L2-normalized embeddings)
- Lightweight LoRA fine-tuning (at k=10, 20 for neural encoders)
- LODO held-out hardware (`kad_mech` + 3 SKAID multi-session devices)
- Synthetic babble/crowd SNR sweep (`clean, 15, 10, 5, 0 dB`, raw vs HPF+Wiener) + `pilot_taxi`
- Continuous `m2_air_monkeytype` decoding (raw argmax vs beam search + LM rescoring)
- Diagnostics export: QWERTY confusion matrix + 2D t-SNE embeddings (pre vs post LoRA)
"""

from __future__ import annotations

import copy
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from sklearn.linear_model import LogisticRegression, RidgeClassifier
from sklearn.manifold import TSNE

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.dsp_baselines import hpf_wiener_batch
from eval.metrics import (
    add_noise_at_snr,
    aggregate_draws,
    compute_classification_metrics,
    confusion_matrix_dict,
    load_corpus_arrays,
    load_episodes,
    synthesize_babble_noise,
)
from eval.monkeytype_decode import evaluate_monkeytype_decoding
from models.augment import AntiLeakageWaveformAugment
from models.encoders import build_encoder, count_parameters, inject_lora


@torch.no_grad()
def encode_waveforms(
    encoder: nn.Module,
    X: np.ndarray,
    device: torch.device,
    batch_size: int = 512,
    use_amp: bool = True,
) -> np.ndarray:
    """Extract L2-normalized embeddings (N, D) float32 from an encoder."""
    encoder = encoder.to(device).eval()
    outs = []
    use_bf16 = device.type == "cuda" and torch.cuda.get_device_capability(device)[0] >= 8
    amp_dtype = torch.bfloat16
    for i in range(0, len(X), batch_size):
        xb = torch.from_numpy(np.ascontiguousarray(X[i : i + batch_size], dtype=np.float32)).to(device, non_blocking=True)
        with torch.amp.autocast(device_type=device.type, dtype=amp_dtype, enabled=use_bf16):
            eb = encoder(xb)
        outs.append(eb.detach().cpu().float().numpy())
    E = np.concatenate(outs, axis=0).astype(np.float32)
    norms = np.maximum(np.linalg.norm(E, axis=1, keepdims=True), 1e-12)
    return (E / norms).astype(np.float32)


def cosine_proto_from_embs(E_sup: np.ndarray, y_sup: np.ndarray, E_qry: np.ndarray, n_classes: int) -> np.ndarray:
    protos = np.zeros((n_classes, E_sup.shape[1]), dtype=np.float64)
    for c in range(n_classes):
        m = y_sup == c
        if np.any(m):
            p = E_sup[m].mean(axis=0)
            protos[c] = p / max(float(np.linalg.norm(p)), 1e-12)
    return E_qry.astype(np.float64) @ protos.T


def cosine_linear_probe_scores(
    E_sup: np.ndarray,
    y_sup: np.ndarray,
    E_qry: np.ndarray,
    n_classes: int,
    C: float = 10.0,
    seed: int = 3025,
) -> np.ndarray:
    """L2-regularized multinomial logistic probe on L2-normalized embeddings (returns log-probs)."""
    # Scale unit-norm embeddings so C=10 behaves like calibrated cosine temperature ~10-20
    clf = LogisticRegression(C=C, max_iter=1000, random_state=seed)
    clf.fit(E_sup * 4.0, y_sup)
    lp = clf.predict_log_proba(E_qry * 4.0)
    if len(clf.classes_) == n_classes:
        return lp.astype(np.float64)
    full = np.full((len(E_qry), n_classes), -1e9, dtype=np.float64)
    for col_i, c in enumerate(clf.classes_):
        full[:, int(c)] = lp[:, col_i]
    return full


def ridge_probe_scores(E_sup: np.ndarray, y_sup: np.ndarray, E_qry: np.ndarray, n_classes: int) -> np.ndarray:
    clf = RidgeClassifier(alpha=1.0)
    clf.fit(E_sup, y_sup)
    dec = clf.decision_function(E_qry)
    if dec.ndim == 1:
        dec = np.stack([-dec, dec], axis=1)
    if len(clf.classes_) == n_classes:
        return dec.astype(np.float64)
    full = np.full((len(E_qry), n_classes), -1e9, dtype=np.float64)
    for col_i, c in enumerate(clf.classes_):
        full[:, int(c)] = dec[:, col_i]
    return full


def eval_embeddings_on_draws(
    E_all: np.ndarray,
    draws_by_k: dict[str, list[dict[str, Any]]],
    query_indices: list[int] | None,
    query_labels: list[int] | None,
    n_classes: int,
) -> dict[str, dict[str, Any]]:
    """Evaluate zero-train cosine prototypes and cosine linear probe across draws_by_k."""
    res: dict[str, dict[str, Any]] = {"cosine_proto": {}, "cosine_linear_probe": {}}
    for k_str, draws in draws_by_k.items():
        m_proto, m_probe = [], []
        for d in draws:
            s_i = np.asarray(d["support_indices"], dtype=np.int64)
            s_y = np.asarray(d["support_labels"], dtype=np.int64)
            q_i = np.asarray(d["query_indices"] if query_indices is None else query_indices, dtype=np.int64)
            q_y = np.asarray(d["query_labels"] if query_labels is None else query_labels, dtype=np.int64)

            sc_p = cosine_proto_from_embs(E_all[s_i], s_y, E_all[q_i], n_classes)
            m_proto.append(compute_classification_metrics(q_y, sc_p, n_classes))

            if int(k_str) == 1:
                # At k=1, regularized logistic on unit embeddings reduces closely to cosine proto,
                # still evaluate cleanly for complete table symmetry
                sc_l = cosine_linear_probe_scores(E_all[s_i], s_y, E_all[q_i], n_classes, C=5.0)
            else:
                sc_l = cosine_linear_probe_scores(E_all[s_i], s_y, E_all[q_i], n_classes, C=10.0)
            m_probe.append(compute_classification_metrics(q_y, sc_l, n_classes))

        res["cosine_proto"][k_str] = aggregate_draws(m_proto)
        res["cosine_linear_probe"][k_str] = aggregate_draws(m_probe)
    return res


def lora_adapt_and_eval_draw(
    base_encoder: nn.Module,
    X_sup: np.ndarray,
    y_sup: np.ndarray,
    X_qry: np.ndarray,
    n_classes: int,
    device: torch.device,
    rank: int = 8,
    epochs: int = 35,
    lr: float = 1.5e-3,
    seed: int = 3025,
    return_adapted_embs: bool = False,
) -> tuple[np.ndarray, np.ndarray | None]:
    """Copy encoder, inject LoRA adapters + prototype-initialized cosine head, adapt on k shots."""
    torch.manual_seed(seed)
    model = copy.deepcopy(base_encoder).to(device)
    lora_params = inject_lora(model, rank=rank, alpha=rank * 2.0)

    # Initialize cosine classifier weights from initial support prototypes (fast, stable convergence!)
    E_init = encode_waveforms(model, X_sup, device=device, batch_size=256)
    init_w = np.zeros((n_classes, E_init.shape[1]), dtype=np.float32)
    for c in range(n_classes):
        m = y_sup == c
        if np.any(m):
            p = E_init[m].mean(axis=0)
            init_w[c] = p / max(float(np.linalg.norm(p)), 1e-8)

    head_w = nn.Parameter(torch.from_numpy(init_w).to(device))
    scale = 18.0
    opt = torch.optim.AdamW([
        {"params": lora_params, "lr": lr, "weight_decay": 1e-3},
        {"params": [head_w], "lr": lr * 2.0, "weight_decay": 1e-4},
    ])
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs)
    aug = AntiLeakageWaveformAugment(anti_leakage=True, p_noise=0.5, snr_min_db=12.0, snr_max_db=28.0, p_eq=0.4, p_shift=0.7).to(device)

    Xs_t = torch.from_numpy(np.ascontiguousarray(X_sup, dtype=np.float32)).to(device)
    ys_t = torch.from_numpy(np.ascontiguousarray(y_sup, dtype=np.int64)).to(device)
    n_s = len(Xs_t)
    bs = min(128, n_s)
    use_bf16 = device.type == "cuda" and torch.cuda.get_device_capability(device)[0] >= 8

    for _ in range(epochs):
        model.train()
        # Keep BatchNorm running stats frozen during tiny-k adaptation so stats don't drift!
        for m in model.modules():
            if isinstance(m, (nn.BatchNorm1d, nn.BatchNorm2d)):
                m.eval()
        aug.train()
        perm = torch.randperm(n_s, device=device)
        for i in range(0, n_s, bs):
            idx = perm[i : i + bs]
            xb = aug(Xs_t[idx])
            yb = ys_t[idx]
            opt.zero_grad(set_to_none=True)
            with torch.amp.autocast(device_type=device.type, dtype=torch.bfloat16, enabled=use_bf16):
                emb = model(xb)
                W = F.normalize(head_w, p=2, dim=-1)
                logits = torch.matmul(emb, W.T) * scale
                loss = F.cross_entropy(logits, yb, label_smoothing=0.05)
            loss.backward()
            opt.step()
        sched.step()

    model.eval()
    E_q = encode_waveforms(model, X_qry, device=device, batch_size=256)
    W_np = F.normalize(head_w.detach(), p=2, dim=-1).cpu().numpy()
    scores = (E_q @ W_np.T) * scale
    return scores.astype(np.float64), (E_q if return_adapted_embs else None)


def evaluate_lora_on_task(
    base_encoder: nn.Module,
    X_all: np.ndarray,
    draws_by_k: dict[str, list[dict[str, Any]]],
    query_indices: list[int] | None,
    query_labels: list[int] | None,
    n_classes: int,
    device: torch.device,
    k_list: tuple[str, ...] = ("10", "20"),
    max_draws: int = 10,
    seed: int = 3025,
) -> tuple[dict[str, Any], np.ndarray | None, np.ndarray | None]:
    """Run LoRA adaptation at k=10, 20 and optionally return k=20 draw-0 query embeddings & preds."""
    out: dict[str, Any] = {}
    sample_embs = None
    sample_preds = None
    for k_str in k_list:
        if k_str not in draws_by_k:
            continue
        draws = draws_by_k[k_str][:max_draws]
        d_metrics = []
        for di, d in enumerate(draws):
            s_i = np.asarray(d["support_indices"], dtype=np.int64)
            s_y = np.asarray(d["support_labels"], dtype=np.int64)
            q_i = np.asarray(d["query_indices"] if query_indices is None else query_indices, dtype=np.int64)
            q_y = np.asarray(d["query_labels"] if query_labels is None else query_labels, dtype=np.int64)
            want_e = (k_str == "20" and di == 0)
            sc, e_q = lora_adapt_and_eval_draw(
                base_encoder, X_all[s_i], s_y, X_all[q_i], n_classes, device,
                seed=seed + di * 31 + int(k_str), return_adapted_embs=want_e,
            )
            d_metrics.append(compute_classification_metrics(q_y, sc, n_classes))
            if want_e:
                sample_embs = e_q
                sample_preds = np.argmax(sc, axis=1)
        out[k_str] = aggregate_draws(d_metrics)
    return out, sample_embs, sample_preds


def export_tsne_2d(E: np.ndarray, labels: list[str], seed: int = 3025) -> dict[str, Any]:
    """Project (N, D) embeddings to 2D via t-SNE for lightweight JSON poster plotting."""
    perp = min(30, max(5, len(E) // 10))
    coords = TSNE(n_components=2, perplexity=perp, init="pca", learning_rate="auto", random_state=seed).fit_transform(E)
    return {
        "n_points": int(len(E)),
        "labels": labels,
        "x": [round(float(v), 4) for v in coords[:, 0]],
        "y": [round(float(v), 4) for v in coords[:, 1]],
    }


def evaluate_encoder_full_suite(
    encoder: nn.Module,
    ckpt_meta: dict[str, Any],
    episodes_path: Path,
    target_dir: Path,
    device: torch.device,
    noise_bank_path: Path | None = None,
    wordlists_js: Path | None = None,
    run_lora: bool = True,
    run_snr: bool = True,
    run_monkeytype: bool = True,
    run_diagnostics: bool = True,
    lora_draws: int = 10,
) -> dict[str, Any]:
    """Full target evaluation suite on MacBook Air M2 (core36, pilot_taxi, SNR, Monkeytype, diagnostics)."""
    t0 = time.time()
    ep = load_episodes(episodes_path)
    _, X_tgt = load_corpus_arrays(target_dir, preload_ram=True)
    E_tgt = encode_waveforms(encoder, X_tgt, device=device)

    t_core = ep["tasks"]["m2_air_core36"]
    t_taxi = ep["tasks"]["m2_air_pilot_taxi"]

    res: dict[str, Any] = {
        "meta": ckpt_meta,
        "params": count_parameters(encoder),
        "episodes_version": ep["version"],
        "m2_air_core36": eval_embeddings_on_draws(
            E_tgt, t_core["draws_by_k"], t_core["query_indices"], t_core["query_labels"], t_core["n_classes"]
        ),
        "m2_air_pilot_taxi": eval_embeddings_on_draws(
            E_tgt, t_taxi["draws_by_k"], t_taxi["query_indices"], t_taxi["query_labels"], t_taxi["n_classes"]
        ),
    }

    # Full-support reference (zero-train proto + cosine linear probe)
    s_i = np.asarray(t_core["full_support_indices"], dtype=np.int64)
    s_y = np.asarray(t_core["full_support_labels"], dtype=np.int64)
    q_i = np.asarray(t_core["query_indices"], dtype=np.int64)
    q_y = np.asarray(t_core["query_labels"], dtype=np.int64)
    tx_i = np.asarray(t_taxi["query_indices"], dtype=np.int64)
    tx_y = np.asarray(t_taxi["query_labels"], dtype=np.int64)

    sc_q_proto = cosine_proto_from_embs(E_tgt[s_i], s_y, E_tgt[q_i], 36)
    sc_q_probe = cosine_linear_probe_scores(E_tgt[s_i], s_y, E_tgt[q_i], 36, C=10.0)
    sc_tx_proto = cosine_proto_from_embs(E_tgt[s_i], s_y, E_tgt[tx_i], 36)
    sc_tx_probe = cosine_linear_probe_scores(E_tgt[s_i], s_y, E_tgt[tx_i], 36, C=10.0)

    res["m2_air_core36_full_support"] = {
        "cosine_proto": compute_classification_metrics(q_y, sc_q_proto, 36),
        "cosine_linear_probe": compute_classification_metrics(q_y, sc_q_probe, 36),
    }
    res["m2_air_pilot_taxi_full_support"] = {
        "cosine_proto": compute_classification_metrics(tx_y, sc_tx_proto, 36),
        "cosine_linear_probe": compute_classification_metrics(tx_y, sc_tx_probe, 36),
    }

    # Also test HPF+Wiener denoised pilot_taxi transfer (zero retrain)
    X_taxi_wiener = hpf_wiener_batch(X_tgt[tx_i])
    E_taxi_wiener = encode_waveforms(encoder, X_taxi_wiener, device=device)
    sc_tx_w_proto = cosine_proto_from_embs(E_tgt[s_i], s_y, E_taxi_wiener, 36)
    sc_tx_w_probe = cosine_linear_probe_scores(E_tgt[s_i], s_y, E_taxi_wiener, 36, C=10.0)
    res["m2_air_pilot_taxi_wiener_full_support"] = {
        "cosine_proto": compute_classification_metrics(tx_y, sc_tx_w_proto, 36),
        "cosine_linear_probe": compute_classification_metrics(tx_y, sc_tx_w_probe, 36),
    }

    # LoRA fine-tuning at k=10, 20
    adapted_embs = None
    adapted_preds = None
    if run_lora:
        lora_res, adapted_embs, adapted_preds = evaluate_lora_on_task(
            encoder, X_tgt, t_core["draws_by_k"], t_core["query_indices"], t_core["query_labels"],
            t_core["n_classes"], device=device, k_list=("10", "20"), max_draws=lora_draws, seed=ep["seed"],
        )
        res["m2_air_core36"]["lora_ft"] = lora_res
        # Also full-support LoRA on query + pilot_taxi
        sc_q_lora_full, _ = lora_adapt_and_eval_draw(encoder, X_tgt[s_i], s_y, X_tgt[q_i], 36, device, seed=ep["seed"])
        sc_tx_lora_full, _ = lora_adapt_and_eval_draw(encoder, X_tgt[s_i], s_y, X_tgt[tx_i], 36, device, seed=ep["seed"])
        res["m2_air_core36_full_support"]["lora_ft"] = compute_classification_metrics(q_y, sc_q_lora_full, 36)
        res["m2_air_pilot_taxi_full_support"]["lora_ft"] = compute_classification_metrics(tx_y, sc_tx_lora_full, 36)

    # Synthetic Babble SNR sweep (clean, 15, 10, 5, 0 dB; raw vs HPF+Wiener)
    if run_snr:
        noise_bank = np.load(noise_bank_path) if noise_bank_path and noise_bank_path.exists() else None
        rng_snr = np.random.default_rng(ep["seed"] + 77)
        q_noise = synthesize_babble_noise(len(q_i), X_tgt.shape[1], rng_snr, noise_bank)
        res["m2_air_snr_sweep"] = {}
        for snr_lbl, snr_val in [("clean", None), ("15dB", 15.0), ("10dB", 10.0), ("5dB", 5.0), ("0dB", 0.0)]:
            Wq_raw = X_tgt[q_i] if snr_val is None else add_noise_at_snr(X_tgt[q_i], q_noise, snr_val)
            Wq_mit = hpf_wiener_batch(Wq_raw)
            Eq_raw = encode_waveforms(encoder, Wq_raw, device=device)
            Eq_mit = encode_waveforms(encoder, Wq_mit, device=device)
            res["m2_air_snr_sweep"][snr_lbl] = {}
            for prep, Eq in [("raw", Eq_raw), ("hpf_wiener", Eq_mit)]:
                res["m2_air_snr_sweep"][snr_lbl][prep] = {}
                for k_str in ["5", "10", "20"]:
                    mp, ml = [], []
                    for d in t_core["draws_by_k"][k_str]:
                        si = np.asarray(d["support_indices"], dtype=np.int64)
                        sy = np.asarray(d["support_labels"], dtype=np.int64)
                        mp.append(compute_classification_metrics(q_y, cosine_proto_from_embs(E_tgt[si], sy, Eq, 36), 36))
                        ml.append(compute_classification_metrics(q_y, cosine_linear_probe_scores(E_tgt[si], sy, Eq, 36, C=10.0), 36))
                    res["m2_air_snr_sweep"][snr_lbl][prep][f"k{k_str}__cosine_proto"] = aggregate_draws(mp)
                    res["m2_air_snr_sweep"][snr_lbl][prep][f"k{k_str}__cosine_linear_probe"] = aggregate_draws(ml)

    # Continuous Monkeytype decoding (27 classes: a-z + space)
    if run_monkeytype:
        t_mt = ep["tasks"]["m2_air_monkeytype"]
        mt_si = np.asarray(t_mt["full_support_indices"], dtype=np.int64)
        mt_sy = np.asarray(t_mt["full_support_labels"], dtype=np.int64)
        mt_qi = np.asarray(t_mt["sequence_indices"], dtype=np.int64)
        mt_qy = np.asarray(t_mt["sequence_labels"], dtype=np.int64)

        # Evaluate both zero-train cosine probe and LoRA-adapted 27-class posteriors
        mt_probe_lp = cosine_linear_probe_scores(E_tgt[mt_si], mt_sy, E_tgt[mt_qi], t_mt["n_classes"], C=10.0)
        res["m2_air_monkeytype"] = {
            "cosine_linear_probe_full": {
                "char_metrics": compute_classification_metrics(mt_qy, mt_probe_lp, t_mt["n_classes"]),
                "decoding": evaluate_monkeytype_decoding(mt_probe_lp, t_mt, wordlists_js=wordlists_js, temperature=1.0),
            }
        }
        if run_lora:
            mt_lora_logits, _ = lora_adapt_and_eval_draw(
                encoder, X_tgt[mt_si], mt_sy, X_tgt[mt_qi], t_mt["n_classes"], device, seed=ep["seed"] + 99,
            )
            res["m2_air_monkeytype"]["lora_ft_full"] = {
                "char_metrics": compute_classification_metrics(mt_qy, mt_lora_logits, t_mt["n_classes"]),
                "decoding": evaluate_monkeytype_decoding(mt_lora_logits, t_mt, wordlists_js=wordlists_js, temperature=1.4),
            }
        # Also evaluate k=10 few-shot Monkeytype decoding
        d0_k10 = t_mt["draws_by_k"]["10"][0]
        si10 = np.asarray(d0_k10["support_indices"], dtype=np.int64)
        sy10 = np.asarray(d0_k10["support_labels"], dtype=np.int64)
        mt_k10_lp = cosine_linear_probe_scores(E_tgt[si10], sy10, E_tgt[mt_qi], t_mt["n_classes"], C=10.0)
        res["m2_air_monkeytype"]["cosine_linear_probe_k10"] = {
            "char_metrics": compute_classification_metrics(mt_qy, mt_k10_lp, t_mt["n_classes"]),
            "decoding": evaluate_monkeytype_decoding(mt_k10_lp, t_mt, wordlists_js=wordlists_js, temperature=1.0),
        }

    # Diagnostics: confusion matrices + pre/post adaptation t-SNE
    if run_diagnostics:
        q_lbl_names = [t_core["classes"][int(y)] for y in q_y]
        res["diagnostics"] = {
            "confusion_cosine_proto_full": confusion_matrix_dict(q_y, np.argmax(sc_q_proto, axis=1), t_core["classes"]),
            "confusion_cosine_probe_full": confusion_matrix_dict(q_y, np.argmax(sc_q_probe, axis=1), t_core["classes"]),
            "tsne_pre_adapt": export_tsne_2d(E_tgt[q_i], q_lbl_names, seed=ep["seed"]),
        }
        if adapted_embs is not None and adapted_preds is not None:
            res["diagnostics"]["confusion_lora_k20_draw0"] = confusion_matrix_dict(q_y, adapted_preds, t_core["classes"])
            res["diagnostics"]["tsne_post_lora_k20"] = export_tsne_2d(adapted_embs, q_lbl_names, seed=ep["seed"])

    res["eval_elapsed_sec"] = round(time.time() - t0, 2)
    return res


def evaluate_encoder_on_lodo_device(
    encoder: nn.Module,
    ckpt_meta: dict[str, Any],
    episodes_path: Path,
    pretrain_dir: Path,
    device_key: str,
    device: torch.device,
    run_lora: bool = True,
    lora_draws: int = 5,
) -> dict[str, Any]:
    """Evaluate a LODO encoder strictly on its held-out public device."""
    t0 = time.time()
    ep = load_episodes(episodes_path)
    spec = ep["tasks"]["lodo"][device_key]
    pre_df, X_pre = load_corpus_arrays(pretrain_dir, preload_ram=True)
    dev_mask = (pre_df["device_id"] == spec["held_out_device_id"]).to_numpy()
    dev_global_idx = np.flatnonzero(dev_mask)
    g2l = {int(g): int(l) for l, g in enumerate(dev_global_idx)}

    W_dev = X_pre[dev_global_idx]
    E_dev = encode_waveforms(encoder, W_dev, device=device)

    out: dict[str, Any] = {
        "meta": ckpt_meta,
        "lodo_device": device_key,
        "held_out_device_id": spec["held_out_device_id"],
        "hardware_type": spec["hardware_type"],
        "protocol": spec["protocol"],
        "results": {},
    }

    if device_key == "kad_mech":
        local_draws = {
            k_str: [
                {
                    "draw_id": d["draw_id"],
                    "support_indices": [g2l[i] for i in d["support_indices"]],
                    "support_labels": d["support_labels"],
                    "query_indices": [g2l[i] for i in d["query_indices"]],
                    "query_labels": d["query_labels"],
                }
                for d in draws
            ]
            for k_str, draws in spec["draws_by_k"].items()
        }
        out["results"] = eval_embeddings_on_draws(E_dev, local_draws, None, None, spec["n_classes"])
        if run_lora:
            lora_res, _, _ = evaluate_lora_on_task(
                encoder, W_dev, local_draws, None, None, spec["n_classes"],
                device=device, k_list=("10", "20"), max_draws=lora_draws, seed=ep["seed"],
            )
            out["results"]["lora_ft"] = lora_res
    else:
        out["results"] = {"cosine_proto": {}, "cosine_linear_probe": {}, "lora_ft": {}}
        for k_str, k_spec in spec["by_k"].items():
            local_draws = {
                k_str: [
                    {
                        "draw_id": d["draw_id"],
                        "support_indices": [g2l[i] for i in d["support_indices"]],
                        "support_labels": d["support_labels"],
                    }
                    for d in k_spec["draws"]
                ]
            }
            q_loc = [g2l[i] for i in k_spec["query_indices"]]
            sub = eval_embeddings_on_draws(E_dev, local_draws, q_loc, k_spec["query_labels"], k_spec["n_classes"])
            out["results"]["cosine_proto"][k_str] = sub["cosine_proto"][k_str]
            out["results"]["cosine_linear_probe"][k_str] = sub["cosine_linear_probe"][k_str]
            if run_lora and k_str in ("10", "20"):
                lr_sub, _, _ = evaluate_lora_on_task(
                    encoder, W_dev, local_draws, q_loc, k_spec["query_labels"], k_spec["n_classes"],
                    device=device, k_list=(k_str,), max_draws=lora_draws, seed=ep["seed"],
                )
                out["results"]["lora_ft"][k_str] = lr_sub[k_str]

    out["eval_elapsed_sec"] = round(time.time() - t0, 2)
    return out
