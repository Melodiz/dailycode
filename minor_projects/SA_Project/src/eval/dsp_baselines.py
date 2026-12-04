"""Family 1: Classic DSP baselines over frozen episodes_v1.json.

Evaluates:
- Features (44.1 kHz):
  1. `log_psd_mfcc_delta`: 257 log-PSD + 13 MFCC + 13 delta + 13 delta2 (296 dims)
  2. `log_fft_cepstrum`: 257 log-FFT magnitude + 40 real cepstrum (297 dims)
  3. `combined_dsp`: 257 log-PSD + 13 MFCC + 13 delta + 13 delta2 + 40 cepstrum (336 dims)
  4. `xcorr_template`: normalized time-domain cross-correlation max over +-2 ms lag
- Preprocessing:
  - `raw` vs `hpf_wiener` (150 Hz 4th-order Butterworth HPF + pre-onset Wiener filter + RMS norm)
- Classifiers:
  - `cosine_proto`, `ridge` (RidgeClassifier), `linear_svm` (LinearSVC), and `xcorr_proto`
- Tasks:
  - `m2_air_core36` (k in {1,3,5,10,20}, R=20 + full_support)
  - `m2_air_pilot_taxi` (zero-retrain transfer)
  - `lodo` (`kad_mech` + 3 session-disjoint SKAID devices)
  - Synthetic babble/crowd SNR sweep (`clean, +15, +10, +5, 0 dB` raw vs HPF+Wiener)
  - `m2_air_monkeytype` acoustic posteriors export for beam-search LM decoding
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import warnings
from pathlib import Path
from typing import Any

import numpy as np
from joblib import Parallel, delayed
from scipy.fft import dct
from scipy.signal import butter, sosfiltfilt
from sklearn.linear_model import LogisticRegression, RidgeClassifier
from sklearn.preprocessing import StandardScaler
from sklearn.svm import LinearSVC

warnings.filterwarnings("ignore", category=UserWarning)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.metrics import (
    add_noise_at_snr,
    aggregate_draws,
    compute_classification_metrics,
    confusion_matrix_dict,
    load_corpus_arrays,
    load_episodes,
    synthesize_babble_noise,
)

SR = 44100
N_FFT = 512
HOP = 256
PRE_NOISE_END = 441  # first 10 ms (onset peak is at 15 ms = sample 661)


def make_mel_bank(sr: int = SR, n_fft: int = N_FFT, n_mels: int = 26) -> np.ndarray:
    fft_hz = np.fft.rfftfreq(n_fft, 1.0 / sr)
    mel_max = 2595.0 * np.log10(1.0 + sr / 1400.0)
    edges = 700.0 * np.expm1(np.linspace(0.0, mel_max, n_mels + 2) * np.log(10.0) / 2595.0)
    fb = np.zeros((n_mels, len(fft_hz)), dtype=np.float64)
    for i in range(n_mels):
        lo, mid, hi = edges[i], edges[i + 1], edges[i + 2]
        fb[i] = np.maximum(0.0, np.minimum((fft_hz - lo) / max(mid - lo, 1e-9), (hi - fft_hz) / max(hi - mid, 1e-9)))
    return fb


def hpf_wiener_batch(X: np.ndarray, sr: int = SR, hpf_hz: float = 150.0) -> np.ndarray:
    """Apply 4th-order Butterworth HPF + classical frequency-domain Wiener denoising + RMS norm."""
    sos = butter(4, hpf_hz, btype="highpass", fs=sr, output="sos")
    X_hp = sosfiltfilt(sos, X.astype(np.float64), axis=1)

    # Frame-based Wiener filter using pre-onset [0, 10 ms] + last 15 ms tail as stationary noise estimate
    n, win_len = X_hp.shape
    n_fft = 256
    hop = 128
    hann = np.hanning(n_fft).astype(np.float64)
    # Pre-onset noise frame (0..256) and far-tail noise frame (-256:)
    noise_head = np.abs(np.fft.rfft(X_hp[:, :n_fft] * hann[None, :], axis=1)) ** 2
    noise_tail = np.abs(np.fft.rfft(X_hp[:, -n_fft:] * hann[None, :], axis=1)) ** 2
    noise_psd = np.minimum(noise_head, noise_tail) * 1.2 + 1e-16

    # Overlap-add Wiener filtering across window
    n_frames = 1 + (win_len - n_fft) // hop
    out = np.zeros_like(X_hp)
    wsum = np.zeros(win_len, dtype=np.float64)
    for fi in range(n_frames):
        s = fi * hop
        frame = X_hp[:, s : s + n_fft] * hann[None, :]
        spec = np.fft.rfft(frame, axis=1)
        mag2 = np.abs(spec) ** 2
        # Wiener gain H(f) = max(S_xx - S_nn, 0) / (S_xx + eps), floored at 0.08 to avoid musical artifacts
        gain = np.maximum(mag2 - noise_psd, 0.0) / np.maximum(mag2, 1e-16)
        gain = np.clip(gain, 0.08, 1.0)
        rec = np.fft.irfft(spec * gain, n=n_fft, axis=1) * hann[None, :]
        out[:, s : s + n_fft] += rec
        wsum[s : s + n_fft] += hann ** 2

    # Handle tail samples not covered by exact hop
    valid = wsum > 1e-8
    out[:, valid] /= wsum[None, valid]
    out[:, ~valid] = X_hp[:, ~valid]

    rms = np.sqrt(np.mean(out ** 2, axis=1, keepdims=True))
    out /= np.maximum(rms, 1e-12)
    return out.astype(np.float32)


def extract_dsp_features(X: np.ndarray, mel_fb: np.ndarray) -> dict[str, np.ndarray]:
    """Vectorized extraction of log-PSD, MFCC+delta+delta2, log-FFT, and real cepstrum."""
    # Framing: (N, T_frames, 512)
    frames = np.lib.stride_tricks.sliding_window_view(X.astype(np.float64), N_FFT, axis=1)[:, ::HOP, :]
    hann = np.hanning(N_FFT)
    denom = SR * float(np.sum(hann ** 2))
    spec = np.fft.rfft(frames * hann[None, None, :], axis=2)
    mag = np.abs(spec)
    power = (mag ** 2) / denom
    power[:, :, 1:-1] *= 2.0

    # 1. Log-PSD (257) & Log-FFT mean magnitude (257)
    log_psd = np.log(np.maximum(power.mean(axis=1), 1e-18))
    log_fft = np.log(np.maximum(mag.mean(axis=1), 1e-12))

    # 2. MFCC (13) + delta (13) + delta2 (13)
    mel_e = np.log(np.maximum(np.einsum("ntf,mf->ntm", power, mel_fb), 1e-18))
    mfcc_frames = dct(mel_e, type=2, norm="ortho", axis=2)[:, :, :13]
    mfcc_mean = mfcc_frames.mean(axis=1)
    # First & second temporal differences across frames
    d1 = np.diff(mfcc_frames, axis=1)
    d2 = np.diff(d1, axis=1)
    delta_mean = d1.mean(axis=1)
    delta2_mean = d2.mean(axis=1)

    # 3. Real cepstrum (40 quefrency bins excluding c0)
    log_spec_frames = np.log(np.maximum(mag, 1e-12))
    cep_frames = np.fft.irfft(log_spec_frames, n=N_FFT, axis=2)[:, :, 1:41]
    cep_mean = cep_frames.mean(axis=1)

    return {
        "log_psd_mfcc_delta": np.concatenate([log_psd, mfcc_mean, delta_mean, delta2_mean], axis=1).astype(np.float32),
        "log_fft_cepstrum": np.concatenate([log_fft, cep_mean], axis=1).astype(np.float32),
        "combined_dsp": np.concatenate([log_psd, mfcc_mean, delta_mean, delta2_mean, cep_mean], axis=1).astype(np.float32),
    }


def cosine_proto_scores(X_sup: np.ndarray, y_sup: np.ndarray, X_qry: np.ndarray, n_classes: int) -> np.ndarray:
    """Standardize using support stats, L2-normalize, compute cosine similarity to class centroids."""
    mean = X_sup.mean(axis=0, keepdims=True)
    std = np.maximum(X_sup.std(axis=0, keepdims=True), 1e-6)
    Zs = (X_sup - mean) / std
    Zq = (X_qry - mean) / std
    Zs = Zs / np.maximum(np.linalg.norm(Zs, axis=1, keepdims=True), 1e-12)
    Zq = Zq / np.maximum(np.linalg.norm(Zq, axis=1, keepdims=True), 1e-12)

    protos = np.zeros((n_classes, Zs.shape[1]), dtype=np.float64)
    for c in range(n_classes):
        m = y_sup == c
        if np.any(m):
            p = Zs[m].mean(axis=0)
            protos[c] = p / max(float(np.linalg.norm(p)), 1e-12)
    return Zq @ protos.T


def linear_classifier_scores(
    clf_name: str,
    X_sup: np.ndarray,
    y_sup: np.ndarray,
    X_qry: np.ndarray,
    n_classes: int,
    seed: int = 3025,
) -> np.ndarray:
    """Fit Ridge, LinearSVC, or LogisticRegression on standardized support features."""
    scaler = StandardScaler()
    Zs = scaler.fit_transform(X_sup)
    Zq = scaler.transform(X_qry)

    if clf_name == "ridge":
        clf = RidgeClassifier(alpha=10.0)
        clf.fit(Zs, y_sup)
        dec = clf.decision_function(Zq)
    elif clf_name == "linear_svm":
        clf = LinearSVC(C=1.0, dual="auto", tol=5e-3, max_iter=2500, random_state=seed)
        clf.fit(Zs, y_sup)
        dec = clf.decision_function(Zq)
    elif clf_name == "logistic":
        clf = LogisticRegression(C=1.0, tol=1e-3, max_iter=1500, random_state=seed)
        clf.fit(Zs, y_sup)
        dec = clf.predict_log_proba(Zq)
    else:
        raise ValueError(f"Unknown classifier: {clf_name}")

    if dec.ndim == 1:
        dec = np.stack([-dec, dec], axis=1)
    # Ensure columns align to 0..n_classes-1
    if len(clf.classes_) == n_classes:
        return dec.astype(np.float64)
    full = np.full((len(Zq), n_classes), -1e9, dtype=np.float64)
    for col_i, c in enumerate(clf.classes_):
        full[:, int(c)] = dec[:, col_i]
    return full


def xcorr_template_scores(
    W_sup: np.ndarray,
    y_sup: np.ndarray,
    W_qry: np.ndarray,
    n_classes: int,
    max_lag: int = 88,  # +-2 ms at 44.1 kHz
) -> np.ndarray:
    """Normalized time-domain cross-correlation template matching over transient [10..50 ms]."""
    s0, s1 = 441, 2205
    T = s1 - s0
    sup_seg = W_sup[:, s0:s1].astype(np.float32)
    qry_seg = W_qry[:, s0:s1].astype(np.float32)
    sup_seg = sup_seg / np.maximum(np.linalg.norm(sup_seg, axis=1, keepdims=True), 1e-12)
    qry_seg = qry_seg / np.maximum(np.linalg.norm(qry_seg, axis=1, keepdims=True), 1e-12)

    protos = np.zeros((n_classes, T), dtype=np.float32)
    for c in range(n_classes):
        m = y_sup == c
        if np.any(m):
            p = sup_seg[m].mean(axis=0)
            protos[c] = p / max(float(np.linalg.norm(p)), 1e-12)

    # Direct lag loop over [-max_lag, +max_lag] step 2 (0.045 ms resolution) is 20x faster than 4096-pt 3D FFT!
    # For each lag, score matrix is a single BLAS matmul: (Nq, T_sub) @ (T_sub, C)!
    best = np.full((len(W_qry), n_classes), -1e9, dtype=np.float32)
    for lag in range(-max_lag, max_lag + 1, 2):
        if lag == 0:
            sc = qry_seg @ protos.T
        elif lag > 0:
            sc = qry_seg[:, lag:] @ protos[:, :-lag].T
        else:
            sc = qry_seg[:, :lag] @ protos[:, -lag:].T
        np.maximum(best, sc, out=best)
    return best.astype(np.float64)


def _eval_one_draw(
    feat_or_wav: np.ndarray,
    d: dict[str, Any],
    query_indices: list[int] | None,
    query_labels: list[int] | None,
    n_classes: int,
    clf_name: str,
) -> dict[str, float]:
    s_idx = np.asarray(d["support_indices"], dtype=np.int64)
    s_y = np.asarray(d["support_labels"], dtype=np.int64)
    q_idx = np.asarray(d["query_indices"] if query_indices is None else query_indices, dtype=np.int64)
    q_y = np.asarray(d["query_labels"] if query_labels is None else query_labels, dtype=np.int64)
    if clf_name == "cosine_proto":
        sc = cosine_proto_scores(feat_or_wav[s_idx], s_y, feat_or_wav[q_idx], n_classes)
    elif clf_name == "xcorr_proto":
        sc = xcorr_template_scores(feat_or_wav[s_idx], s_y, feat_or_wav[q_idx], n_classes)
    else:
        sc = linear_classifier_scores(clf_name, feat_or_wav[s_idx], s_y, feat_or_wav[q_idx], n_classes)
    return compute_classification_metrics(q_y, sc, n_classes)


def eval_feature_methods_on_task(
    feats: dict[str, np.ndarray],
    raw_waveforms: np.ndarray,
    draws_by_k: dict[str, list[dict[str, Any]]],
    query_indices: list[int] | None,
    query_labels: list[int] | None,
    n_classes: int,
    include_xcorr: bool = True,
    n_jobs: int = 8,
) -> dict[str, Any]:
    """Evaluate all DSP feature x classifier combos across draws_by_k in parallel."""
    results: dict[str, dict[str, Any]] = {}
    combos = [
        ("log_psd_mfcc_delta", "cosine_proto"),
        ("log_psd_mfcc_delta", "ridge"),
        ("log_psd_mfcc_delta", "linear_svm"),
        ("log_fft_cepstrum", "cosine_proto"),
        ("log_fft_cepstrum", "ridge"),
        ("combined_dsp", "cosine_proto"),
        ("combined_dsp", "ridge"),
        ("combined_dsp", "linear_svm"),
    ]
    for feat_name, clf_name in combos:
        key = f"{feat_name}__{clf_name}"
        results[key] = {}
        F = feats[feat_name]
        for k_str, draws in draws_by_k.items():
            pref = "threads" if clf_name == "cosine_proto" else "processes"
            d_metrics = Parallel(n_jobs=n_jobs, prefer=pref)(
                delayed(_eval_one_draw)(F, d, query_indices, query_labels, n_classes, clf_name)
                for d in draws
            )
            results[key][k_str] = aggregate_draws(d_metrics)

    if include_xcorr:
        results["xcorr_template__proto"] = {}
        for k_str, draws in draws_by_k.items():
            d_metrics = Parallel(n_jobs=n_jobs, prefer="threads")(
                delayed(_eval_one_draw)(raw_waveforms, d, query_indices, query_labels, n_classes, "xcorr_proto")
                for d in draws
            )
            results["xcorr_template__proto"][k_str] = aggregate_draws(d_metrics)

    return results


def _eval_snr_draw(
    F_sup_all: np.ndarray,
    F_q: np.ndarray,
    q_y: np.ndarray,
    d: dict[str, Any],
    clf: str,
) -> dict[str, float]:
    s_i = np.asarray(d["support_indices"], dtype=np.int64)
    s_l = np.asarray(d["support_labels"], dtype=np.int64)
    sc = (
        cosine_proto_scores(F_sup_all[s_i], s_l, F_q, 36)
        if clf == "cosine_proto"
        else linear_classifier_scores(clf, F_sup_all[s_i], s_l, F_q, 36)
    )
    return compute_classification_metrics(q_y, sc, 36)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pretrain", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--episodes", type=Path, required=True)
    parser.add_argument("--noise-bank", type=Path, default=None)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--out-monkeytype-logits", type=Path, default=None)
    args = parser.parse_args()

    t0 = time.time()
    ep = load_episodes(args.episodes)
    mel_fb = make_mel_bank()

    print("Loading target_m2_air_v1 waveforms...", flush=True)
    _, X_tgt_raw = load_corpus_arrays(args.target, preload_ram=True)
    X_tgt_mit = hpf_wiener_batch(X_tgt_raw)
    feats_tgt = {
        "raw": extract_dsp_features(X_tgt_raw, mel_fb),
        "hpf_wiener": extract_dsp_features(X_tgt_mit, mel_fb),
    }

    out: dict[str, Any] = {
        "family": "Family 1: Classic DSP",
        "episodes_version": ep["version"],
        "seed": ep["seed"],
        "sample_rate": SR,
        "feature_dims": {k: int(v.shape[1]) for k, v in feats_tgt["raw"].items()},
        "m2_air_core36": {},
        "m2_air_core36_full_support": {},
        "m2_air_pilot_taxi": {},
        "m2_air_pilot_taxi_full_support": {},
        "m2_air_snr_sweep": {},
        "lodo": {},
    }

    # 1. m2_air_core36 & pilot_taxi
    t_core = ep["tasks"]["m2_air_core36"]
    t_taxi = ep["tasks"]["m2_air_pilot_taxi"]
    for prep, W_tgt in [("raw", X_tgt_raw), ("hpf_wiener", X_tgt_mit)]:
        print(f"[m2_air] Evaluating prep={prep}...", flush=True)
        out["m2_air_core36"][prep] = eval_feature_methods_on_task(
            feats_tgt[prep], W_tgt, t_core["draws_by_k"],
            t_core["query_indices"], t_core["query_labels"], t_core["n_classes"],
        )
        out["m2_air_pilot_taxi"][prep] = eval_feature_methods_on_task(
            feats_tgt[prep], W_tgt, t_taxi["draws_by_k"],
            t_taxi["query_indices"], t_taxi["query_labels"], t_taxi["n_classes"],
        )
        # Full-support reference + confusion matrix for combined_dsp__ridge / linear_svm / logistic
        out["m2_air_core36_full_support"][prep] = {}
        out["m2_air_pilot_taxi_full_support"][prep] = {}
        s_idx = np.asarray(t_core["full_support_indices"], dtype=np.int64)
        s_y = np.asarray(t_core["full_support_labels"], dtype=np.int64)
        q_idx = np.asarray(t_core["query_indices"], dtype=np.int64)
        q_y = np.asarray(t_core["query_labels"], dtype=np.int64)
        tx_idx = np.asarray(t_taxi["query_indices"], dtype=np.int64)
        tx_y = np.asarray(t_taxi["query_labels"], dtype=np.int64)
        F = feats_tgt[prep]["combined_dsp"]
        for clf in ["cosine_proto", "ridge", "linear_svm", "logistic"]:
            sc_q = cosine_proto_scores(F[s_idx], s_y, F[q_idx], 36) if clf == "cosine_proto" else linear_classifier_scores(clf, F[s_idx], s_y, F[q_idx], 36)
            sc_tx = cosine_proto_scores(F[s_idx], s_y, F[tx_idx], 36) if clf == "cosine_proto" else linear_classifier_scores(clf, F[s_idx], s_y, F[tx_idx], 36)
            out["m2_air_core36_full_support"][prep][f"combined_dsp__{clf}"] = compute_classification_metrics(q_y, sc_q, 36)
            out["m2_air_pilot_taxi_full_support"][prep][f"combined_dsp__{clf}"] = compute_classification_metrics(tx_y, sc_tx, 36)
            if prep == "hpf_wiener" and clf == "ridge":
                out["m2_air_core36_confusion_hpf_wiener_ridge"] = confusion_matrix_dict(q_y, np.argmax(sc_q, axis=1), t_core["classes"])

    # 2. Synthetic Babble/Crowd SNR sweep on m2_air query (clean, +15, +10, +5, 0 dB)
    noise_bank = np.load(args.noise_bank) if args.noise_bank and args.noise_bank.exists() else None
    rng_snr = np.random.default_rng(ep["seed"] + 77)
    q_idx = np.asarray(t_core["query_indices"], dtype=np.int64)
    q_y = np.asarray(t_core["query_labels"], dtype=np.int64)
    q_noise = synthesize_babble_noise(len(q_idx), X_tgt_raw.shape[1], rng_snr, noise_bank)

    for snr_label, snr_val in [("clean", None), ("15dB", 15.0), ("10dB", 10.0), ("5dB", 5.0), ("0dB", 0.0)]:
        W_q_raw = X_tgt_raw[q_idx] if snr_val is None else add_noise_at_snr(X_tgt_raw[q_idx], q_noise, snr_val)
        W_q_mit = hpf_wiener_batch(W_q_raw)
        fq_raw = extract_dsp_features(W_q_raw, mel_fb)["combined_dsp"]
        fq_mit = extract_dsp_features(W_q_mit, mel_fb)["combined_dsp"]
        out["m2_air_snr_sweep"][snr_label] = {}
        for prep, F_sup_all, F_q in [("raw", feats_tgt["raw"]["combined_dsp"], fq_raw), ("hpf_wiener", feats_tgt["hpf_wiener"]["combined_dsp"], fq_mit)]:
            out["m2_air_snr_sweep"][snr_label][prep] = {}
            for k_str in ["5", "10", "20"]:
                for clf in ["cosine_proto", "ridge", "linear_svm"]:
                    pref = "threads" if clf == "cosine_proto" else "processes"
                    d_m = Parallel(n_jobs=8, prefer=pref)(
                        delayed(_eval_snr_draw)(F_sup_all, F_q, q_y, d, clf) for d in t_core["draws_by_k"][k_str]
                    )
                    out["m2_air_snr_sweep"][snr_label][prep][f"k{k_str}__{clf}"] = aggregate_draws(d_m)

    # 3. Monkeytype acoustic posteriors (27 classes: a-z + space)
    t_mt = ep["tasks"]["m2_air_monkeytype"]
    mt_sup_i = np.asarray(t_mt["full_support_indices"], dtype=np.int64)
    mt_sup_y = np.asarray(t_mt["full_support_labels"], dtype=np.int64)
    mt_seq_i = np.asarray(t_mt["sequence_indices"], dtype=np.int64)
    mt_seq_y = np.asarray(t_mt["sequence_labels"], dtype=np.int64)
    F_mt = feats_tgt["hpf_wiener"]["combined_dsp"]
    mt_log_probs = linear_classifier_scores("logistic", F_mt[mt_sup_i], mt_sup_y, F_mt[mt_seq_i], t_mt["n_classes"])
    out["m2_air_monkeytype_char_metrics"] = {
        "combined_dsp_hpf_wiener_logistic_full_support": compute_classification_metrics(mt_seq_y, mt_log_probs, t_mt["n_classes"]),
    }
    if args.out_monkeytype_logits is not None:
        args.out_monkeytype_logits.parent.mkdir(parents=True, exist_ok=True)
        np.save(args.out_monkeytype_logits, mt_log_probs.astype(np.float32))

    # 4. LODO public devices (extract features ONLY for rows appearing in LODO devices to stay fast!)
    print("Loading LODO device waveforms from pretrain_v1...", flush=True)
    pre_df, X_pre_raw = load_corpus_arrays(args.pretrain, preload_ram=True)
    for dev_key, spec in ep["tasks"]["lodo"].items():
        print(f"[LODO] Evaluating {dev_key}...", flush=True)
        dev_mask = (pre_df["device_id"] == spec["held_out_device_id"]).to_numpy()
        dev_global_idx = np.flatnonzero(dev_mask)
        g2l = {int(g): int(l) for l, g in enumerate(dev_global_idx)}

        W_dev_raw = X_pre_raw[dev_global_idx]
        W_dev_mit = hpf_wiener_batch(W_dev_raw)
        feats_dev = {
            "raw": extract_dsp_features(W_dev_raw, mel_fb),
            "hpf_wiener": extract_dsp_features(W_dev_mit, mel_fb),
        }
        out["lodo"][dev_key] = {}

        if dev_key == "kad_mech":
            # Remap indices to local device indices
            local_draws = {}
            for k_str, draws in spec["draws_by_k"].items():
                local_draws[k_str] = [
                    {
                        "draw_id": d["draw_id"],
                        "support_indices": [g2l[i] for i in d["support_indices"]],
                        "support_labels": d["support_labels"],
                        "query_indices": [g2l[i] for i in d["query_indices"]],
                        "query_labels": d["query_labels"],
                    }
                    for d in draws
                ]
            for prep, W_d in [("raw", W_dev_raw), ("hpf_wiener", W_dev_mit)]:
                out["lodo"][dev_key][prep] = eval_feature_methods_on_task(
                    feats_dev[prep], W_d, local_draws, None, None, spec["n_classes"],
                )
        else:
            # Session-disjoint SKAID LODO: per-k eligible classes
            for prep, W_d in [("raw", W_dev_raw), ("hpf_wiener", W_dev_mit)]:
                out["lodo"][dev_key][prep] = {}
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
                    sub_res = eval_feature_methods_on_task(
                        feats_dev[prep], W_d, local_draws, q_loc, k_spec["query_labels"], k_spec["n_classes"],
                    )
                    for m_name, m_val in sub_res.items():
                        out["lodo"][dev_key][prep].setdefault(m_name, {})[k_str] = m_val[k_str]

    out["elapsed_sec"] = round(time.time() - t0, 2)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(out, indent=2) + "\n")
    print(f"DSP_BASELINES_DONE ({out['elapsed_sec']}s) -> {args.out}", flush=True)


if __name__ == "__main__":
    main()
