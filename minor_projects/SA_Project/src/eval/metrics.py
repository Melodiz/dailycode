"""Shared evaluation metrics, episode loading, and aggregation utilities."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.metrics import f1_score

CORE_36: list[str] = list("0123456789abcdefghijklmnopqrstuvwxyz")
LETTERS_26_SPACE: list[str] = list("abcdefghijklmnopqrstuvwxyz") + ["space"]
QWERTY_ROWS: list[list[str]] = [
    list("1234567890"),
    list("qwertyuiop"),
    list("asdfghjkl"),
    list("zxcvbnm"),
]


def compute_classification_metrics(
    y_true: np.ndarray,
    scores: np.ndarray,
    n_classes: int | None = None,
) -> dict[str, float]:
    """Compute top-1 accuracy, top-3 accuracy, and macro-F1 from score matrix (N, C)."""
    y_true = np.asarray(y_true, dtype=np.int64)
    scores = np.asarray(scores, dtype=np.float64)
    if scores.ndim != 2 or len(y_true) != scores.shape[0]:
        raise ValueError(f"Score shape {scores.shape} incompatible with y_true {y_true.shape}")
    c = scores.shape[1] if n_classes is None else n_classes
    y_pred = np.argmax(scores, axis=1)
    top1 = float(np.mean(y_pred == y_true))
    k_top = min(3, c)
    topk_idx = np.argpartition(scores, -k_top, axis=1)[:, -k_top:]
    top3 = float(np.mean(np.any(topk_idx == y_true[:, None], axis=1)))
    macro_f1 = float(f1_score(y_true, y_pred, labels=np.arange(c), average="macro", zero_division=0))
    return {
        "top1": top1,
        "top3": top3,
        "macro_f1": macro_f1,
    }


def aggregate_draws(draw_metrics: list[dict[str, float]]) -> dict[str, Any]:
    """Aggregate repeated episode draws into mean +- std summary."""
    if not draw_metrics:
        return {"n_draws": 0}
    keys = ["top1", "top3", "macro_f1"]
    out: dict[str, Any] = {"n_draws": len(draw_metrics)}
    for k in keys:
        vals = np.array([d[k] for d in draw_metrics], dtype=np.float64)
        out[k] = {
            "mean": float(np.mean(vals)),
            "std": float(np.std(vals, ddof=1)) if len(vals) > 1 else 0.0,
            "min": float(np.min(vals)),
            "max": float(np.max(vals)),
        }
    return out


def confusion_matrix_dict(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    class_names: list[str],
) -> dict[str, Any]:
    """Return compact JSON-serializable confusion matrix and QWERTY neighbor stats."""
    c = len(class_names)
    cm = np.zeros((c, c), dtype=np.int64)
    for t, p in zip(y_true, y_pred):
        cm[int(t), int(p)] += 1

    # Compute QWERTY physical distance for misclassified pairs among core-36 keys
    pos = {}
    for r_idx, row in enumerate(QWERTY_ROWS):
        x_off = [0.0, 0.5, 0.75, 1.25][r_idx]
        for c_idx, ch in enumerate(row):
            pos[ch] = (r_idx, c_idx + x_off)

    err_dists = []
    near1_errors = 0
    total_errors = 0
    for i in range(c):
        for j in range(c):
            if i == j or cm[i, j] == 0:
                continue
            cnt = int(cm[i, j])
            total_errors += cnt
            ki, kj = class_names[i], class_names[j]
            if ki in pos and kj in pos:
                d = float(np.hypot(pos[ki][0] - pos[kj][0], pos[ki][1] - pos[kj][1]))
                err_dists.extend([d] * cnt)
                if d <= 1.5:
                    near1_errors += cnt

    return {
        "classes": list(class_names),
        "matrix": cm.tolist(),
        "total_samples": int(cm.sum()),
        "total_errors": int(total_errors),
        "neighbor_le_1p5_error_rate": float(near1_errors / total_errors) if total_errors > 0 else 0.0,
        "mean_error_qwerty_dist": float(np.mean(err_dists)) if err_dists else 0.0,
    }


def load_episodes(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text())


def load_corpus_arrays(
    corpus_dir: str | Path,
    preload_ram: bool = True,
) -> tuple[pd.DataFrame, np.ndarray]:
    """Load manifest.parquet and stack shards in exact manifest row order (N, 4410) float32."""
    corpus_dir = Path(corpus_dir)
    df = pd.read_parquet(corpus_dir / "manifest.parquet").reset_index(drop=True)
    shard_cache: dict[str, np.ndarray] = {}
    for sf in df["shard_file"].unique():
        arr = np.load(corpus_dir / sf, mmap_mode=None if preload_ram else "r")
        shard_cache[sf] = arr

    n = len(df)
    first_arr = next(iter(shard_cache.values()))
    win_len = first_arr.shape[1]
    X = np.empty((n, win_len), dtype=np.float32)
    for sf, grp in df.groupby("shard_file", sort=False):
        idx = grp.index.to_numpy(dtype=np.int64)
        rows = grp["row_idx"].to_numpy(dtype=np.int64)
        X[idx] = shard_cache[sf][rows]
    return df, X


def synthesize_babble_noise(
    n_samples: int,
    win_len: int,
    rng: np.random.Generator,
    skaid_noise_bank: np.ndarray | None = None,
) -> np.ndarray:
    """Create deterministic colored + multi-voice modulated babble noise clips (N, win_len)."""
    # Mix pink/brown-ish spectral envelope + speech-like formant modulation + optional real SKAID room noise
    t = np.arange(win_len, dtype=np.float32) / 44100.0
    out = np.empty((n_samples, win_len), dtype=np.float32)
    freqs = np.fft.rfftfreq(win_len, d=1.0 / 44100.0)
    # Speech-band babble envelope: strong 200-3500 Hz, gentle roll-off above
    babble_env = 1.0 / np.sqrt(np.maximum(freqs, 80.0))
    babble_env *= np.exp(-0.5 * ((np.log2(np.maximum(freqs, 50.0) / 800.0)) / 2.2) ** 2) + 0.25
    babble_env[0] = 0.0
    babble_env = babble_env.astype(np.float32)

    for i in range(n_samples):
        white = rng.standard_normal(win_len).astype(np.float32)
        spec = np.fft.rfft(white) * babble_env
        colored = np.fft.irfft(spec, n=win_len).astype(np.float32)
        # Slow syllabic amplitude modulation (3-12 Hz) like crowd babble
        f1 = rng.uniform(3.0, 9.0)
        f2 = rng.uniform(9.0, 18.0)
        p1, p2 = rng.uniform(0, 2 * np.pi, size=2)
        mod = 0.6 + 0.25 * np.sin(2 * np.pi * f1 * t + p1) + 0.15 * np.sin(2 * np.pi * f2 * t + p2)
        clip = colored * mod.astype(np.float32)
        if skaid_noise_bank is not None and len(skaid_noise_bank) > 0:
            real_n = skaid_noise_bank[int(rng.integers(0, len(skaid_noise_bank)))].astype(np.float32)
            # Normalize both to unit RMS and blend 50/50
            c_rms = max(float(np.sqrt(np.mean(clip ** 2))), 1e-12)
            r_rms = max(float(np.sqrt(np.mean(real_n ** 2))), 1e-12)
            clip = 0.55 * (clip / c_rms) + 0.45 * (real_n / r_rms)
        rms = max(float(np.sqrt(np.mean(clip ** 2))), 1e-12)
        out[i] = clip / rms
    return out


def add_noise_at_snr(
    X: np.ndarray,
    noise: np.ndarray,
    snr_db: float,
) -> np.ndarray:
    """Mix signal windows X with unit-RMS noise at exact per-window SNR (dB)."""
    sig_rms = np.sqrt(np.mean(X.astype(np.float64) ** 2, axis=1, keepdims=True))
    noi_rms = np.sqrt(np.mean(noise.astype(np.float64) ** 2, axis=1, keepdims=True))
    scale = (sig_rms / np.maximum(noi_rms, 1e-12)) * (10.0 ** (-snr_db / 20.0))
    return (X.astype(np.float64) + noise.astype(np.float64) * scale).astype(np.float32)
