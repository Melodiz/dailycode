"""Quick matched support+query HPF+Wiener check on trained checkpoints.

Verifies whether applying classical HPF+Wiener identically to BOTH support and query
waveforms (instead of query-only) recovers neural SNR robustness under babble noise and
real `pilot_taxi` noise.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.dsp_baselines import hpf_wiener_batch
from eval.metrics import (
    add_noise_at_snr,
    aggregate_draws,
    compute_classification_metrics,
    load_corpus_arrays,
    load_episodes,
    synthesize_babble_noise,
)
from models.encoders import build_encoder
from train.eval_target import cosine_linear_probe_scores, cosine_proto_from_embs, encode_waveforms


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outputs-dir", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--episodes", type=Path, required=True)
    parser.add_argument("--noise-bank", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    t0 = time.time()
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    ep = load_episodes(args.episodes)
    _, X_tgt = load_corpus_arrays(args.target, preload_ram=True)
    t_core = ep["tasks"]["m2_air_core36"]
    t_taxi = ep["tasks"]["m2_air_pilot_taxi"]

    s_i = np.asarray(t_core["full_support_indices"], dtype=np.int64)
    s_y = np.asarray(t_core["full_support_labels"], dtype=np.int64)
    q_i = np.asarray(t_core["query_indices"], dtype=np.int64)
    q_y = np.asarray(t_core["query_labels"], dtype=np.int64)
    tx_i = np.asarray(t_taxi["query_indices"], dtype=np.int64)
    tx_y = np.asarray(t_taxi["query_labels"], dtype=np.int64)

    # Matched Wiener preprocessing on support + query + pilot_taxi
    X_tgt_w = hpf_wiener_batch(X_tgt)
    noise_bank = np.load(args.noise_bank) if args.noise_bank.exists() else None
    rng_snr = np.random.default_rng(ep["seed"] + 77)
    q_noise = synthesize_babble_noise(len(q_i), X_tgt.shape[1], rng_snr, noise_bank)

    runs = [
        ("metric_supcon_stft", "stft"),
        ("control_naive_ce_stft", "stft"),
        ("ablation_front_mel", "mel"),
        ("ablation_front_cqt", "cqt"),
    ]
    out: dict[str, Any] = {"protocol": "matched_support_and_query_hpf_wiener", "models": {}}

    for run_name, frontend in runs:
        ckpt_p = args.outputs_dir / run_name / "checkpoint.pt"
        if not ckpt_p.exists():
            continue
        ck = torch.load(ckpt_p, map_location=device, weights_only=False)
        enc = build_encoder(frontend=frontend, emb_dim=int(ck.get("emb_dim", 256))).to(device)
        enc.load_state_dict(ck["encoder"])
        enc.eval()

        E_w = encode_waveforms(enc, X_tgt_w, device=device)
        m_out: dict[str, Any] = {
            "pilot_taxi_matched_wiener_full": {
                "cosine_proto": compute_classification_metrics(tx_y, cosine_proto_from_embs(E_w[s_i], s_y, E_w[tx_i], 36), 36),
                "cosine_linear_probe": compute_classification_metrics(tx_y, cosine_linear_probe_scores(E_w[s_i], s_y, E_w[tx_i], 36), 36),
            },
            "snr_sweep_matched_wiener_k20": {},
        }
        for snr_lbl, snr_val in [("clean", None), ("15dB", 15.0), ("10dB", 10.0), ("5dB", 5.0), ("0dB", 0.0)]:
            Wq_raw = X_tgt[q_i] if snr_val is None else add_noise_at_snr(X_tgt[q_i], q_noise, snr_val)
            Wq_w = hpf_wiener_batch(Wq_raw)
            Eq_w = encode_waveforms(enc, Wq_w, device=device)
            mp, ml = [], []
            for d in t_core["draws_by_k"]["20"]:
                si = np.asarray(d["support_indices"], dtype=np.int64)
                sy = np.asarray(d["support_labels"], dtype=np.int64)
                mp.append(compute_classification_metrics(q_y, cosine_proto_from_embs(E_w[si], sy, Eq_w, 36), 36))
                ml.append(compute_classification_metrics(q_y, cosine_linear_probe_scores(E_w[si], sy, Eq_w, 36), 36))
            m_out["snr_sweep_matched_wiener_k20"][snr_lbl] = {
                "cosine_proto": aggregate_draws(mp),
                "cosine_linear_probe": aggregate_draws(ml),
            }
        out["models"][run_name] = m_out
        print(
            f"[MATCHED-WIENER] {run_name}: taxi_probe={m_out['pilot_taxi_matched_wiener_full']['cosine_linear_probe']['top1']*100:.2f}% | "
            f"clean/10dB/0dB={m_out['snr_sweep_matched_wiener_k20']['clean']['cosine_linear_probe']['top1']['mean']*100:.1f}/"
            f"{m_out['snr_sweep_matched_wiener_k20']['10dB']['cosine_linear_probe']['top1']['mean']*100:.1f}/"
            f"{m_out['snr_sweep_matched_wiener_k20']['0dB']['cosine_linear_probe']['top1']['mean']*100:.1f}%",
            flush=True,
        )

    out["elapsed_sec"] = round(time.time() - t0, 2)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(out, indent=2) + "\n")
    print(f"MATCHED_WIENER_DONE ({out['elapsed_sec']}s) -> {args.out}", flush=True)


if __name__ == "__main__":
    main()
