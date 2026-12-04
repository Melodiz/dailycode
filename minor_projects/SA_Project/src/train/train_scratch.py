"""Family 2 (DL from Scratch on k target shots) & Family 3 (Frozen SSL: BEATs & WavLM).

Runs on VM 1 (L4 or A100):
1. Frozen SSL (`BEATs_iter3_plus_AS2M` & `microsoft/wavlm-base-plus`):
   - Extracts & caches `(N, 768)` embeddings for `target_m2_air_v1`, synthetic SNR levels, and LODO devices.
   - Evaluates cosine prototypes & cosine linear probe over `episodes_v1.json` + Monkeytype decoding.
2. DL from Scratch (`raw1d` 1D CNN + `sinc1d` 1D CNN + `stft` 2D TF CNN):
   - Trains lightweight architectures directly from random init on `k in {1, 3, 5, 10, 20}` shots
     on `m2_air_core36`, `m2_air_pilot_taxi`, LODO devices, and `m2_air_monkeytype`.
   - Exports learned 1st-layer 1D filter FFTs (for AIE 3005 Fourier-vs-learned filter analysis).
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
import torch.nn as nn
import torch.nn.functional as F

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
from models.augment import AntiLeakageWaveformAugment, SpecAugment2D
from models.encoders import build_encoder, count_parameters
from models.ssl_extract import extract_ssl_embeddings, get_ssl_extractor
from train.eval_target import (
    cosine_linear_probe_scores,
    cosine_proto_from_embs,
    eval_embeddings_on_draws,
)


def train_and_eval_scratch_draw(
    frontend: str,
    X_sup: np.ndarray,
    y_sup: np.ndarray,
    X_qry: np.ndarray,
    n_classes: int,
    device: torch.device,
    seed: int = 3025,
    epochs: int = 80,
    export_1d_ffts: bool = False,
) -> tuple[np.ndarray, dict[str, Any] | None, dict[str, int]]:
    """Train a compact 1D or 2D CNN from scratch on k shots/class and return query logits."""
    torch.manual_seed(seed)
    # Compact widths (32, 64, 128, 192) tuned so scratch DL generalizes reasonably on small k
    spec_aug = SpecAugment2D(freq_mask=12, time_mask=6, p=0.4) if frontend in ("stft", "mel", "cqt") else None
    enc = build_encoder(frontend=frontend, emb_dim=128, widths=(32, 64, 128, 192), drop=0.1, spec_aug=spec_aug).to(device)
    head = nn.Linear(128, n_classes, bias=False).to(device)
    params_info = {
        "encoder_params": count_parameters(enc)["total"],
        "total_params": count_parameters(enc)["total"] + int(head.weight.numel()),
    }

    aug = AntiLeakageWaveformAugment(
        anti_leakage=True, p_noise=0.5, snr_min_db=12.0, snr_max_db=28.0, p_eq=0.4, p_shift=0.75
    ).to(device)
    opt = torch.optim.AdamW(list(enc.parameters()) + list(head.parameters()), lr=2e-3, weight_decay=5e-4)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs)

    Xs = torch.from_numpy(np.ascontiguousarray(X_sup, dtype=np.float32)).to(device)
    ys = torch.from_numpy(np.ascontiguousarray(y_sup, dtype=np.int64)).to(device)
    bs = min(128, len(Xs))
    use_bf16 = device.type == "cuda" and torch.cuda.get_device_capability(device)[0] >= 8
    amp_dtype = torch.bfloat16 if use_bf16 else torch.float16
    scaler = torch.amp.GradScaler("cuda", enabled=(device.type == "cuda" and amp_dtype == torch.float16))

    for _ in range(epochs):
        enc.train()
        aug.train()
        perm = torch.randperm(len(Xs), device=device)
        for i in range(0, len(Xs), bs):
            idx = perm[i : i + bs]
            xb = aug(Xs[idx])
            yb = ys[idx]
            opt.zero_grad(set_to_none=True)
            with torch.amp.autocast(device_type=device.type, dtype=amp_dtype, enabled=(device.type == "cuda")):
                emb = enc(xb)
                W = F.normalize(head.weight, p=2, dim=-1)
                logits = torch.matmul(emb, W.T) * 16.0
                loss = F.cross_entropy(logits, yb, label_smoothing=0.05)
            if scaler.is_enabled():
                scaler.scale(loss).backward()
                scaler.step(opt)
                scaler.update()
            else:
                loss.backward()
                opt.step()
        sched.step()

    enc.eval()
    outs = []
    W_eval = F.normalize(head.weight.detach(), p=2, dim=-1)
    with torch.no_grad():
        for i in range(0, len(X_qry), 256):
            xb = torch.from_numpy(np.ascontiguousarray(X_qry[i : i + 256], dtype=np.float32)).to(device)
            with torch.amp.autocast(device_type=device.type, dtype=amp_dtype, enabled=(device.type == "cuda")):
                emb = enc(xb)
                logits = torch.matmul(emb, W_eval.T) * 16.0
            outs.append(logits.cpu().float().numpy())

    ffts = enc.export_first_layer_ffts() if (export_1d_ffts and hasattr(enc, "export_first_layer_ffts")) else None
    return np.concatenate(outs, axis=0).astype(np.float64), ffts, params_info


def run_frozen_ssl_suite(
    model_name: str,
    episodes_path: Path,
    pretrain_dir: Path,
    target_dir: Path,
    noise_bank_path: Path | None,
    wordlists_js: Path | None,
    cache_dir: Path,
    out_dir: Path,
    device: torch.device,
) -> dict[str, Any]:
    t0 = time.time()
    ep = load_episodes(episodes_path)
    _, X_tgt = load_corpus_arrays(target_dir, preload_ram=True)
    extractor = get_ssl_extractor(model_name, cache_dir=cache_dir)
    params_info = count_parameters(extractor)

    emb_cache = cache_dir / "embeddings"
    emb_cache.mkdir(parents=True, exist_ok=True)
    tgt_cache_file = emb_cache / f"{model_name}_target_m2_air.npy"
    if tgt_cache_file.exists():
        E_tgt = np.load(tgt_cache_file)
    else:
        print(f"[SSL:{model_name}] Extracting target_m2_air embeddings ({len(X_tgt)} clips)...", flush=True)
        E_tgt = extract_ssl_embeddings(extractor, X_tgt, device=device, batch_size=64)
        np.save(tgt_cache_file, E_tgt)

    t_core = ep["tasks"]["m2_air_core36"]
    t_taxi = ep["tasks"]["m2_air_pilot_taxi"]
    res: dict[str, Any] = {
        "family": f"Family 3: Frozen SSL ({model_name})",
        "model_id": getattr(extractor, "model_id", model_name),
        "emb_dim": int(E_tgt.shape[1]),
        "params": params_info,
        "episodes_version": ep["version"],
        "m2_air_core36": eval_embeddings_on_draws(
            E_tgt, t_core["draws_by_k"], t_core["query_indices"], t_core["query_labels"], t_core["n_classes"]
        ),
        "m2_air_pilot_taxi": eval_embeddings_on_draws(
            E_tgt, t_taxi["draws_by_k"], t_taxi["query_indices"], t_taxi["query_labels"], t_taxi["n_classes"]
        ),
        "m2_air_snr_sweep": {},
        "lodo": {},
    }

    # Full-support reference
    s_i = np.asarray(t_core["full_support_indices"], dtype=np.int64)
    s_y = np.asarray(t_core["full_support_labels"], dtype=np.int64)
    q_i = np.asarray(t_core["query_indices"], dtype=np.int64)
    q_y = np.asarray(t_core["query_labels"], dtype=np.int64)
    tx_i = np.asarray(t_taxi["query_indices"], dtype=np.int64)
    tx_y = np.asarray(t_taxi["query_labels"], dtype=np.int64)

    res["m2_air_core36_full_support"] = {
        "cosine_proto": compute_classification_metrics(q_y, cosine_proto_from_embs(E_tgt[s_i], s_y, E_tgt[q_i], 36), 36),
        "cosine_linear_probe": compute_classification_metrics(q_y, cosine_linear_probe_scores(E_tgt[s_i], s_y, E_tgt[q_i], 36), 36),
    }
    res["m2_air_pilot_taxi_full_support"] = {
        "cosine_proto": compute_classification_metrics(tx_y, cosine_proto_from_embs(E_tgt[s_i], s_y, E_tgt[tx_i], 36), 36),
        "cosine_linear_probe": compute_classification_metrics(tx_y, cosine_linear_probe_scores(E_tgt[s_i], s_y, E_tgt[tx_i], 36), 36),
    }

    # Synthetic SNR sweep (raw vs HPF+Wiener)
    noise_bank = np.load(noise_bank_path) if noise_bank_path and noise_bank_path.exists() else None
    rng_snr = np.random.default_rng(ep["seed"] + 77)
    q_noise = synthesize_babble_noise(len(q_i), X_tgt.shape[1], rng_snr, noise_bank)
    for snr_lbl, snr_val in [("clean", None), ("15dB", 15.0), ("10dB", 10.0), ("5dB", 5.0), ("0dB", 0.0)]:
        Wq_raw = X_tgt[q_i] if snr_val is None else add_noise_at_snr(X_tgt[q_i], q_noise, snr_val)
        Wq_mit = hpf_wiener_batch(Wq_raw)
        Eq_raw = E_tgt[q_i] if snr_val is None else extract_ssl_embeddings(extractor, Wq_raw, device=device, batch_size=64)
        Eq_mit = extract_ssl_embeddings(extractor, Wq_mit, device=device, batch_size=64)
        res["m2_air_snr_sweep"][snr_lbl] = {}
        for prep, Eq in [("raw", Eq_raw), ("hpf_wiener", Eq_mit)]:
            res["m2_air_snr_sweep"][snr_lbl][prep] = {}
            for k_str in ["5", "10", "20"]:
                mp, ml = [], []
                for d in t_core["draws_by_k"][k_str]:
                    si = np.asarray(d["support_indices"], dtype=np.int64)
                    sy = np.asarray(d["support_labels"], dtype=np.int64)
                    mp.append(compute_classification_metrics(q_y, cosine_proto_from_embs(E_tgt[si], sy, Eq, 36), 36))
                    ml.append(compute_classification_metrics(q_y, cosine_linear_probe_scores(E_tgt[si], sy, Eq, 36), 36))
                res["m2_air_snr_sweep"][snr_lbl][prep][f"k{k_str}__cosine_proto"] = aggregate_draws(mp)
                res["m2_air_snr_sweep"][snr_lbl][prep][f"k{k_str}__cosine_linear_probe"] = aggregate_draws(ml)

    # Monkeytype decoding
    t_mt = ep["tasks"]["m2_air_monkeytype"]
    mt_si = np.asarray(t_mt["full_support_indices"], dtype=np.int64)
    mt_sy = np.asarray(t_mt["full_support_labels"], dtype=np.int64)
    mt_qi = np.asarray(t_mt["sequence_indices"], dtype=np.int64)
    mt_qy = np.asarray(t_mt["sequence_labels"], dtype=np.int64)
    mt_lp = cosine_linear_probe_scores(E_tgt[mt_si], mt_sy, E_tgt[mt_qi], t_mt["n_classes"])
    res["m2_air_monkeytype"] = {
        "cosine_linear_probe_full": {
            "char_metrics": compute_classification_metrics(mt_qy, mt_lp, t_mt["n_classes"]),
            "decoding": evaluate_monkeytype_decoding(mt_lp, t_mt, wordlists_js=wordlists_js, temperature=1.0),
        }
    }

    # LODO public devices
    pre_df, X_pre = load_corpus_arrays(pretrain_dir, preload_ram=True)
    for dev_key, spec in ep["tasks"]["lodo"].items():
        dev_mask = (pre_df["device_id"] == spec["held_out_device_id"]).to_numpy()
        dev_g = np.flatnonzero(dev_mask)
        g2l = {int(g): int(l) for l, g in enumerate(dev_g)}
        cf = emb_cache / f"{model_name}_lodo_{dev_key}.npy"
        if cf.exists():
            E_dev = np.load(cf)
        else:
            print(f"[SSL:{model_name}] Extracting LODO {dev_key} ({len(dev_g)} clips)...", flush=True)
            E_dev = extract_ssl_embeddings(extractor, X_pre[dev_g], device=device, batch_size=64)
            np.save(cf, E_dev)

        if dev_key == "kad_mech":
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
            res["lodo"][dev_key] = eval_embeddings_on_draws(E_dev, local_draws, None, None, spec["n_classes"])
        else:
            res["lodo"][dev_key] = {"cosine_proto": {}, "cosine_linear_probe": {}}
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
                res["lodo"][dev_key]["cosine_proto"][k_str] = sub["cosine_proto"][k_str]
                res["lodo"][dev_key]["cosine_linear_probe"][k_str] = sub["cosine_linear_probe"][k_str]

    res["elapsed_sec"] = round(time.time() - t0, 2)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"ssl_{model_name}.json"
    out_file.write_text(json.dumps(res, indent=2) + "\n")
    print(
        f"[SSL:{model_name}] DONE ({res['elapsed_sec']}s) | "
        f"m2_air k5_proto={res['m2_air_core36']['cosine_proto']['5']['top1']['mean']*100:.2f}% "
        f"k20_probe={res['m2_air_core36']['cosine_linear_probe']['20']['top1']['mean']*100:.2f}%",
        flush=True,
    )
    return res


def run_scratch_dl_suite(
    episodes_path: Path,
    pretrain_dir: Path,
    target_dir: Path,
    wordlists_js: Path | None,
    out_dir: Path,
    device: torch.device,
    n_draws_m2: int = 10,
    n_draws_lodo: int = 5,
) -> dict[str, Any]:
    t0 = time.time()
    ep = load_episodes(episodes_path)
    _, X_tgt = load_corpus_arrays(target_dir, preload_ram=True)
    pre_df, X_pre = load_corpus_arrays(pretrain_dir, preload_ram=True)

    t_core = ep["tasks"]["m2_air_core36"]
    t_taxi = ep["tasks"]["m2_air_pilot_taxi"]
    t_mt = ep["tasks"]["m2_air_monkeytype"]

    q_i = np.asarray(t_core["query_indices"], dtype=np.int64)
    q_y = np.asarray(t_core["query_labels"], dtype=np.int64)
    tx_i = np.asarray(t_taxi["query_indices"], dtype=np.int64)
    tx_y = np.asarray(t_taxi["query_labels"], dtype=np.int64)

    res: dict[str, Any] = {
        "family": "Family 2: DL from Scratch",
        "episodes_version": ep["version"],
        "n_draws_m2_air": n_draws_m2,
        "n_draws_lodo": n_draws_lodo,
        "models": {},
    }

    for model_tag, frontend in [("cnn1d_raw", "raw1d"), ("cnn1d_sinc", "sinc1d"), ("cnn2d_stft", "stft")]:
        print(f"[Scratch:{model_tag}] Running m2_air_core36 + pilot_taxi + LODO + Monkeytype...", flush=True)
        m_out: dict[str, Any] = {"frontend": frontend, "m2_air_core36": {}, "m2_air_pilot_taxi": {}, "lodo": {}}
        params_saved = None

        # m2_air k in {1,3,5,10,20}
        for k_str, draws in t_core["draws_by_k"].items():
            d_core, d_taxi = [], []
            # Combine query + pilot_taxi into one forward pass per draw!
            X_both = np.concatenate([X_tgt[q_i], X_tgt[tx_i]], axis=0)
            nq = len(q_i)
            for di, d in enumerate(draws[:n_draws_m2]):
                si = np.asarray(d["support_indices"], dtype=np.int64)
                sy = np.asarray(d["support_labels"], dtype=np.int64)
                sc_both, _, p_info = train_and_eval_scratch_draw(
                    frontend, X_tgt[si], sy, X_both, 36, device,
                    seed=ep["seed"] + di * 17 + int(k_str), epochs=80,
                )
                params_saved = p_info
                d_core.append(compute_classification_metrics(q_y, sc_both[:nq], 36))
                d_taxi.append(compute_classification_metrics(tx_y, sc_both[nq:], 36))
            m_out["m2_air_core36"][k_str] = aggregate_draws(d_core)
            m_out["m2_air_pilot_taxi"][k_str] = aggregate_draws(d_taxi)
            print(
                f"  [Scratch:{model_tag}] m2_air k={k_str}: top1={m_out['m2_air_core36'][k_str]['top1']['mean']*100:.2f}% "
                f"taxi={m_out['m2_air_pilot_taxi'][k_str]['top1']['mean']*100:.2f}%",
                flush=True,
            )

        # Full-support scratch + export 1D learned first-layer FFTs!
        si_f = np.asarray(t_core["full_support_indices"], dtype=np.int64)
        sy_f = np.asarray(t_core["full_support_labels"], dtype=np.int64)
        X_both = np.concatenate([X_tgt[q_i], X_tgt[tx_i]], axis=0)
        sc_f, ffts, params_saved = train_and_eval_scratch_draw(
            frontend, X_tgt[si_f], sy_f, X_both, 36, device,
            seed=ep["seed"] + 555, epochs=100, export_1d_ffts=(frontend in ("raw1d", "sinc1d")),
        )
        m_out["params"] = params_saved
        m_out["m2_air_core36_full_support"] = compute_classification_metrics(q_y, sc_f[: len(q_i)], 36)
        m_out["m2_air_pilot_taxi_full_support"] = compute_classification_metrics(tx_y, sc_f[len(q_i) :], 36)
        if ffts is not None:
            (out_dir / f"scratch_{model_tag}_filter_ffts.json").write_text(json.dumps(ffts) + "\n")

        # Monkeytype full-support scratch
        mt_si = np.asarray(t_mt["full_support_indices"], dtype=np.int64)
        mt_sy = np.asarray(t_mt["full_support_labels"], dtype=np.int64)
        mt_qi = np.asarray(t_mt["sequence_indices"], dtype=np.int64)
        mt_qy = np.asarray(t_mt["sequence_labels"], dtype=np.int64)
        sc_mt, _, _ = train_and_eval_scratch_draw(
            frontend, X_tgt[mt_si], mt_sy, X_tgt[mt_qi], t_mt["n_classes"], device, seed=ep["seed"] + 777, epochs=100
        )
        m_out["m2_air_monkeytype"] = {
            "char_metrics": compute_classification_metrics(mt_qy, sc_mt, t_mt["n_classes"]),
            "decoding": evaluate_monkeytype_decoding(sc_mt, t_mt, wordlists_js=wordlists_js, temperature=1.4),
        }

        # LODO devices (kad_mech + 3 SKAID devices)
        for dev_key, spec in ep["tasks"]["lodo"].items():
            m_out["lodo"][dev_key] = {}
            if dev_key == "kad_mech":
                for k_str, draws in spec["draws_by_k"].items():
                    dm = []
                    for di, d in enumerate(draws[:n_draws_lodo]):
                        si = np.asarray(d["support_indices"], dtype=np.int64)
                        sy = np.asarray(d["support_labels"], dtype=np.int64)
                        qi = np.asarray(d["query_indices"], dtype=np.int64)
                        qy = np.asarray(d["query_labels"], dtype=np.int64)
                        sc, _, _ = train_and_eval_scratch_draw(
                            frontend, X_pre[si], sy, X_pre[qi], spec["n_classes"], device,
                            seed=ep["seed"] + di * 23 + int(k_str), epochs=80,
                        )
                        dm.append(compute_classification_metrics(qy, sc, spec["n_classes"]))
                    m_out["lodo"][dev_key][k_str] = aggregate_draws(dm)
            else:
                for k_str, k_spec in spec["by_k"].items():
                    qi = np.asarray(k_spec["query_indices"], dtype=np.int64)
                    qy = np.asarray(k_spec["query_labels"], dtype=np.int64)
                    dm = []
                    for di, d in enumerate(k_spec["draws"][:n_draws_lodo]):
                        si = np.asarray(d["support_indices"], dtype=np.int64)
                        sy = np.asarray(d["support_labels"], dtype=np.int64)
                        sc, _, _ = train_and_eval_scratch_draw(
                            frontend, X_pre[si], sy, X_pre[qi], k_spec["n_classes"], device,
                            seed=ep["seed"] + di * 29 + int(k_str), epochs=80,
                        )
                        dm.append(compute_classification_metrics(qy, sc, k_spec["n_classes"]))
                    m_out["lodo"][dev_key][k_str] = aggregate_draws(dm)

        res["models"][model_tag] = m_out

    res["elapsed_sec"] = round(time.time() - t0, 2)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "scratch_dl.json").write_text(json.dumps(res, indent=2) + "\n")
    print(f"[Scratch] ALL DONE ({res['elapsed_sec']}s) -> {out_dir / 'scratch_dl.json'}", flush=True)
    return res


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", type=str, required=True, choices=["ssl_wavlm", "ssl_beats", "scratch", "all"])
    parser.add_argument("--pretrain", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--episodes", type=Path, required=True)
    parser.add_argument("--noise-dir", type=Path, default=None)
    parser.add_argument("--wordlists", type=Path, default=Path("tools/recorder/wordlists.js"))
    parser.add_argument("--cache-dir", type=Path, default=Path("/content/cache"))
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--scratch-draws-m2", type=int, default=10)
    parser.add_argument("--scratch-draws-lodo", type=int, default=5)
    args = parser.parse_args()

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    noise_bank = (args.noise_dir / "skaid_noise_bank.npy") if args.noise_dir else None

    if args.mode in ("ssl_wavlm", "all"):
        run_frozen_ssl_suite("wavlm", args.episodes, args.pretrain, args.target, noise_bank, args.wordlists, args.cache_dir, args.out_dir, device)
    if args.mode in ("ssl_beats", "all"):
        run_frozen_ssl_suite("beats", args.episodes, args.pretrain, args.target, noise_bank, args.wordlists, args.cache_dir, args.out_dir, device)
    if args.mode in ("scratch", "all"):
        run_scratch_dl_suite(args.episodes, args.pretrain, args.target, args.wordlists, args.out_dir, device, args.scratch_draws_m2, args.scratch_draws_lodo)


if __name__ == "__main__":
    main()
