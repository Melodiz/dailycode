"""PyTorch SupCon CQT-120 Full-Overfit engine, 28th 'noise' rejector, online adaptation & live t-SNE.

Manages:
- Loading base SupCon CQT-120 encoder from checkpoints/phase4/ablation_front_cqt/checkpoint.pt
- Pre-fitting & caching `m2_air_base` via Full Encoder Overfit (45 epochs, <10% Dict-LM WER)
- 28-class cosine head: 27 keys (a-z + space) + index 27 'noise' rejector
- Warm-started IncrementalTSNE (`live_tsne.py`) recomputed live from updated encoder weights
- Real-time online adaptation (`online_adapt_and_reembed`) every ~5 keystrokes or 2 seconds
- Incremental room sample + ambient room noise persistence (`room_samples.npz`, `room_noise.npz`)
- ReplayStore over target_m2_air_v1 and optional target_mbp_pro_v1 (table & pillow)
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import threading
import time
import wave
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

DEMO_DIR = Path(__file__).resolve().parent
ROOT = DEMO_DIR.parents[1]
if str(DEMO_DIR) not in sys.path:
    sys.path.insert(0, str(DEMO_DIR))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from eval.metrics import LETTERS_26_SPACE, load_corpus_arrays  # noqa: E402
from live_tsne import IncrementalTSNE, compute_cluster_separation  # noqa: E402
from models.encoders import build_encoder, inject_lora  # noqa: E402

TARGET_SR = 44100
WIN_SAMPLES = 4410
PRE_SAMPLES = 661

CLASSES_27 = list(LETTERS_26_SPACE)
CLASSES_28 = CLASSES_27 + ["noise"]
NOISE_IDX = 27
CLASS_TO_IDX = {c: i for i, c in enumerate(CLASSES_27)}
IDX_TO_CLASS = {i: c for i, c in enumerate(CLASSES_27)}

DEFAULT_BASE_CKPT = ROOT / "checkpoints" / "phase4" / "ablation_front_cqt" / "checkpoint.pt"
PROFILES_DIR = ROOT / "checkpoints" / "demo_profiles"
M2_AIR_DIR = ROOT / "datasets" / "processed" / "target_m2_air_v1"
NOISE_BANK_PATH = ROOT / "datasets" / "processed" / "noise_bank_v1" / "skaid_noise_bank.npy"


def select_device(prefer_mps: bool = True) -> torch.device:
    """Select Apple Silicon MPS if functional for CQT/STFT ops, else CPU."""
    if prefer_mps and hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        try:
            x = torch.randn(2, WIN_SAMPLES, device="mps")
            _ = torch.fft.rfft(x, dim=-1)
            win = torch.hann_window(512, device="mps")
            _ = torch.stft(x, n_fft=512, hop_length=64, window=win, return_complex=True)
            return torch.device("mps")
        except Exception:
            pass
    return torch.device("cpu")


def sanitize_profile_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip()).strip("_")
    if not cleaned:
        raise ValueError("Profile name must contain letters or digits.")
    return cleaned[:48]


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _atomic_torch_save(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    torch.save(payload, tmp)
    os.replace(tmp, path)


def _atomic_save_npz(path: Path, **arrays: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.stem + ".tmp.npz")
    np.savez(tmp, **arrays)
    os.replace(tmp, path)


class LightOverfitAugment(nn.Module):
    """Light device-matched jitter (+-1.5 ms shift, +-2 dB gain) for full encoder overfit."""

    def __init__(
        self,
        sample_rate: int = TARGET_SR,
        max_shift_ms: float = 1.5,
        max_gain_db: float = 2.0,
        p_shift: float = 0.7,
        p_gain: float = 0.6,
    ) -> None:
        super().__init__()
        self.max_shift = int(round(sample_rate * max_shift_ms / 1000.0))
        self.max_gain_db = float(max_gain_db)
        self.p_shift = float(p_shift)
        self.p_gain = float(p_gain)

    def forward(self, wav: torch.Tensor) -> torch.Tensor:
        x = wav
        B, T = x.shape
        if self.max_shift > 0:
            shifts = torch.randint(-self.max_shift, self.max_shift + 1, (B,), device=x.device)
            mask = torch.rand(B, device=x.device) < self.p_shift
            shifts = torch.where(mask, shifts, torch.zeros_like(shifts))
            idx = torch.arange(T, device=x.device)[None, :] - shifts[:, None]
            valid = (idx >= 0) & (idx < T)
            x = torch.gather(x, 1, idx.clamp(0, T - 1)) * valid.to(x.dtype)
        if self.max_gain_db > 0:
            db = (torch.rand(B, 1, device=x.device) * 2.0 - 1.0) * self.max_gain_db
            apply_g = (torch.rand(B, 1, device=x.device) < self.p_gain).to(x.dtype)
            x = x * torch.pow(10.0, (db * apply_g) / 20.0)
        return x


@torch.no_grad()
def _encode_batch(model: nn.Module, X: np.ndarray, device: torch.device, batch_size: int = 64) -> np.ndarray:
    if len(X) == 0:
        return np.zeros((0, 256), dtype=np.float32)
    was_training = model.training
    model.eval()
    outs = []
    for i in range(0, len(X), batch_size):
        xb = torch.from_numpy(np.ascontiguousarray(X[i : i + batch_size], dtype=np.float32)).to(device)
        eb = model(xb)
        outs.append(eb.detach().cpu().float().numpy())
    if was_training:
        model.train()
    E = np.concatenate(outs, axis=0).astype(np.float32)
    norms = np.maximum(np.linalg.norm(E, axis=1, keepdims=True), 1e-12)
    return (E / norms).astype(np.float32)


@torch.no_grad()
def _compute_stage2_prefix(
    model: nn.Module,
    X: np.ndarray,
    device: torch.device,
    aug: nn.Module | None = None,
    batch_size: int = 64,
) -> torch.Tensor:
    """Run frozen frontend + stem + stage1 + stage2 under no_grad -> CPU float16 (N, 128, 30, 35)."""
    if len(X) == 0:
        return torch.zeros((0, 128, 30, 35), dtype=torch.float16)
    was_training = model.training
    model.eval()
    if aug is not None:
        aug.train()
    chunks = []
    for i in range(0, len(X), batch_size):
        xb = torch.from_numpy(np.ascontiguousarray(X[i : i + batch_size], dtype=np.float32)).to(device)
        if aug is not None:
            xb = aug(xb)
        h = model.stage2(model.stage1(model.stem(model.frontend(xb))))
        chunks.append(h.detach().cpu().to(torch.float16))
    if was_training:
        model.train()
    if device.type == "mps":
        torch.mps.empty_cache()
    return torch.cat(chunks, dim=0)


def _encode_tail_from_prefix(model: nn.Module, h_stage2: torch.Tensor) -> torch.Tensor:
    """Run trainable full-rank tail (stage3 -> stage4 -> mean/std pool -> head -> L2 norm)."""
    x = model.stage4(model.stage3(h_stage2))
    mean = x.mean(dim=(-2, -1))
    std = torch.clamp(x.var(dim=(-2, -1), unbiased=False) + 1e-5, min=1e-5).sqrt()
    emb = model.head(torch.cat([mean, std], dim=1))
    return F.normalize(emb, p=2, dim=-1)


@torch.no_grad()
def _encode_tail_batch(model: nn.Module, H_cpu: torch.Tensor, device: torch.device, batch_size: int = 64) -> np.ndarray:
    if len(H_cpu) == 0:
        return np.zeros((0, 256), dtype=np.float32)
    was_training = model.training
    model.eval()
    outs = []
    for i in range(0, len(H_cpu), batch_size):
        hb = H_cpu[i : i + batch_size].to(device=device, dtype=torch.float32)
        eb = _encode_tail_from_prefix(model, hb)
        outs.append(eb.detach().cpu().float().numpy())
    if was_training:
        model.train()
    E = np.concatenate(outs, axis=0).astype(np.float32)
    norms = np.maximum(np.linalg.norm(E, axis=1, keepdims=True), 1e-12)
    return (E / norms).astype(np.float32)


@torch.no_grad()
def _compute_stage3_prefix(
    model: nn.Module,
    X: np.ndarray,
    device: torch.device,
    batch_size: int = 64,
) -> torch.Tensor:
    """Run frozen frontend..stage3 under no_grad -> CPU float16 (N, 256, 15, 18) for ultra-fast DAgger."""
    if len(X) == 0:
        return torch.zeros((0, 256, 15, 18), dtype=torch.float16)
    was_training = model.training
    model.eval()
    chunks = []
    for i in range(0, len(X), batch_size):
        xb = torch.from_numpy(np.ascontiguousarray(X[i : i + batch_size], dtype=np.float32)).to(device)
        h = model.stage3(model.stage2(model.stage1(model.stem(model.frontend(xb)))))
        chunks.append(h.detach().cpu().to(torch.float16))
    if was_training:
        model.train()
    return torch.cat(chunks, dim=0)


def _encode_stage4_tail(model: nn.Module, h_stage3: torch.Tensor) -> torch.Tensor:
    """Run fast trainable DAgger tail (stage4 -> mean/std pool -> head -> L2 norm)."""
    x = model.stage4(h_stage3)
    mean = x.mean(dim=(-2, -1))
    std = torch.clamp(x.var(dim=(-2, -1), unbiased=False) + 1e-5, min=1e-5).sqrt()
    emb = model.head(torch.cat([mean, std], dim=1))
    return F.normalize(emb, p=2, dim=-1)


@torch.no_grad()
def _encode_stage4_batch(model: nn.Module, H3_cpu: torch.Tensor, device: torch.device, batch_size: int = 64) -> np.ndarray:
    if len(H3_cpu) == 0:
        return np.zeros((0, 256), dtype=np.float32)
    was_training = model.training
    model.eval()
    outs = []
    for i in range(0, len(H3_cpu), batch_size):
        hb = H3_cpu[i : i + batch_size].to(device=device, dtype=torch.float32)
        eb = _encode_stage4_tail(model, hb)
        outs.append(eb.detach().cpu().float().numpy())
    if was_training:
        model.train()
    E = np.concatenate(outs, axis=0).astype(np.float32)
    norms = np.maximum(np.linalg.norm(E, axis=1, keepdims=True), 1e-12)
    return (E / norms).astype(np.float32)


def _eval_metrics_27(E: np.ndarray, y: np.ndarray, W_28: np.ndarray, scale: float) -> dict[str, Any]:
    """Evaluate 27-key classification metrics (rows 0..26 of W_28)."""
    if len(y) == 0:
        return {"top1": 0.0, "top3": 0.0, "per_key_acc": {}, "n_val": 0}
    W_27 = W_28[: len(CLASSES_27)]
    scores = (E @ W_27.T) * scale
    pred = np.argmax(scores, axis=1)
    top1 = float(np.mean(pred == y))
    top3_idx = np.argpartition(scores, -3, axis=1)[:, -3:]
    top3 = float(np.mean(np.any(top3_idx == y[:, None], axis=1)))
    per_key_acc: dict[str, float] = {}
    for cid, key in enumerate(CLASSES_27):
        m = y == cid
        if np.any(m):
            per_key_acc[key] = round(float(np.mean(pred[m] == cid)), 4)
    return {
        "top1": round(top1, 4),
        "top3": round(top3, 4),
        "per_key_acc": per_key_acc,
        "n_val": int(len(y)),
    }


def _synthesize_non_keystroke_noise(n_samples: int, seed: int = 3025) -> np.ndarray:
    """Generate diverse speech-formant, colored ambient, and room-hum non-keystroke windows."""
    if n_samples <= 0:
        return np.zeros((0, WIN_SAMPLES), dtype=np.float32)
    rng = np.random.default_rng(seed)
    freqs = np.fft.rfftfreq(WIN_SAMPLES, d=1.0 / TARGET_SR)
    t_ax = np.arange(WIN_SAMPLES, dtype=np.float32) / float(TARGET_SR)
    out = np.zeros((n_samples, WIN_SAMPLES), dtype=np.float32)

    for i in range(n_samples):
        mode = i % 3
        white = rng.standard_normal(WIN_SAMPLES).astype(np.float32)
        if mode == 0:
            # Colored room ambient noise (white/pink/brown mix at -55..-26 dBFS)
            exp = float(rng.uniform(0.3, 1.3))
            env = 1.0 / np.power(np.maximum(freqs, 60.0), exp * 0.5)
            env[0] = 0.0
            sig = np.fft.irfft(np.fft.rfft(white) * env, n=WIN_SAMPLES).astype(np.float32)
            target_rms = float(10.0 ** (rng.uniform(-55.0, -26.0) / 20.0))
        elif mode == 1:
            # Sustained low/mid-freq speech-formant / vocal vowel bursts (120-1400 Hz, smooth envelope)
            f1 = float(rng.uniform(140.0, 520.0))
            f2 = float(rng.uniform(650.0, 1450.0))
            bw = 180.0
            band = np.exp(-0.5 * ((freqs - f1) / 90.0) ** 2) + 0.7 * np.exp(-0.5 * ((freqs - f2) / bw) ** 2)
            band[freqs > 2200.0] *= 0.05
            sig = np.fft.irfft(np.fft.rfft(white) * band, n=WIN_SAMPLES).astype(np.float32)
            # Slow syllabic amplitude modulation (5-12 Hz), NOT sharp impulse
            mod_f = float(rng.uniform(4.0, 12.0))
            phase = float(rng.uniform(0.0, 2.0 * np.pi))
            sig = sig * (0.65 + 0.35 * np.sin(2.0 * np.pi * mod_f * t_ax + phase))
            target_rms = float(10.0 ** (rng.uniform(-42.0, -20.0) / 20.0))
        else:
            # Sustained HVAC / fan / rustle hum
            f0 = float(rng.uniform(90.0, 320.0))
            sig = (
                0.5 * np.sin(2.0 * np.pi * f0 * t_ax)
                + 0.3 * np.sin(2.0 * np.pi * 2.0 * f0 * t_ax + 0.7)
                + 0.2 * white
            ).astype(np.float32)
            target_rms = float(10.0 ** (rng.uniform(-52.0, -24.0) / 20.0))

        cur_rms = max(float(np.sqrt(np.mean(sig ** 2))), 1e-8)
        out[i] = (sig * (target_rms / cur_rms)).astype(np.float32)

    return out


def _build_noise_windows(
    n_samples: int,
    room_noise_X: np.ndarray | None = None,
    skaid_bank: np.ndarray | None = None,
    seed: int = 3025,
) -> np.ndarray:
    """Assemble balanced negative 'noise' class from real room floor + SKAID + synthetic speech/hum."""
    if n_samples <= 0:
        return np.zeros((0, WIN_SAMPLES), dtype=np.float32)
    rng = np.random.default_rng(seed)
    chunks: list[np.ndarray] = []

    # 1. Real captured room ambient / quiet-gap windows (up to 45% of noise pool)
    if room_noise_X is not None and len(room_noise_X) > 0:
        n_room = min(max(len(room_noise_X), n_samples // 3), int(round(n_samples * 0.45)))
        idx = rng.integers(0, len(room_noise_X), size=n_room)
        rn = room_noise_X[idx].copy()
        for j in range(n_room):
            shift = int(rng.integers(0, WIN_SAMPLES))
            gain = float(10.0 ** (rng.uniform(-4.0, 4.0) / 20.0))
            rn[j] = np.roll(rn[j], shift) * gain
        chunks.append(rn.astype(np.float32))

    # 2. Real SKAID ambient clips if available locally (up to 25%)
    n_rem = n_samples - sum(len(c) for c in chunks)
    if n_rem > 0 and skaid_bank is not None and len(skaid_bank) > 0:
        n_sk = max(1, min(n_rem // 2, int(round(n_samples * 0.25))))
        idx = rng.integers(0, len(skaid_bank), size=n_sk)
        sk = skaid_bank[idx].astype(np.float32, copy=True)
        for j in range(n_sk):
            shift = int(rng.integers(0, WIN_SAMPLES))
            gain = float(10.0 ** (rng.uniform(-6.0, 4.0) / 20.0))
            sk[j] = np.roll(sk[j], shift) * gain
        chunks.append(sk)

    # 3. Synthetic speech-formant / colored ambient / HVAC hum for remaining
    n_rem = max(0, n_samples - sum(len(c) for c in chunks))
    if n_rem > 0:
        chunks.append(_synthesize_non_keystroke_noise(n_rem, seed=seed + 17))

    out = np.concatenate(chunks, axis=0)[:n_samples]
    perm = rng.permutation(len(out))
    return np.ascontiguousarray(out[perm], dtype=np.float32)


def load_m2_air_support_and_val(
    target_dir: Path = M2_AIR_DIR,
    max_val_per_key: int = 12,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Load 27-class m2_air support (train) and balanced session-disjoint query (val/probe cloud)."""
    df, X = load_corpus_arrays(target_dir, preload_ram=True)
    sup_df = df[(df["split"] == "support") & (df["matched"] == True) & (df["key_label"].isin(CLASSES_27))]
    qry_df = df[(df["split"] == "query") & (df["matched"] == True) & (df["key_label"].isin(CLASSES_27))]

    s_idx = sup_df.index.to_numpy(dtype=np.int64)
    y_sup = np.array([CLASS_TO_IDX[k] for k in sup_df["key_label"].tolist()], dtype=np.int64)

    # Balanced ~300-point probe cloud from query split across all 27 keys
    q_indices = []
    seen_per_key: dict[str, int] = {}
    for idx, k in zip(qry_df.index.tolist(), qry_df["key_label"].tolist()):
        c = seen_per_key.get(k, 0)
        if c >= max_val_per_key:
            continue
        seen_per_key[k] = c + 1
        q_indices.append(int(idx))
    q_idx = np.asarray(q_indices, dtype=np.int64)
    y_val = np.array([CLASS_TO_IDX[df.at[i, "key_label"]] for i in q_indices], dtype=np.int64)
    return X[s_idx], y_sup, X[q_idx], y_val


class AcousticModelEngine:
    """Holds SupCon CQT-120 encoder, 28-class cosine head, online optimizer & IncrementalTSNE."""

    def __init__(
        self,
        base_ckpt_path: Path = DEFAULT_BASE_CKPT,
        profiles_dir: Path = PROFILES_DIR,
        m2_air_dir: Path = M2_AIR_DIR,
        prefer_mps: bool = True,
    ) -> None:
        self.base_ckpt_path = Path(base_ckpt_path)
        self.profiles_dir = Path(profiles_dir)
        self.m2_air_dir = Path(m2_air_dir)
        self.profiles_dir.mkdir(parents=True, exist_ok=True)

        self.device = select_device(prefer_mps=prefer_mps)
        ckpt = torch.load(self.base_ckpt_path, map_location="cpu", weights_only=False)
        self.frontend_name: str = str(ckpt.get("frontend", "cqt"))
        self.emb_dim: int = int(ckpt.get("emb_dim", 256))
        self.base_state_dict: dict[str, torch.Tensor] = {
            k: v.detach().cpu().clone() for k, v in ckpt["encoder"].items()
        }

        self._base_data_cache: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None = None
        self._skaid_bank: np.ndarray | None = None
        if NOISE_BANK_PATH.exists():
            try:
                self._skaid_bank = np.load(NOISE_BANK_PATH).astype(np.float32)
            except Exception:
                self._skaid_bank = None

        # Active profile state
        self.active_profile: str | None = None
        self.model: nn.Module | None = None
        self.head_w_t: nn.Parameter | None = None       # (28, 256) on device
        self.head_w_norm: np.ndarray | None = None      # (28, 256) float32 CPU
        self.scale: float = 18.0
        self.temperature: float = 1.4
        self.active_meta: dict[str, Any] = {}
        self.trajectory: list[dict[str, Any]] = []
        self.live_tsne = IncrementalTSNE(perplexity=24.0)

        # Online calibration state & stage2 caches (frozen frontend+stem+stage1+stage2 is shared across profiles)
        self._online_opt: torch.optim.Optimizer | None = None
        self._online_step: int = 0
        self._online_aug = LightOverfitAugment(max_shift_ms=3.5, max_gain_db=2.5, p_shift=0.75, p_gain=0.65).to(self.device)
        self._probe_H_cache: torch.Tensor | None = None
        self._base_sup_H_cache: torch.Tensor | None = None
        self._noise_H_cache: torch.Tensor | None = None
        self._noise_H_room_count: int = -1
        self._live_noise_proto: np.ndarray | None = None

        # Cached stage3 fast-DAgger state (only stage4 + head + head_w trained on hard mistakes + anchors)
        self._dagger_opt: torch.optim.Optimizer | None = None
        self._dagger_H3_room: list[torch.Tensor] = []
        self._dagger_is_err: list[bool] = []
        self._dagger_recent_correct: list[bool] = []
        self._dagger_errors_total: int = 0
        self._dagger_step_count: int = 0
        self._dagger_anchor_H3: torch.Tensor | None = None
        self._dagger_anchor_y: np.ndarray | None = None
        self._dagger_probe_H3: torch.Tensor | None = None
        self._dagger_noise_H3: torch.Tensor | None = None
        self._dagger_noise_room_count: int = -1
        self._room_hard_noise_X: list[np.ndarray] = []
        self._dagger_H3_hard_noise: list[torch.Tensor] = []
        self._dagger_hard_noise_blocked: int = 0
        self._dagger_hard_noise_fp: int = 0

        # Room samples & ambient noise cache for active profile
        self._room_X: list[np.ndarray] = []
        self._room_H: list[torch.Tensor] = []
        self._room_y: list[int] = []
        self._room_ts: list[float] = []
        self._room_snr: list[float] = []
        self._room_noise_X: list[np.ndarray] = []

        self.infer_lock = threading.Lock()

    def _get_base_data(self) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        if self._base_data_cache is None:
            self._base_data_cache = load_m2_air_support_and_val(self.m2_air_dir)
        return self._base_data_cache

    def _build_fresh_encoder(self) -> nn.Module:
        enc = build_encoder(frontend=self.frontend_name, emb_dim=self.emb_dim, spec_aug=None)
        enc.load_state_dict(self.base_state_dict, strict=True)
        return enc.to(self.device)

    def _build_fresh_lora_encoder(self, rank: int = 8) -> tuple[nn.Module, list[nn.Parameter]]:
        enc = build_encoder(frontend=self.frontend_name, emb_dim=self.emb_dim, spec_aug=None)
        enc.load_state_dict(self.base_state_dict, strict=True)
        lora_params = inject_lora(enc, rank=rank, alpha=rank * 2.0)
        return enc.to(self.device), lora_params

    def list_profiles(self) -> list[dict[str, Any]]:
        out = []
        if not self.profiles_dir.exists():
            return out
        for p in sorted(self.profiles_dir.iterdir()):
            meta_p = p / "meta.json"
            if p.is_dir() and meta_p.exists():
                try:
                    meta = json.loads(meta_p.read_text(encoding="utf-8"))
                    out.append(meta)
                except Exception:
                    continue
        out.sort(key=lambda m: (0 if m.get("name") == "m2_air_base" else 1, m.get("name", "")))
        return out

    def ensure_base_profile(self, profile_name: str = "m2_air_base") -> dict[str, Any]:
        pdir = self.profiles_dir / profile_name
        has_full = (pdir / "full_model.pt").exists()
        has_tsne = (pdir / "tsne_state.npz").exists()
        has_meta = (pdir / "meta.json").exists()
        if has_full and has_tsne and has_meta:
            return self.load_profile(profile_name)

        X_sup, y_sup, X_val, y_val = self._get_base_data()
        x_parts = [X_sup]
        y_parts = [y_sup]
        w_parts = [np.ones(len(X_sup), dtype=np.float32)]

        extra_sessions = 0
        for bak_name in ("m2_air_room_nov28", "m2_air_room_nov29_backup"):
            bak_npz = self.profiles_dir / bak_name / "room_samples.npz"
            if bak_npz.exists():
                try:
                    d = np.load(bak_npz)
                    Xb = d["X"].astype(np.float32)
                    yb = d["y"].astype(np.int64)
                    if len(Xb) > 0:
                        x_parts.append(Xb)
                        y_parts.append(yb)
                        w_parts.append(np.full(len(Xb), 1.2, dtype=np.float32))
                        extra_sessions += 1
                except Exception:
                    pass

        X_train = np.concatenate(x_parts, axis=0)
        y_train = np.concatenate(y_parts, axis=0)
        weights = np.concatenate(w_parts, axis=0)
        train_mode = "full_overfit_m2_air_multisession" if extra_sessions > 0 else "full_overfit_m2_air_support"

        room_noise_arr = None
        rn_npz = pdir / "room_noise.npz"
        if rn_npz.exists():
            try:
                room_noise_arr = np.load(rn_npz)["X"].astype(np.float32)
            except Exception:
                room_noise_arr = None
        n_rn = 0 if room_noise_arr is None else len(room_noise_arr)

        fit_epochs = 10
        print(
            f"[demo] Fitting full-overfit 28-class '{profile_name}' on {self.device} "
            f"(SupCon {self.frontend_name.upper()} Full-FT, {len(X_train)} train / {len(X_val)} probe, "
            f"extra_sessions={extra_sessions}, room_noise={n_rn})...",
            flush=True,
        )
        t0 = time.time()

        def _log_snap(ev: dict[str, Any]) -> None:
            fr = ev.get("frame")
            if fr is not None:
                print(
                    f"[demo]   ep {ev['epoch']:02d}/{fit_epochs} | val_top1={fr['val_top1']*100:.2f}% | "
                    f"val_top3={fr['val_top3']*100:.2f}% | sep={fr['cluster_sep']:.3f} | loss={ev.get('loss')}",
                    flush=True,
                )

        self._fit_and_save_profile(
            profile_name=profile_name,
            X_train_27=X_train,
            y_train_27=y_train,
            weights_27=weights,
            X_probe=X_val,
            y_probe=y_val,
            X_room_vis=None,
            y_room_vis=None,
            X_room_val=None,
            y_room_val=None,
            room_noise_X=room_noise_arr,
            epochs=fit_epochs,
            seed=3124,
            train_mode=train_mode,
            init_mode="m2_air_base",
            room_counts={},
            progress_cb=_log_snap,
        )
        print(f"[demo] Fitted '{profile_name}' in {time.time() - t0:.1f}s (extra_sessions={extra_sessions})", flush=True)
        return self.load_profile(profile_name)

    def create_profile(self, name: str, init_mode: str = "m2_air_base", clone_from: str = "m2_air_base") -> dict[str, Any]:
        clean = sanitize_profile_name(name)
        pdir = self.profiles_dir / clean
        if pdir.exists() and (pdir / "meta.json").exists() and (pdir / "full_model.pt").exists():
            return self.load_profile(clean)
        pdir.mkdir(parents=True, exist_ok=True)

        mode = "pretrained_supcon" if init_mode == "pretrained_supcon" else "m2_air_base"
        now = datetime.now(timezone.utc).isoformat()

        if mode == "m2_air_base":
            src_dir = self.profiles_dir / clone_from
            if not (src_dir / "full_model.pt").exists():
                self.ensure_base_profile(clone_from)
            for fname in ("full_model.pt", "tsne_state.npz", "embeddings.json"):
                if (src_dir / fname).exists():
                    (pdir / fname).write_bytes((src_dir / fname).read_bytes())
            base_meta = json.loads((src_dir / "meta.json").read_text(encoding="utf-8"))
            meta = {
                **base_meta,
                "name": clean,
                "init_mode": "m2_air_base",
                "parent_profile": clone_from,
                "created_at": now,
                "updated_at": now,
                "room_sample_total": 0,
                "room_noise_total": 0,
                "room_counts": {k: 0 for k in CLASSES_27},
                "room_val_top1": None,
                "room_val_top3": None,
                "room_val_n": 0,
                "train_mode": "warm_start_m2_air_base",
                "room_floor_dbfs": None,
                "sync_offset_ms": 53.0,
            }
            _atomic_write_json(pdir / "meta.json", meta)
            return self.load_profile(clean)

        # Fresh Pretrained SupCon (uncalibrated Fig 4a starting cloud -> watches clustering live!)
        model = self._build_fresh_encoder()
        _, _, X_val, y_val = self._get_base_data()
        E_val = _encode_batch(model, X_val, device=self.device, batch_size=64)

        # Initialize 28-class head_w from unadapted pretrained prototypes (27 keys + noise)
        X_sup, y_sup, _, _ = self._get_base_data()
        E_sup = _encode_batch(model, X_sup, device=self.device, batch_size=64)
        noise_w = _build_noise_windows(60, seed=3124)
        E_noise = _encode_batch(model, noise_w, device=self.device, batch_size=64)

        head_np = np.zeros((len(CLASSES_28), self.emb_dim), dtype=np.float32)
        for c in range(len(CLASSES_27)):
            m = y_sup == c
            if np.any(m):
                p = E_sup[m].mean(axis=0)
                head_np[c] = p / max(float(np.linalg.norm(p)), 1e-8)
        np_mean = E_noise.mean(axis=0)
        head_np[NOISE_IDX] = np_mean / max(float(np.linalg.norm(np_mean)), 1e-8)

        scale = 18.0
        val_met = _eval_metrics_27(E_val, y_val, head_np, scale)
        tsne = IncrementalTSNE(perplexity=24.0)
        val_labels = [CLASSES_27[int(i)] for i in y_val]
        tsne.initialize(E_val, y_val, val_labels, is_room=[False] * len(y_val), init_steps=80, seed=3124)
        tsne.save_state(pdir / "tsne_state.npz")

        _atomic_torch_save(
            pdir / "full_model.pt",
            {
                "profile_name": clean,
                "frontend": self.frontend_name,
                "emb_dim": self.emb_dim,
                "scale": scale,
                "temperature": 1.4,
                "classes": CLASSES_28,
                "encoder": {k: v.detach().cpu().clone() for k, v in model.state_dict().items()},
                "head_w": torch.from_numpy(head_np),
            },
        )
        frame0 = tsne.export_frame(
            epoch=0,
            val_top1=val_met["top1"],
            val_top3=val_met["top3"],
            room_val_top1=None,
            room_val_n=0,
        )
        _atomic_write_json(
            pdir / "embeddings.json",
            {
                "profile_name": clean,
                "frame": frame0,
                "trajectory": [frame0],
                "per_key_acc": val_met["per_key_acc"],
            },
        )
        meta = {
            "name": clean,
            "base_model": f"SupCon {self.frontend_name.upper()} Full-FT",
            "frontend": self.frontend_name,
            "device_fitted": str(self.device),
            "init_mode": "pretrained_supcon",
            "classes": CLASSES_28,
            "n_classes": len(CLASSES_28),
            "created_at": now,
            "updated_at": now,
            "train_mode": "fresh_pretrained_supcon",
            "train_samples": 0,
            "val_top1": val_met["top1"],
            "val_top3": val_met["top3"],
            "val_n": val_met["n_val"],
            "cluster_sep": frame0["cluster_sep"],
            "room_val_top1": None,
            "room_val_top3": None,
            "room_val_n": 0,
            "room_sample_total": 0,
            "room_noise_total": 0,
            "room_counts": {k: 0 for k in CLASSES_27},
            "per_key_acc": val_met["per_key_acc"],
            "room_floor_dbfs": None,
            "sync_offset_ms": 53.0,
            "fit_elapsed_sec": 0.0,
        }
        _atomic_write_json(pdir / "meta.json", meta)
        return self.load_profile(clean)

    def load_profile(self, profile_name: str) -> dict[str, Any]:
        pdir = self.profiles_dir / profile_name
        full_p = pdir / "full_model.pt"
        adap_p = pdir / "adapter.pt"
        if not full_p.exists() and not adap_p.exists():
            raise FileNotFoundError(f"Profile '{profile_name}' not found at {pdir}")

        if full_p.exists():
            payload = torch.load(full_p, map_location="cpu", weights_only=False)
            model = self._build_fresh_encoder()
            model.load_state_dict(payload["encoder"], strict=True)
            head_t = payload["head_w"].detach().cpu().float()
            # Pad 27-class legacy head to 28 if needed
            if head_t.shape[0] == len(CLASSES_27):
                noise_row = torch.randn(1, head_t.shape[1]) * 0.01
                head_t = torch.cat([head_t, noise_row], dim=0)
            scale = float(payload.get("scale", 18.0))
            temperature = float(payload.get("temperature", 1.4))
        else:
            # Backward compatibility with LoRA-only adapter.pt
            adapter = torch.load(adap_p, map_location="cpu", weights_only=False)
            rank = int(adapter.get("rank", 8))
            model, _ = self._build_fresh_lora_encoder(rank=rank)
            model.load_state_dict(adapter["lora_state"], strict=False)
            head_t = adapter["head_w"].detach().cpu().float()
            if head_t.shape[0] == len(CLASSES_27):
                head_t = torch.cat([head_t, torch.randn(1, head_t.shape[1]) * 0.01], dim=0)
            scale = float(adapter.get("scale", 18.0))
            temperature = float(adapter.get("temperature", 1.4))

        model.eval()
        self.model = model
        self.head_w_t = nn.Parameter(head_t.to(self.device))
        self._sync_head_norm()
        self.scale = scale
        self.temperature = temperature
        self.active_profile = profile_name
        self._online_opt = None
        self._online_step = 0
        self._dagger_opt = None
        self._dagger_H3_room = []
        self._dagger_is_err = []
        self._dagger_recent_correct = []
        self._dagger_errors_total = 0
        self._dagger_step_count = 0

        self.active_meta = json.loads((pdir / "meta.json").read_text(encoding="utf-8"))
        self._dagger_errors_total = int(self.active_meta.get("dagger_errors_total") or 0)
        self._dagger_step_count = int(self.active_meta.get("dagger_updates") or 0)
        self._dagger_H3_hard_noise = []
        self._dagger_hard_noise_blocked = 0
        self._dagger_hard_noise_fp = 0
        self._load_room_samples(profile_name)
        self._load_room_noise(profile_name)
        self._load_room_hard_noise(profile_name)
        self._live_noise_proto = None
        if self._room_noise_X:
            self.set_live_floor_noise(self._room_noise_X[:40])

        # Load t-SNE manifold state
        tsne_p = pdir / "tsne_state.npz"
        emb_p = pdir / "embeddings.json"
        if tsne_p.exists():
            self.live_tsne = IncrementalTSNE.load_state(tsne_p, perplexity=24.0)
        else:
            _, _, X_val, y_val = self._get_base_data()
            E_val = _encode_batch(self.model, X_val, device=self.device, batch_size=64)
            self.live_tsne = IncrementalTSNE(perplexity=24.0)
            self.live_tsne.initialize(E_val, y_val, [CLASSES_27[int(i)] for i in y_val], init_steps=60)
            self.live_tsne.save_state(tsne_p)

        self.trajectory = []
        if emb_p.exists():
            try:
                emb_j = json.loads(emb_p.read_text(encoding="utf-8"))
                self.trajectory = emb_j.get("trajectory", [])
            except Exception:
                self.trajectory = []

        # Warm up one dummy forward pass so first live keystroke is fast (<15 ms)
        with torch.inference_mode():
            dummy = torch.zeros(1, WIN_SAMPLES, dtype=torch.float32, device=self.device)
            _ = self.model(dummy)
            if self.device.type == "mps":
                torch.mps.synchronize()

        return self.active_meta

    def _sync_head_norm(self) -> None:
        assert self.head_w_t is not None
        hw = self.head_w_t.detach().cpu().float().numpy()
        norms = np.maximum(np.linalg.norm(hw, axis=1, keepdims=True), 1e-8)
        self.head_w_norm = (hw / norms).astype(np.float32)

    def _load_room_samples(self, profile_name: str) -> None:
        npz_path = self.profiles_dir / profile_name / "room_samples.npz"
        self._room_X = []
        self._room_H = []
        self._room_y = []
        self._room_ts = []
        self._room_snr = []
        if npz_path.exists():
            data = np.load(npz_path)
            X = data["X"].astype(np.float32)
            y = data["y"].astype(np.int64)
            ts = data["timestamps"].astype(np.float64)
            snr = data["snr_db"].astype(np.float32)
            for i in range(len(y)):
                self._room_X.append(X[i])
                self._room_y.append(int(y[i]))
                self._room_ts.append(float(ts[i]))
                self._room_snr.append(float(snr[i]))

    def _load_room_noise(self, profile_name: str) -> None:
        npz_path = self.profiles_dir / profile_name / "room_noise.npz"
        self._room_noise_X = []
        if npz_path.exists():
            data = np.load(npz_path)
            X = data["X"].astype(np.float32)
            for i in range(len(X)):
                self._room_noise_X.append(X[i])

    def _load_room_hard_noise(self, profile_name: str) -> None:
        npz_path = self.profiles_dir / profile_name / "room_hard_noise.npz"
        self._room_hard_noise_X = []
        if npz_path.exists():
            data = np.load(npz_path)
            X = data["X"].astype(np.float32)
            for i in range(len(X)):
                self._room_hard_noise_X.append(X[i])
            self.active_meta["room_hard_noise_total"] = len(self._room_hard_noise_X)

    def get_room_counts(self) -> dict[str, int]:
        counts = {k: 0 for k in CLASSES_27}
        for yi in self._room_y:
            if 0 <= yi < len(CLASSES_27):
                counts[CLASSES_27[yi]] += 1
        return counts

    def add_room_sample(
        self,
        key_label: str,
        win_4410: np.ndarray,
        snr_db: float,
        timestamp: float | None = None,
        flush_disk: bool = True,
    ) -> dict[str, Any]:
        if self.active_profile is None:
            raise RuntimeError("No active profile loaded")
        if key_label not in CLASS_TO_IDX:
            raise ValueError(f"Unsupported key_label '{key_label}' (expected a-z or space)")
        w = np.asarray(win_4410, dtype=np.float32).ravel()
        if w.size != WIN_SAMPLES:
            raise ValueError(f"Expected {WIN_SAMPLES} samples, got {w.size}")

        self._room_X.append(w.copy())
        self._room_y.append(CLASS_TO_IDX[key_label])
        self._room_ts.append(float(timestamp if timestamp is not None else time.time()))
        self._room_snr.append(float(snr_db))

        counts = self.get_room_counts()
        self.active_meta["room_sample_total"] = len(self._room_y)
        self.active_meta["room_counts"] = counts
        self.active_meta["updated_at"] = datetime.now(timezone.utc).isoformat()

        if flush_disk:
            self.flush_room_samples()

        return {
            "key_label": key_label,
            "total_room_samples": len(self._room_y),
            "counts": counts,
            "min_key_count": min(counts.values()) if counts else 0,
            "snr_db": round(float(snr_db), 2),
        }

    def add_room_noise_windows(self, windows: list[np.ndarray], max_keep: int = 240) -> int:
        if self.active_profile is None or not windows:
            return len(self._room_noise_X)
        for w in windows:
            arr = np.asarray(w, dtype=np.float32).ravel()
            if arr.size == WIN_SAMPLES and not np.all(arr == 0.0):
                self._room_noise_X.append(arr.copy())
        if len(self._room_noise_X) > max_keep:
            self._room_noise_X = self._room_noise_X[-max_keep:]
        self.active_meta["room_noise_total"] = len(self._room_noise_X)
        pdir = self.profiles_dir / self.active_profile
        _atomic_save_npz(pdir / "room_noise.npz", X=np.stack(self._room_noise_X, axis=0).astype(np.float32))
        _atomic_write_json(pdir / "meta.json", self.active_meta)
        return len(self._room_noise_X)

    def flush_room_samples(self) -> None:
        if self.active_profile is None:
            return
        pdir = self.profiles_dir / self.active_profile
        if self._room_y:
            _atomic_save_npz(
                pdir / "room_samples.npz",
                X=np.stack(self._room_X, axis=0).astype(np.float32),
                y=np.asarray(self._room_y, dtype=np.int64),
                timestamps=np.asarray(self._room_ts, dtype=np.float64),
                snr_db=np.asarray(self._room_snr, dtype=np.float32),
            )
        if self._room_noise_X:
            _atomic_save_npz(
                pdir / "room_noise.npz",
                X=np.stack(self._room_noise_X, axis=0).astype(np.float32),
            )
        if self._room_hard_noise_X:
            _atomic_save_npz(
                pdir / "room_hard_noise.npz",
                X=np.stack(self._room_hard_noise_X, axis=0).astype(np.float32),
            )
        _atomic_write_json(pdir / "meta.json", self.active_meta)

    def update_profile_calibration_meta(
        self,
        room_floor_dbfs: float | None = None,
        sync_offset_ms: float | None = None,
    ) -> dict[str, Any]:
        if self.active_profile is None:
            return {}
        if room_floor_dbfs is not None:
            self.active_meta["room_floor_dbfs"] = round(float(room_floor_dbfs), 2)
        if sync_offset_ms is not None:
            self.active_meta["sync_offset_ms"] = round(float(sync_offset_ms), 2)
        self.active_meta["updated_at"] = datetime.now(timezone.utc).isoformat()
        _atomic_write_json(self.profiles_dir / self.active_profile / "meta.json", self.active_meta)
        return self.active_meta

    def set_live_floor_noise(self, noise_windows: list[np.ndarray] | np.ndarray) -> bool:
        """Build an L2-normalized zero-training ambient floor embedding prototype from room noise windows."""
        if self.model is None:
            return False
        clean: list[np.ndarray] = []
        rms_vals: list[float] = []
        for w in noise_windows:
            arr = np.asarray(w, dtype=np.float32).ravel()
            if arr.size == WIN_SAMPLES and not np.all(arr == 0.0):
                clean.append(arr)
                rms_vals.append(float(np.sqrt(np.mean(arr.astype(np.float64) ** 2))))
        if not clean:
            self._live_noise_proto = None
            return False
        order = np.argsort(np.asarray(rms_vals))[:40]
        arr_batch = np.stack([clean[int(i)] for i in order], axis=0).astype(np.float32)
        E_noise = _encode_batch(self.model, arr_batch, device=self.device, batch_size=32)
        proto = E_noise.mean(axis=0)
        norm = float(np.linalg.norm(proto))
        if norm < 1e-8:
            self._live_noise_proto = None
            return False
        self._live_noise_proto = (proto / norm).astype(np.float32)
        return True

    @torch.inference_mode()
    def predict_window(self, win_4410: np.ndarray, snr_db: float | None = None) -> dict[str, Any]:
        """Single-keystroke inference (<25 ms target) + 28th noise/floor-proto gate + full 27-key probs + <1 ms t-SNE."""
        assert self.model is not None and self.head_w_norm is not None

        t0 = time.perf_counter()
        x = torch.from_numpy(np.ascontiguousarray(win_4410, dtype=np.float32).reshape(1, WIN_SAMPLES)).to(self.device)
        emb_t = self.model(x)
        if self.device.type == "mps":
            torch.mps.synchronize()
        emb = emb_t[0].detach().cpu().float().numpy()
        emb = emb / max(float(np.linalg.norm(emb)), 1e-12)

        logits_28 = (emb @ self.head_w_norm.T) * self.scale
        scaled = logits_28 / max(self.temperature, 1e-6)
        scaled = scaled - float(np.max(scaled))
        probs_28 = np.exp(scaled)
        probs_28 = probs_28 / float(np.sum(probs_28))

        noise_prob = float(probs_28[NOISE_IDX])
        floor_sim = float(emb @ self._live_noise_proto) if self._live_noise_proto is not None else 0.0

        logits_27 = logits_28[: len(CLASSES_27)]
        probs_27 = probs_28[: len(CLASSES_27)]
        p27_sum = max(float(np.sum(probs_27)), 1e-9)
        probs_27 = probs_27 / p27_sum
        max_key_prob = float(np.max(probs_27))

        loud_click = snr_db is not None and float(snr_db) >= 16.0
        is_noise = bool(
            noise_prob >= 0.55
            or (int(np.argmax(logits_28)) == NOISE_IDX and noise_prob >= 0.42)
            or (not loud_click and int(np.argmax(logits_28)) == NOISE_IDX and noise_prob >= 0.35)
            or (not loud_click and self._live_noise_proto is not None and floor_sim >= 0.75 and max_key_prob < 0.38)
        )

        xy = self.live_tsne.project_point(emb, k=7, refine_steps=5)
        infer_ms = (time.perf_counter() - t0) * 1000.0

        order = np.argsort(logits_27)[::-1]
        top3 = []
        nearest_centroids = []
        centroids = self.live_tsne.centroids
        for idx in order[:3]:
            i = int(idx)
            key = CLASSES_27[i]
            ch = " " if key == "space" else key
            p = float(probs_27[i])
            top3.append({
                "idx": i,
                "key": key,
                "char": ch,
                "prob": round(p, 4),
                "logit": round(float(logits_27[i]), 3),
            })
            if key in centroids:
                cx, cy = centroids[key]
                nearest_centroids.append({
                    "key": key,
                    "char": ch,
                    "cx": cx,
                    "cy": cy,
                    "prob": round(p, 4),
                })

        probs_27_map = {CLASSES_27[i]: round(float(probs_27[i]), 4) for i in range(len(CLASSES_27))}

        return {
            "logits": logits_27.astype(np.float64),
            "probs": probs_27.astype(np.float64),
            "probs_27": probs_27_map,
            "noise_prob": round(noise_prob, 4),
            "floor_sim": round(floor_sim, 4),
            "is_noise": is_noise,
            "top3": top3,
            "emb_2d": xy,
            "nearest_centroids": nearest_centroids,
            "infer_ms": round(infer_ms, 2),
        }

    @torch.inference_mode()
    def predict_batch_windows(self, X: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Batch-encode waveforms -> (logits_27 (N,27), emb_256 (N,256), emb_2d (N,2))."""
        assert self.model is not None and self.head_w_norm is not None
        E = _encode_batch(self.model, X, device=self.device, batch_size=64)
        logits_27 = (E @ self.head_w_norm[: len(CLASSES_27)].T) * self.scale
        xy = self.live_tsne.project_batch(E)
        return logits_27.astype(np.float64), E, xy.astype(np.float32)

    def _build_vis_cloud(
        self,
        X_room: np.ndarray | None = None,
        y_room: np.ndarray | None = None,
        max_probe: int = 290,
        max_room_vis: int = 160,
    ) -> tuple[np.ndarray, np.ndarray, list[str], list[bool]]:
        """Assemble balanced N=300..450 visualization cloud (probe + latest room samples)."""
        _, _, X_val, y_val = self._get_base_data()
        n_room = 0 if X_room is None else len(X_room)

        if n_room >= 250 and X_room is not None and y_room is not None:
            # Rich enough room corpus: show balanced up to 380 room samples directly!
            idx = np.linspace(0, n_room - 1, min(380, n_room), dtype=np.int64)
            X_c = X_room[idx]
            y_c = y_room[idx]
            labels = [CLASSES_27[int(i)] for i in y_c]
            return X_c, y_c, labels, [True] * len(y_c)

        # Otherwise combine balanced m2_air_query probe points + up to 160 latest room points
        X_p = X_val[:max_probe]
        y_p = y_val[:max_probe]
        if X_room is not None and y_room is not None and n_room > 0:
            take = min(max_room_vis, n_room)
            X_r = X_room[-take:]
            y_r = y_room[-take:]
            X_c = np.concatenate([X_p, X_r], axis=0)
            y_c = np.concatenate([y_p, y_r], axis=0)
            is_room = [False] * len(y_p) + [True] * len(y_r)
        else:
            X_c = X_p
            y_c = y_p
            is_room = [False] * len(y_p)
        labels = [CLASSES_27[int(i)] for i in y_c]
        return X_c, y_c, labels, is_room

    def get_embeddings_payload(self) -> dict[str, Any]:
        """Return live t-SNE frame + real multi-frame trajectory (if available)."""
        assert self.active_profile is not None
        frame = self.live_tsne.export_frame(
            epoch=self.active_meta.get("epochs", 12),
            step=self._online_step,
            val_top1=self.active_meta.get("val_top1"),
            val_top3=self.active_meta.get("val_top3"),
            room_val_top1=self.active_meta.get("room_val_top1"),
            room_val_n=self.active_meta.get("room_val_n", 0),
        )
        return {
            "profile_name": self.active_profile,
            "frame": frame,
            "trajectory": self.trajectory,
            "per_key_acc": self.active_meta.get("per_key_acc", {}),
        }

    def online_adapt_and_reembed(self, n_grad_steps: int = 2, tsne_steps: int = 20) -> dict[str, Any]:
        """Cached stage2-prefix online gradient updates on stage3+stage4+head+head_w & warm-started t-SNE."""
        assert self.active_profile is not None and self.model is not None and self.head_w_t is not None
        t0 = time.perf_counter()

        with self.infer_lock:
            n_room = len(self._room_y)
            if n_room == 0:
                return self.live_tsne.export_frame(type="live_tsne_update", step=self._online_step, update_ms=0.0)

            X_base_sup, y_base_sup, X_base_val, y_base_val = self._get_base_data()
            y_room_arr = np.asarray(self._room_y, dtype=np.int64)
            room_counts = self.get_room_counts()
            n_covered = sum(1 for v in room_counts.values() if v > 0)
            init_mode = self.active_meta.get("init_mode", "m2_air_base")

            # Strict chronological holdout: keep last 15% of room samples out of online gradient steps
            n_rv = max(6, int(round(n_room * 0.15))) if n_room >= 20 else 0
            train_lim = n_room - n_rv

            # Lazily cache frozen stage2 features for probe cloud, base support, noise pool, and new room samples
            if self._probe_H_cache is None or len(self._probe_H_cache) != min(290, len(X_base_val)):
                self._probe_H_cache = _compute_stage2_prefix(self.model, X_base_val[:290], device=self.device, batch_size=64)
            if self._base_sup_H_cache is None:
                self._base_sup_H_cache = _compute_stage2_prefix(self.model, X_base_sup, device=self.device, batch_size=64)
            if len(self._room_H) < n_room:
                X_new_r = np.stack(self._room_X[len(self._room_H) :], axis=0).astype(np.float32)
                H_new_r = _compute_stage2_prefix(self.model, X_new_r, device=self.device, batch_size=64)
                for j in range(len(H_new_r)):
                    self._room_H.append(H_new_r[j])
            H_room_all = torch.stack(self._room_H, dim=0)

            n_rn = len(self._room_noise_X)
            if self._noise_H_cache is None or self._noise_H_room_count != n_rn:
                room_noise_arr = np.stack(self._room_noise_X, axis=0).astype(np.float32) if n_rn > 0 else None
                noise_pool = _build_noise_windows(24, room_noise_X=room_noise_arr, skaid_bank=self._skaid_bank, seed=3124 + n_rn)
                self._noise_H_cache = _compute_stage2_prefix(self.model, noise_pool, device=self.device, batch_size=64)
                self._noise_H_room_count = n_rn
            H_noise_pool = self._noise_H_cache

            # Lazy-create online optimizer over full-rank stage3 + stage4 + head + head_w (gentle LR)
            if self._online_opt is None:
                hi_params = []
                for mod_name in ("stage3", "stage4", "head"):
                    mod = getattr(self.model, mod_name, None)
                    if mod is not None:
                        for p in mod.parameters():
                            p.requires_grad = True
                            hi_params.append(p)
                self.head_w_t.requires_grad = True
                self._online_opt = torch.optim.AdamW([
                    {"params": hi_params, "lr": 3e-4, "weight_decay": 1e-4},
                    {"params": [self.head_w_t], "lr": 8e-4, "weight_decay": 1e-4},
                ])

            rng = np.random.default_rng(3124 + n_room + self._online_step)
            self.model.train()
            for m in self.model.modules():
                if isinstance(m, (nn.BatchNorm1d, nn.BatchNorm2d)):
                    m.eval()

            H_room_tr = H_room_all[:train_lim]
            y_room_tr = y_room_arr[:train_lim]
            for _ in range(n_grad_steps):
                recent_n = min(8, train_lim)
                h_parts = [H_room_tr[-recent_n:]]
                y_parts = [y_room_tr[-recent_n:]]
                w_parts = [np.full(recent_n, 2.2, dtype=np.float32)]

                rand_n = min(22, train_lim)
                r_idx = torch.from_numpy(rng.integers(0, train_lim, size=rand_n)).long()
                h_parts.append(H_room_tr[r_idx])
                y_parts.append(y_room_tr[r_idx.numpy()])
                w_parts.append(np.full(rand_n, 1.6, dtype=np.float32))

                if init_mode != "pretrained_supcon" or n_covered < 15:
                    unseen_keys = [c for c, k in enumerate(CLASSES_27) if room_counts.get(k, 0) < 4]
                    if unseen_keys:
                        pick_keys = rng.choice(unseen_keys, size=min(12, len(unseen_keys)), replace=False)
                        b_list = []
                        for c in pick_keys:
                            c_idx = np.flatnonzero(y_base_sup == c)
                            if len(c_idx) > 0:
                                b_list.append(int(rng.choice(c_idx)))
                        if b_list:
                            h_parts.append(self._base_sup_H_cache[b_list])
                            y_parts.append(y_base_sup[b_list])
                            w_parts.append(np.full(len(b_list), 0.5, dtype=np.float32))

                n_idx = torch.from_numpy(rng.integers(0, len(H_noise_pool), size=6)).long()
                h_parts.append(H_noise_pool[n_idx])
                y_parts.append(np.full(6, NOISE_IDX, dtype=np.int64))
                w_parts.append(np.full(6, 0.8, dtype=np.float32))

                hb = torch.cat(h_parts, dim=0).to(device=self.device, dtype=torch.float32)
                yb = torch.from_numpy(np.concatenate(y_parts, axis=0)).to(self.device)
                wb = torch.from_numpy(np.concatenate(w_parts, axis=0)).to(self.device)

                self._online_opt.zero_grad(set_to_none=True)
                emb = _encode_tail_from_prefix(self.model, hb)
                W = F.normalize(self.head_w_t, p=2, dim=-1)
                logits = torch.matmul(emb, W.T) * self.scale
                ce = F.cross_entropy(logits, yb, label_smoothing=0.04, reduction="none")
                loss = (ce * wb).sum() / torch.clamp(wb.sum(), min=1e-6)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(list(self.model.parameters()) + [self.head_w_t], 2.0)
                self._online_opt.step()

            self.model.eval()
            self._sync_head_norm()
            if self._room_noise_X:
                self.set_live_floor_noise(self._room_noise_X[:40])
            assert self.head_w_norm is not None

            # Re-encode visualization cloud strictly from cached H_stage2 (<10 ms!)
            if n_room >= 250:
                idx = np.linspace(0, n_room - 1, min(380, n_room), dtype=np.int64)
                H_cloud = H_room_all[idx]
                y_cloud = y_room_arr[idx]
                is_room_cloud = [True] * len(y_cloud)
            else:
                take = min(160, n_room)
                H_cloud = torch.cat([self._probe_H_cache, H_room_all[-take:]], dim=0)
                y_p = y_base_val[: len(self._probe_H_cache)]
                y_cloud = np.concatenate([y_p, y_room_arr[-take:]], axis=0)
                is_room_cloud = [False] * len(y_p) + [True] * take
            labels_cloud = [CLASSES_27[int(i)] for i in y_cloud]

            E_cloud = _encode_tail_batch(self.model, H_cloud, device=self.device, batch_size=64)
            met = _eval_metrics_27(E_cloud, y_cloud, self.head_w_norm, self.scale)

            room_val_top1 = None
            room_val_n = 0
            if n_rv > 0:
                E_rv = _encode_tail_batch(self.model, H_room_all[-n_rv:], device=self.device, batch_size=64)
                rm = _eval_metrics_27(E_rv, y_room_arr[-n_rv:], self.head_w_norm, self.scale)
                room_val_top1 = rm["top1"]
                room_val_n = rm["n_val"]

        self.live_tsne.update(
            E_cloud,
            y_cloud,
            labels_cloud,
            is_room_new=is_room_cloud,
            n_steps=tsne_steps,
            seed=3124 + self._online_step,
        )
        self._online_step += 1

        pdir = self.profiles_dir / self.active_profile
        self.live_tsne.save_state(pdir / "tsne_state.npz")
        self.active_meta["val_top1"] = met["top1"]
        self.active_meta["val_top3"] = met["top3"]
        self.active_meta["cluster_sep"] = self.live_tsne.cluster_separation()
        self.active_meta["per_key_acc"] = met["per_key_acc"]
        if room_val_top1 is not None:
            self.active_meta["room_val_top1"] = room_val_top1
            self.active_meta["room_val_n"] = room_val_n
        self.active_meta["updated_at"] = datetime.now(timezone.utc).isoformat()

        update_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return self.live_tsne.export_frame(
            type="live_tsne_update",
            step=self._online_step,
            val_top1=met["top1"],
            val_top3=met["top3"],
            room_val_top1=room_val_top1,
            room_val_n=room_val_n,
            per_key_acc=met["per_key_acc"],
            update_ms=update_ms,
        )

    def save_active_weights(self) -> dict[str, Any]:
        """Persist current in-memory weights, t-SNE manifold, room samples, and metadata atomically."""
        if self.active_profile is None or self.model is None or self.head_w_t is None:
            raise RuntimeError("No active profile loaded")
        if self.active_profile == "m2_air_base":
            raise ValueError("m2_air_base is read-only and cannot be overwritten.")
        self.flush_room_samples()
        pdir = self.profiles_dir / self.active_profile
        pdir.mkdir(parents=True, exist_ok=True)
        _atomic_torch_save(
            pdir / "full_model.pt",
            {
                "profile_name": self.active_profile,
                "frontend": self.frontend_name,
                "emb_dim": self.emb_dim,
                "scale": self.scale,
                "temperature": self.temperature,
                "classes": CLASSES_28,
                "encoder": {k: v.detach().cpu().clone() for k, v in self.model.state_dict().items()},
                "head_w": self.head_w_t.detach().cpu().float(),
            },
        )
        self.live_tsne.save_state(pdir / "tsne_state.npz")
        self.active_meta["updated_at"] = datetime.now(timezone.utc).isoformat()
        _atomic_write_json(pdir / "meta.json", self.active_meta)
        return dict(self.active_meta)

    def record_dagger_sample(
        self,
        key_label: str,
        win_4410: np.ndarray,
        snr_db: float,
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Strict prequential DAgger step: predict FIRST, record mistake flag, save sample & stage3 feature."""
        if self.active_profile is None or self.model is None:
            raise RuntimeError("No active profile loaded")
        if self.active_profile == "m2_air_base":
            raise ValueError("m2_air_base is read-only. Create or select a room profile first.")

        with self.infer_lock:
            pred = self.predict_window(win_4410, snr_db=snr_db)
            pred_top1 = pred["top3"][0]["key"] if pred["top3"] else ""
            pred_correct = bool(pred_top1 == key_label)

            saved = self.add_room_sample(key_label, win_4410, snr_db=snr_db, timestamp=timestamp, flush_disk=True)

            # Backfill any previously loaded disk samples into _dagger_H3_room if needed
            if len(self._dagger_H3_room) < len(self._room_X) - 1:
                miss_n = (len(self._room_X) - 1) - len(self._dagger_H3_room)
                X_miss = np.stack(self._room_X[:miss_n], axis=0).astype(np.float32)
                H3_miss = _compute_stage3_prefix(self.model, X_miss, device=self.device, batch_size=64)
                for j in range(len(H3_miss)):
                    self._dagger_H3_room.append(H3_miss[j])
                    self._dagger_is_err.append(False)

            w_arr = np.ascontiguousarray(win_4410, dtype=np.float32).reshape(1, WIN_SAMPLES)
            h3_one = _compute_stage3_prefix(self.model, w_arr, device=self.device, batch_size=1)[0]
            self._dagger_H3_room.append(h3_one)
            is_err = not pred_correct
            self._dagger_is_err.append(is_err)
            if is_err:
                self._dagger_errors_total += 1
            self._dagger_recent_correct.append(pred_correct)
            if len(self._dagger_recent_correct) > 30:
                self._dagger_recent_correct = self._dagger_recent_correct[-30:]
            rolling_acc = round(sum(1 for ok in self._dagger_recent_correct if ok) / max(len(self._dagger_recent_correct), 1), 4)

        return {
            **saved,
            "pred_top1": pred_top1,
            "pred_correct": pred_correct,
            "top3_acoustic": pred["top3"],
            "probs_27": pred["probs_27"],
            "emb_2d": pred["emb_2d"],
            "nearest_centroids": pred["nearest_centroids"],
            "dagger_rolling_acc": rolling_acc,
            "dagger_errors_total": self._dagger_errors_total,
            "dagger_updates": self._dagger_step_count,
            "room_hard_noise_total": len(self._room_hard_noise_X),
        }

    def record_dagger_hard_noise(
        self,
        win_4410: np.ndarray,
        snr_db: float,
    ) -> dict[str, Any]:
        """Strict prequential DAgger step for non-keystroke impulses (finger snaps / desk taps)."""
        if self.active_profile is None or self.model is None:
            raise RuntimeError("No active profile loaded")
        if self.active_profile == "m2_air_base":
            raise ValueError("m2_air_base is read-only. Create or select a room profile first.")

        w = np.asarray(win_4410, dtype=np.float32).ravel()
        if w.size != WIN_SAMPLES:
            raise ValueError(f"Expected {WIN_SAMPLES} samples, got {w.size}")

        with self.infer_lock:
            pred = self.predict_window(w, snr_db=snr_db)
            was_blocked = bool(pred["is_noise"])
            false_key = pred["top3"][0]["key"] if pred["top3"] else ""
            if was_blocked:
                self._dagger_hard_noise_blocked += 1
            else:
                self._dagger_hard_noise_fp += 1

            self._room_hard_noise_X.append(w.copy())
            if len(self._room_hard_noise_X) > 240:
                self._room_hard_noise_X = self._room_hard_noise_X[-240:]

            # Backfill stage3 tensors if any were loaded from disk earlier
            if len(self._dagger_H3_hard_noise) < len(self._room_hard_noise_X) - 1:
                miss_n = (len(self._room_hard_noise_X) - 1) - len(self._dagger_H3_hard_noise)
                X_miss = np.stack(self._room_hard_noise_X[:miss_n], axis=0).astype(np.float32)
                H3_miss = _compute_stage3_prefix(self.model, X_miss, device=self.device, batch_size=64)
                for j in range(len(H3_miss)):
                    self._dagger_H3_hard_noise.append(H3_miss[j])

            w_arr = np.ascontiguousarray(w, dtype=np.float32).reshape(1, WIN_SAMPLES)
            h3_one = _compute_stage3_prefix(self.model, w_arr, device=self.device, batch_size=1)[0]
            self._dagger_H3_hard_noise.append(h3_one)
            if len(self._dagger_H3_hard_noise) > 240:
                self._dagger_H3_hard_noise = self._dagger_H3_hard_noise[-240:]

            self.active_meta["room_hard_noise_total"] = len(self._room_hard_noise_X)
            self.active_meta["updated_at"] = datetime.now(timezone.utc).isoformat()
            pdir = self.profiles_dir / self.active_profile
            _atomic_save_npz(
                pdir / "room_hard_noise.npz",
                X=np.stack(self._room_hard_noise_X, axis=0).astype(np.float32),
            )
            _atomic_write_json(pdir / "meta.json", self.active_meta)

        return {
            "was_blocked": was_blocked,
            "false_key": false_key,
            "noise_prob": pred["noise_prob"],
            "snr_db": round(float(snr_db), 2),
            "room_hard_noise_total": len(self._room_hard_noise_X),
            "hard_noise_blocked": self._dagger_hard_noise_blocked,
            "hard_noise_fp": self._dagger_hard_noise_fp,
        }

    def record_dagger_word_correction(
        self,
        windows: list[np.ndarray],
        target_word: str,
        snr_dbs: list[float],
    ) -> dict[str, Any]:
        """Teach DAgger an entire aligned word from LIVE DECODE (or Guided mode), then run 3 stage4 steps."""
        if self.active_profile is None or self.model is None:
            raise RuntimeError("No active profile loaded")
        if self.active_profile == "m2_air_base":
            raise ValueError("m2_air_base is read-only. Create or select a room profile first.")

        word = str(target_word).strip().lower()
        if not word or not word.isalpha():
            raise ValueError(f"Target word must be pure a-z letters, got {target_word!r}")
        if len(windows) != len(word) or len(snr_dbs) != len(word):
            raise ValueError(f"Window count ({len(windows)}) must match word length ({len(word)})")

        n_wrong = 0
        for ch, win, snr in zip(word, windows, snr_dbs):
            rec = self.record_dagger_sample(ch, win, snr_db=float(snr))
            if not rec["pred_correct"]:
                n_wrong += 1

        frame = self.dagger_update_and_reembed(n_grad_steps=3, tsne_steps=10, save_weights=True)
        return {
            "target_word": word,
            "n_chars": len(word),
            "n_corrected": n_wrong,
            "frame": frame,
        }

    def dagger_update_and_reembed(
        self,
        n_grad_steps: int = 3,
        tsne_steps: int = 15,
        save_weights: bool = False,
    ) -> dict[str, Any]:
        """Ultra-fast DAgger gradient updates on cached stage3 features (stage4+head+head_w) & live t-SNE."""
        assert self.active_profile is not None and self.model is not None and self.head_w_t is not None
        if self.active_profile == "m2_air_base":
            raise ValueError("m2_air_base is read-only.")
        t0 = time.perf_counter()

        with self.infer_lock:
            n_room = len(self._room_y)
            n_hard = len(self._room_hard_noise_X)
            if n_room == 0 and n_hard == 0:
                return self.live_tsne.export_frame(type="live_tsne_update", step=self._dagger_step_count, update_ms=0.0)

            X_base_sup, y_base_sup, X_base_val, y_base_val = self._get_base_data()
            y_room_arr = np.asarray(self._room_y, dtype=np.int64)

            # Build lightweight balanced anchor cache (27x12 = 324 samples) and probe cloud ONCE
            if self._dagger_anchor_H3 is None:
                rng_a = np.random.default_rng(3124)
                picks = []
                for c in range(len(CLASSES_27)):
                    idx_c = np.flatnonzero(y_base_sup == c)
                    if len(idx_c) > 12:
                        idx_c = rng_a.choice(idx_c, size=12, replace=False)
                    picks.append(idx_c)
                a_idx = np.concatenate(picks)
                self._dagger_anchor_H3 = _compute_stage3_prefix(self.model, X_base_sup[a_idx], device=self.device, batch_size=64)
                self._dagger_anchor_y = y_base_sup[a_idx]

            if self._dagger_probe_H3 is None or len(self._dagger_probe_H3) != min(290, len(X_base_val)):
                self._dagger_probe_H3 = _compute_stage3_prefix(self.model, X_base_val[:290], device=self.device, batch_size=64)

            H3_room_all: torch.Tensor | None = None
            if n_room > 0:
                if len(self._dagger_H3_room) < n_room:
                    miss_s = len(self._dagger_H3_room)
                    X_new_r = np.stack(self._room_X[miss_s:], axis=0).astype(np.float32)
                    H3_new = _compute_stage3_prefix(self.model, X_new_r, device=self.device, batch_size=64)
                    for j in range(len(H3_new)):
                        self._dagger_H3_room.append(H3_new[j])
                        self._dagger_is_err.append(False)
                H3_room_all = torch.stack(self._dagger_H3_room[:n_room], dim=0)

            H3_hard_all: torch.Tensor | None = None
            if n_hard > 0:
                if len(self._dagger_H3_hard_noise) < n_hard:
                    miss_h = len(self._dagger_H3_hard_noise)
                    X_new_h = np.stack(self._room_hard_noise_X[miss_h:], axis=0).astype(np.float32)
                    H3_new_h = _compute_stage3_prefix(self.model, X_new_h, device=self.device, batch_size=64)
                    for j in range(len(H3_new_h)):
                        self._dagger_H3_hard_noise.append(H3_new_h[j])
                H3_hard_all = torch.stack(self._dagger_H3_hard_noise[:n_hard], dim=0)

            n_rn = len(self._room_noise_X)
            if self._dagger_noise_H3 is None or self._dagger_noise_room_count != n_rn:
                room_noise_arr = np.stack(self._room_noise_X, axis=0).astype(np.float32) if n_rn > 0 else None
                noise_pool = _build_noise_windows(24, room_noise_X=room_noise_arr, skaid_bank=self._skaid_bank, seed=3124 + n_rn)
                self._dagger_noise_H3 = _compute_stage3_prefix(self.model, noise_pool, device=self.device, batch_size=64)
                self._dagger_noise_room_count = n_rn
            H3_noise_pool = self._dagger_noise_H3

            # Lazy-create AdamW over stage4 + head + head_w (~6.2M params -> <10 ms/step on MPS!)
            if self._dagger_opt is None:
                hi_params = []
                for mod_name in ("stage4", "head"):
                    mod = getattr(self.model, mod_name, None)
                    if mod is not None:
                        for p in mod.parameters():
                            p.requires_grad = True
                            hi_params.append(p)
                self.head_w_t.requires_grad = True
                self._dagger_opt = torch.optim.AdamW([
                    {"params": hi_params, "lr": 4.0e-4, "weight_decay": 1e-4},
                    {"params": [self.head_w_t], "lr": 1.2e-3, "weight_decay": 1e-4},
                ])

            err_indices = np.flatnonzero(np.asarray(self._dagger_is_err[:n_room], dtype=bool)) if n_room > 0 else np.zeros(0, dtype=np.int64)
            rng = np.random.default_rng(3124 + n_room + n_hard + self._dagger_step_count)
            self.model.train()
            for m in self.model.modules():
                if isinstance(m, (nn.BatchNorm1d, nn.BatchNorm2d)):
                    m.eval()

            assert self._dagger_anchor_H3 is not None and self._dagger_anchor_y is not None
            n_anc = len(self._dagger_anchor_H3)

            for _ in range(n_grad_steps):
                h_parts: list[torch.Tensor] = []
                y_parts: list[np.ndarray] = []
                w_parts: list[np.ndarray] = []

                if H3_room_all is not None and n_room > 0:
                    # 1. DAgger hard mistakes (4.0x weight!)
                    if len(err_indices) > 0:
                        take_e = min(12, len(err_indices))
                        e_pick = rng.choice(err_indices, size=take_e, replace=False) if len(err_indices) > take_e else err_indices
                        h_parts.append(H3_room_all[e_pick])
                        y_parts.append(y_room_arr[e_pick])
                        w_parts.append(np.full(len(e_pick), 4.0, dtype=np.float32))

                    # 2. Most recent clicks (2.2x) + random replay across room clicks (1.5x)
                    recent_n = min(8, n_room)
                    h_parts.append(H3_room_all[-recent_n:])
                    y_parts.append(y_room_arr[-recent_n:])
                    w_parts.append(np.full(recent_n, 2.2, dtype=np.float32))

                    rand_n = min(12, n_room)
                    r_idx = rng.integers(0, n_room, size=rand_n)
                    h_parts.append(H3_room_all[r_idx])
                    y_parts.append(y_room_arr[r_idx])
                    w_parts.append(np.full(rand_n, 1.5, dtype=np.float32))

                # 3. Balanced base support anchors (0.8x) to prevent forgetting unseen keys
                a_idx = rng.integers(0, n_anc, size=min(16, n_anc))
                h_parts.append(self._dagger_anchor_H3[a_idx])
                y_parts.append(self._dagger_anchor_y[a_idx])
                w_parts.append(np.full(len(a_idx), 0.8, dtype=np.float32))

                # 4. General noise pool (0.8x) + hard-negative snaps/taps (5.0x!)
                n_idx = rng.integers(0, len(H3_noise_pool), size=min(6, len(H3_noise_pool)))
                h_parts.append(H3_noise_pool[n_idx])
                y_parts.append(np.full(len(n_idx), NOISE_IDX, dtype=np.int64))
                w_parts.append(np.full(len(n_idx), 0.8, dtype=np.float32))

                if H3_hard_all is not None and n_hard > 0:
                    hn_take = min(10, n_hard)
                    hn_idx = rng.choice(n_hard, size=hn_take, replace=False) if n_hard > hn_take else np.arange(n_hard)
                    h_parts.append(H3_hard_all[hn_idx])
                    y_parts.append(np.full(len(hn_idx), NOISE_IDX, dtype=np.int64))
                    w_parts.append(np.full(len(hn_idx), 5.0, dtype=np.float32))

                hb = torch.cat(h_parts, dim=0).to(device=self.device, dtype=torch.float32)
                yb = torch.from_numpy(np.concatenate(y_parts, axis=0)).to(self.device)
                wb = torch.from_numpy(np.concatenate(w_parts, axis=0)).to(self.device)

                self._dagger_opt.zero_grad(set_to_none=True)
                emb = _encode_stage4_tail(self.model, hb)
                W = F.normalize(self.head_w_t, p=2, dim=-1)
                logits = torch.matmul(emb, W.T) * self.scale
                ce = F.cross_entropy(logits, yb, label_smoothing=0.04, reduction="none")
                loss = (ce * wb).sum() / torch.clamp(wb.sum(), min=1e-6)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(list(self.model.parameters()) + [self.head_w_t], 2.0)
                self._dagger_opt.step()

            self.model.eval()
            self._sync_head_norm()
            if self._room_noise_X:
                self.set_live_floor_noise(self._room_noise_X[:40])
            assert self.head_w_norm is not None

            # Re-encode visualization cloud fast from stage3 cache
            take = min(140, n_room)
            y_p = y_base_val[: len(self._dagger_probe_H3)]
            if take > 0 and H3_room_all is not None:
                H3_cloud = torch.cat([self._dagger_probe_H3, H3_room_all[-take:]], dim=0)
                y_cloud = np.concatenate([y_p, y_room_arr[-take:]], axis=0)
            else:
                H3_cloud = self._dagger_probe_H3
                y_cloud = y_p
            is_room_cloud = [False] * len(y_p) + [True] * take
            labels_cloud = [CLASSES_27[int(i)] for i in y_cloud]

            E_cloud = _encode_stage4_batch(self.model, H3_cloud, device=self.device, batch_size=64)
            met = _eval_metrics_27(E_cloud, y_cloud, self.head_w_norm, self.scale)

            self.live_tsne.update(
                E_cloud,
                y_cloud,
                labels_cloud,
                is_room_new=is_room_cloud,
                n_steps=tsne_steps,
                seed=3124 + self._dagger_step_count,
            )
            self._dagger_step_count += 1
            rolling_acc = (
                round(sum(1 for ok in self._dagger_recent_correct if ok) / len(self._dagger_recent_correct), 4)
                if self._dagger_recent_correct
                else self.active_meta.get("dagger_rolling_acc")
            )
            self.active_meta["val_top1"] = met["top1"]
            self.active_meta["val_top3"] = met["top3"]
            self.active_meta["cluster_sep"] = self.live_tsne.cluster_separation()
            self.active_meta["per_key_acc"] = met["per_key_acc"]
            self.active_meta["train_mode"] = "dagger_online"
            self.active_meta["dagger_rolling_acc"] = rolling_acc
            self.active_meta["dagger_errors_total"] = self._dagger_errors_total
            self.active_meta["dagger_updates"] = self._dagger_step_count
            self.active_meta["room_hard_noise_total"] = len(self._room_hard_noise_X)

            if save_weights:
                self.save_active_weights()

        update_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return self.live_tsne.export_frame(
            type="live_tsne_update",
            step=self._dagger_step_count,
            val_top1=met["top1"],
            val_top3=met["top3"],
            per_key_acc=met["per_key_acc"],
            dagger_rolling_acc=rolling_acc,
            dagger_errors_total=self._dagger_errors_total,
            room_hard_noise_total=len(self._room_hard_noise_X),
            saved=bool(save_weights),
            update_ms=update_ms,
        )

    def adapt_active_profile(
        self,
        mix_mode: str = "auto",
        epochs: int = 12,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Alias calling Full-Rank Overfit for backward compatibility."""
        return self.overfit_active_profile(mix_mode=mix_mode, epochs=epochs, progress_cb=progress_cb)

    def overfit_active_profile(
        self,
        mix_mode: str = "auto",
        epochs: int = 12,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Full end-to-end encoder overfit on room samples (+ full m2_air_support anchor when sparse)."""
        if self.active_profile is None:
            raise RuntimeError("No active profile loaded")
        if self.active_profile == "m2_air_base":
            raise ValueError("m2_air_base is read-only. Create a new room profile (+ New) before calibrating.")
        self.flush_room_samples()

        X_base_sup, y_base_sup, X_base_val, y_base_val = self._get_base_data()
        n_room = len(self._room_y)
        counts = self.get_room_counts()
        init_mode = self.active_meta.get("init_mode", "m2_air_base")

        if n_room == 0:
            raise ValueError("No room calibration samples recorded yet for this profile.")
        if mix_mode == "room_only" and n_room < 54:
            raise ValueError("Pure Room Only requires at least 54 room samples (use Auto mode for sparse calibration).")

        # Chronological 85/15 split of room samples (last 15% strictly held out)
        order = np.argsort(np.asarray(self._room_ts, dtype=np.float64))
        X_room_all = np.stack([self._room_X[i] for i in order], axis=0).astype(np.float32)
        y_room_all = np.asarray([self._room_y[i] for i in order], dtype=np.int64)

        n_val = max(1, int(round(n_room * 0.15))) if n_room >= 12 else 0
        if n_val > 0:
            X_r_tr, y_r_tr = X_room_all[:-n_val], y_room_all[:-n_val]
            X_r_val, y_r_val = X_room_all[-n_val:], y_room_all[-n_val:]
        else:
            X_r_tr, y_r_tr = X_room_all, y_room_all
            X_r_val, y_r_val = np.zeros((0, WIN_SAMPLES), dtype=np.float32), np.zeros(0, dtype=np.int64)

        rng_mix = np.random.default_rng(3124 + n_room)
        if mix_mode == "room_only":
            X_train = X_r_tr
            y_train = y_r_tr
            weights = np.ones(len(X_train), dtype=np.float32)
            actual_mode = "pure_room_overfit"
        elif mix_mode == "mixed":
            base_keep = []
            for c in range(len(CLASSES_27)):
                c_idx = np.flatnonzero(y_base_sup == c)
                if len(c_idx) > 12:
                    c_idx = rng_mix.choice(c_idx, size=12, replace=False)
                base_keep.append(c_idx)
            b_idx = np.concatenate(base_keep)
            X_train = np.concatenate([X_base_sup[b_idx], X_r_tr], axis=0)
            y_train = np.concatenate([y_base_sup[b_idx], y_r_tr], axis=0)
            weights = np.concatenate([
                np.full(len(b_idx), 0.5, dtype=np.float32),
                np.full(len(X_r_tr), 2.5, dtype=np.float32),
            ])
            actual_mode = "mixed_base_0.5_room_2.5"
        else:
            # Auto: switch to Pure Room ONLY when all 27 keys have >=12 room samples;
            # otherwise preserve ALL m2_air_support anchors (weight 1.0) + ALL room samples (weight 2.5)!
            min_room_c = min(counts.values()) if counts else 0
            if min_room_c >= 12:
                X_train = X_r_tr
                y_train = y_r_tr
                weights = np.ones(len(X_train), dtype=np.float32)
                actual_mode = "pure_room_overfit"
            else:
                X_train = np.concatenate([X_base_sup, X_r_tr], axis=0)
                y_train = np.concatenate([y_base_sup, y_r_tr], axis=0)
                weights = np.concatenate([
                    np.full(len(X_base_sup), 1.0, dtype=np.float32),
                    np.full(len(X_r_tr), 2.5, dtype=np.float32),
                ])
                actual_mode = "auto_base_plus_room"

        X_cloud, y_cloud, labels_cloud, is_room_cloud = self._build_vis_cloud(
            X_r_val if len(X_r_val) >= 250 else X_room_all,
            y_r_val if len(X_r_val) >= 250 else y_room_all,
        )
        noise_parts = list(self._room_noise_X) + list(self._room_hard_noise_X)
        room_noise_arr = np.stack(noise_parts, axis=0).astype(np.float32) if noise_parts else None
        pdir = self.profiles_dir / self.active_profile
        warm_ckpt = (pdir / "full_model.pt") if (init_mode != "pretrained_supcon" and (pdir / "full_model.pt").exists()) else None

        result = self._fit_and_save_profile(
            profile_name=self.active_profile,
            X_train_27=X_train,
            y_train_27=y_train,
            weights_27=weights,
            X_probe=X_cloud,
            y_probe=y_cloud,
            X_room_vis=None,
            y_room_vis=None,
            X_room_val=X_r_val if len(X_r_val) > 0 else None,
            y_room_val=y_r_val if len(y_r_val) > 0 else None,
            room_noise_X=room_noise_arr,
            cloud_is_room=is_room_cloud,
            epochs=epochs,
            seed=3124,
            train_mode=actual_mode,
            init_mode=init_mode,
            room_counts=counts,
            warm_start_ckpt=warm_ckpt,
            progress_cb=progress_cb,
        )
        self.load_profile(self.active_profile)
        return result

    def _fit_and_save_profile(
        self,
        profile_name: str,
        X_train_27: np.ndarray,
        y_train_27: np.ndarray,
        weights_27: np.ndarray,
        X_probe: np.ndarray,
        y_probe: np.ndarray,
        X_room_vis: np.ndarray | None = None,
        y_room_vis: np.ndarray | None = None,
        X_room_val: np.ndarray | None = None,
        y_room_val: np.ndarray | None = None,
        room_noise_X: np.ndarray | None = None,
        cloud_is_room: list[bool] | None = None,
        epochs: int = 12,
        seed: int = 3124,
        train_mode: str = "full_overfit",
        init_mode: str = "m2_air_base",
        room_counts: dict[str, int] | None = None,
        warm_start_ckpt: Path | None = None,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        torch.manual_seed(seed)
        np.random.seed(seed)

        # Freeze frontend + stem + stage1 + stage2; train full-rank stage3 + stage4 + head (7.73M/8.39M = 92% params!)
        model = self._build_fresh_encoder()
        warm_head_t: torch.Tensor | None = None
        if warm_start_ckpt is not None and Path(warm_start_ckpt).exists():
            payload = torch.load(warm_start_ckpt, map_location="cpu", weights_only=False)
            model.load_state_dict(payload["encoder"], strict=True)
            warm_head_t = payload["head_w"].detach().cpu().float()
            if warm_head_t.shape[0] == len(CLASSES_27):
                warm_head_t = torch.cat([warm_head_t, torch.randn(1, warm_head_t.shape[1]) * 0.01], dim=0)

        for p in model.parameters():
            p.requires_grad = False
        hi_params = []
        for mod_name in ("stage3", "stage4", "head"):
            mod = getattr(model, mod_name, None)
            if mod is not None:
                for p in mod.parameters():
                    p.requires_grad = True
                    hi_params.append(p)

        # Combine 27 key classes with 28th 'noise' class
        n_noise = max(48, min(140, len(X_train_27) // 16))
        X_noise = _build_noise_windows(n_noise, room_noise_X=room_noise_X, skaid_bank=self._skaid_bank, seed=seed + 55)
        y_noise = np.full(len(X_noise), NOISE_IDX, dtype=np.int64)
        w_noise = np.full(len(X_noise), 1.0, dtype=np.float32)

        X_tr = np.concatenate([X_train_27, X_noise], axis=0)
        y_tr = np.concatenate([y_train_27, y_noise], axis=0)
        w_tr = np.concatenate([weights_27, w_noise], axis=0)

        if X_room_vis is not None and y_room_vis is not None and len(X_room_vis) > 0:
            X_cloud = np.concatenate([X_probe, X_room_vis], axis=0)
            y_cloud = np.concatenate([y_probe, y_room_vis], axis=0)
            is_room_cloud = [False] * len(y_probe) + [True] * len(y_room_vis)
        else:
            X_cloud = X_probe
            y_cloud = y_probe
            is_room_cloud = cloud_is_room if cloud_is_room is not None else [False] * len(y_probe)
        labels_cloud = [CLASSES_27[int(i)] for i in y_cloud]

        # Precompute frozen stage2 prefix features ONCE for cloud, room_val, and clean train
        H_cloud = _compute_stage2_prefix(model, X_cloud, device=self.device, batch_size=64)
        H_room_val = (
            _compute_stage2_prefix(model, X_room_val, device=self.device, batch_size=64)
            if (X_room_val is not None and len(X_room_val) > 0)
            else None
        )
        H_tr_clean = _compute_stage2_prefix(model, X_tr, device=self.device, batch_size=64)

        if warm_head_t is not None:
            init_w = warm_head_t.numpy().astype(np.float32)
            lr_enc, lr_head = 4.0e-4, 1.2e-3
        else:
            # Prototype-initialize 28-class cosine head from clean embeddings
            E_init = _encode_tail_batch(model, H_tr_clean, device=self.device, batch_size=64)
            init_w = np.zeros((len(CLASSES_28), self.emb_dim), dtype=np.float32)
            for c in range(len(CLASSES_28)):
                m = y_tr == c
                if np.any(m):
                    wc = w_tr[m][:, None]
                    p = (E_init[m] * wc).sum(axis=0)
                    init_w[c] = p / max(float(np.linalg.norm(p)), 1e-8)
            lr_enc, lr_head = 1.0e-3, 2.5e-3

        head_w = nn.Parameter(torch.from_numpy(init_w).to(self.device))
        scale = 18.0

        opt = torch.optim.AdamW([
            {"params": hi_params, "lr": lr_enc, "weight_decay": 1e-4},
            {"params": [head_w], "lr": lr_head, "weight_decay": 1e-4},
        ])
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(epochs, 1))
        aug = LightOverfitAugment(max_shift_ms=3.5, max_gain_db=2.5, p_shift=0.75, p_gain=0.65).to(self.device)

        y_tr_t = torch.from_numpy(np.ascontiguousarray(y_tr, dtype=np.int64)).to(self.device)
        w_tr_t = torch.from_numpy(np.ascontiguousarray(w_tr, dtype=np.float32)).to(self.device)
        n_s = len(X_tr)
        bs = min(64, n_s)

        tsne = IncrementalTSNE(perplexity=24.0)
        trajectory: list[dict[str, Any]] = []
        last_vis_met: dict[str, Any] = {}
        last_room_met: dict[str, Any] | None = None

        def capture_frame(ep: int, loss_val: float | None, is_init: bool = False) -> dict[str, Any]:
            nonlocal last_vis_met, last_room_met
            W_np = F.normalize(head_w.detach(), p=2, dim=-1).cpu().float().numpy()
            E_cloud = _encode_tail_batch(model, H_cloud, device=self.device, batch_size=64)
            vis_met = _eval_metrics_27(E_cloud, y_cloud, W_np, scale)
            last_vis_met = vis_met

            room_met = None
            if H_room_val is not None and y_room_val is not None and len(y_room_val) > 0:
                E_rv = _encode_tail_batch(model, H_room_val, device=self.device, batch_size=64)
                room_met = _eval_metrics_27(E_rv, y_room_val, W_np, scale)
                last_room_met = room_met

            if is_init:
                tsne.initialize(E_cloud, y_cloud, labels_cloud, is_room=is_room_cloud, init_steps=80, seed=seed)
            else:
                tsne.update(E_cloud, y_cloud, labels_cloud, is_room_new=is_room_cloud, n_steps=16, seed=seed + ep)

            frame = tsne.export_frame(
                epoch=ep,
                loss=round(float(loss_val), 4) if loss_val is not None else None,
                val_top1=vis_met["top1"],
                val_top3=vis_met["top3"],
                room_val_top1=room_met["top1"] if room_met is not None else None,
                room_val_n=room_met["n_val"] if room_met is not None else 0,
            )
            trajectory.append(frame)
            return frame

        frame0 = capture_frame(0, None, is_init=True)
        if progress_cb:
            progress_cb({"type": "adapt_progress", "epoch": 0, "epochs": epochs, "loss": None, "frame": frame0})

        t_start = time.time()
        H_tr_aug = H_tr_clean
        for ep in range(1, epochs + 1):
            if ep == 1 or ep == max(2, epochs // 2 + 1):
                H_tr_aug = _compute_stage2_prefix(model, X_tr, device=self.device, aug=aug, batch_size=64)

            model.train()
            for m in model.modules():
                if isinstance(m, (nn.BatchNorm1d, nn.BatchNorm2d)):
                    m.eval()

            perm_cpu = torch.randperm(n_s)
            ep_loss = 0.0
            n_batches = 0
            for i in range(0, n_s, bs):
                idx_cpu = perm_cpu[i : i + bs]
                hb = H_tr_aug[idx_cpu].to(device=self.device, dtype=torch.float32)
                idx_dev = idx_cpu.to(self.device)
                yb = y_tr_t[idx_dev]
                wb = w_tr_t[idx_dev]

                opt.zero_grad(set_to_none=True)
                with torch.amp.autocast(device_type="mps", dtype=torch.float16, enabled=(self.device.type == "mps")):
                    emb = _encode_tail_from_prefix(model, hb)
                emb = emb.float()
                W = F.normalize(head_w, p=2, dim=-1)
                logits = torch.matmul(emb, W.T) * scale
                ce = F.cross_entropy(logits, yb, label_smoothing=0.04, reduction="none")
                loss = (ce * wb).sum() / torch.clamp(wb.sum(), min=1e-6)
                if not torch.isfinite(loss):
                    raise RuntimeError("Non-finite loss encountered during Full Overfit training")
                loss.backward()
                torch.nn.utils.clip_grad_norm_(hi_params + [head_w], 2.0)
                opt.step()
                ep_loss += float(loss.detach().item())
                n_batches += 1
            sched.step()
            avg_loss = ep_loss / max(n_batches, 1)

            if ep % 2 == 0 or ep == epochs:
                fr = capture_frame(ep, avg_loss, is_init=False)
                if progress_cb:
                    progress_cb({"type": "adapt_progress", "epoch": ep, "epochs": epochs, "loss": round(avg_loss, 4), "frame": fr})
            elif progress_cb:
                progress_cb({"type": "adapt_progress", "epoch": ep, "epochs": epochs, "loss": round(avg_loss, 4), "frame": None})

        # Ensure all 27 keys have a 2D centroid even if a rare key is missing from probe
        final_frame = trajectory[-1]
        for cid, k in enumerate(CLASSES_27):
            if k not in tsne.centroids:
                xy_c = tsne.project_point(init_w[cid])
                tsne.centroids[k] = xy_c
                final_frame["centroids"][k] = xy_c

        pdir = self.profiles_dir / profile_name
        pdir.mkdir(parents=True, exist_ok=True)
        _atomic_torch_save(
            pdir / "full_model.pt",
            {
                "profile_name": profile_name,
                "frontend": self.frontend_name,
                "emb_dim": self.emb_dim,
                "scale": scale,
                "temperature": 1.4,
                "classes": CLASSES_28,
                "encoder": {k: v.detach().cpu().clone() for k, v in model.state_dict().items()},
                "head_w": head_w.detach().cpu().float(),
            },
        )
        tsne.save_state(pdir / "tsne_state.npz")

        per_key_acc = dict(last_vis_met.get("per_key_acc", {}))
        if last_room_met is not None:
            for k, v in last_room_met.get("per_key_acc", {}).items():
                per_key_acc[k] = v

        _atomic_write_json(
            pdir / "embeddings.json",
            {
                "profile_name": profile_name,
                "frame": final_frame,
                "trajectory": trajectory,
                "per_key_acc": per_key_acc,
            },
        )

        now = datetime.now(timezone.utc).isoformat()
        existing_meta: dict[str, Any] = {}
        if (pdir / "meta.json").exists():
            try:
                existing_meta = json.loads((pdir / "meta.json").read_text(encoding="utf-8"))
            except Exception:
                existing_meta = {}

        meta = {
            "name": profile_name,
            "base_model": f"SupCon {self.frontend_name.upper()} Full-FT",
            "frontend": self.frontend_name,
            "device_fitted": str(self.device),
            "init_mode": existing_meta.get("init_mode", init_mode),
            "classes": CLASSES_28,
            "n_classes": len(CLASSES_28),
            "created_at": existing_meta.get("created_at", now),
            "updated_at": now,
            "train_mode": train_mode,
            "epochs": epochs,
            "train_samples": int(len(X_train_27)),
            "val_top1": last_vis_met.get("top1", 0.0),
            "val_top3": last_vis_met.get("top3", 0.0),
            "val_n": last_vis_met.get("n_val", 0),
            "cluster_sep": final_frame["cluster_sep"],
            "room_val_top1": last_room_met["top1"] if last_room_met is not None else None,
            "room_val_top3": last_room_met["top3"] if last_room_met is not None else None,
            "room_val_n": last_room_met["n_val"] if last_room_met is not None else 0,
            "room_sample_total": sum((room_counts or {}).values()),
            "room_noise_total": len(self._room_noise_X),
            "room_counts": room_counts if room_counts is not None else existing_meta.get("room_counts", {k: 0 for k in CLASSES_27}),
            "per_key_acc": per_key_acc,
            "room_floor_dbfs": existing_meta.get("room_floor_dbfs"),
            "sync_offset_ms": existing_meta.get("sync_offset_ms", 53.0),
            "fit_elapsed_sec": round(time.time() - t_start, 2),
        }
        _atomic_write_json(pdir / "meta.json", meta)
        return meta


class ReplayStore:
    """Loads real Monkeytype prompts and reconstructs click-free playable 44.1 kHz WAV clips."""

    def __init__(self, datasets_root: Path = ROOT / "datasets" / "processed") -> None:
        self.datasets_root = Path(datasets_root)
        self.datasets: dict[str, dict[str, Any]] = {}
        self._discover()

    def _discover(self) -> None:
        m2_dir = self.datasets_root / "target_m2_air_v1"
        if (m2_dir / "manifest.parquet").exists() and (m2_dir / "monkeytype_transcript.json").exists():
            self.datasets["m2_air"] = self._load_dataset(
                "m2_air", "MacBook Air M2 (Monkeytype)", m2_dir, "monkeytype", m2_dir / "monkeytype_transcript.json"
            )

        mbp_dir = self.datasets_root / "target_mbp_pro_v1"
        if (mbp_dir / "manifest.parquet").exists():
            for surf, lbl in [("table", "MacBook Pro · Table"), ("pillow", "MacBook Pro · Pillow")]:
                tr_p = mbp_dir / f"monkeytype_transcript_{surf}.json"
                if tr_p.exists():
                    ds_id = f"mbp_pro_{surf}"
                    self.datasets[ds_id] = self._load_dataset(ds_id, lbl, mbp_dir, f"{surf}_monkeytype", tr_p)

    def _load_dataset(
        self, ds_id: str, label: str, ds_dir: Path, split_name: str, transcript_path: Path
    ) -> dict[str, Any]:
        df, X = load_corpus_arrays(ds_dir, preload_ram=True)
        transcript = json.loads(transcript_path.read_text(encoding="utf-8"))
        mt_df = df[df["split"] == split_name]
        row_to_global = dict(zip(mt_df["row_idx"].astype(int), mt_df.index.astype(int)))

        by_pc: dict[tuple[int, int], dict[str, Any]] = {}
        for ev in transcript["events"]:
            if ev.get("matched") and ev.get("key_label") in CLASS_TO_IDX:
                by_pc[(int(ev["prompt_id"]), int(ev["char_index"]))] = ev

        prompts: list[dict[str, Any]] = []
        for p in transcript["prompts"]:
            pid = int(p["prompt_id"])
            txt = p["text"]
            p_events = [by_pc[(pid, ci)] for ci in range(len(txt)) if (pid, ci) in by_pc]
            if not p_events:
                continue
            g_indices = [int(row_to_global[int(ev["row_idx"])]) for ev in p_events]
            times_s = [float(ev["audio_time_s"]) for ev in p_events]
            typed_chars = [" " if ev["key_label"] == "space" else ev["key_label"] for ev in p_events]
            typed_text = "".join(typed_chars)
            prompts.append({
                "prompt_id": pid,
                "prompt_text": txt,
                "typed_text": typed_text,
                "n_chars": len(g_indices),
                "n_words": len(typed_text.split()),
                "global_indices": g_indices,
                "audio_times_s": times_s,
                "windows": X[g_indices],
            })

        return {
            "id": ds_id,
            "label": label,
            "dir": str(ds_dir),
            "prompts": prompts,
            "by_id": {p["prompt_id"]: p for p in prompts},
        }

    def list_datasets(self) -> list[dict[str, Any]]:
        return [
            {
                "id": ds["id"],
                "label": ds["label"],
                "prompts": [
                    {
                        "prompt_id": p["prompt_id"],
                        "typed_text": p["typed_text"],
                        "n_chars": p["n_chars"],
                        "n_words": p["n_words"],
                    }
                    for p in ds["prompts"]
                ],
            }
            for ds in self.datasets.values()
        ]

    def get_prompt(self, dataset_id: str, prompt_id: int) -> dict[str, Any]:
        if dataset_id not in self.datasets:
            raise KeyError(f"Unknown replay dataset '{dataset_id}'")
        ds = self.datasets[dataset_id]
        if prompt_id not in ds["by_id"]:
            raise KeyError(f"Unknown prompt_id {prompt_id} in '{dataset_id}'")
        return ds["by_id"][prompt_id]

    def build_prompt_audio(self, dataset_id: str, prompt_id: int) -> tuple[bytes, list[float], float]:
        """Reconstruct real-timing 44.1 kHz 16-bit WAV from the prompt's real 100 ms windows."""
        p = self.get_prompt(dataset_id, prompt_id)
        windows: np.ndarray = p["windows"]
        raw_times: list[float] = p["audio_times_s"]
        if len(windows) == 0:
            raise ValueError("Empty prompt")

        rel_times = [0.16]
        for i in range(1, len(raw_times)):
            dt = raw_times[i] - raw_times[i - 1]
            dt = float(np.clip(dt, 0.085, 0.75))
            rel_times.append(rel_times[-1] + dt)

        total_sec = rel_times[-1] + 0.30
        total_samples = int(round(total_sec * TARGET_SR))
        buf = np.zeros(total_samples, dtype=np.float64)

        fade = int(round(0.004 * TARGET_SR))
        taper = np.ones(WIN_SAMPLES, dtype=np.float64)
        taper[:fade] = np.linspace(0.0, 1.0, fade)
        taper[-fade:] = np.linspace(1.0, 0.0, fade)

        for win, t_pk in zip(windows, rel_times):
            pk_idx = int(round(t_pk * TARGET_SR))
            s0 = pk_idx - PRE_SAMPLES
            s1 = s0 + WIN_SAMPLES
            if s0 >= 0 and s1 <= total_samples:
                buf[s0:s1] += win.astype(np.float64) * taper

        peak = float(np.max(np.abs(buf)))
        if peak > 1e-6:
            buf = buf * (0.85 / peak)
        pcm16 = np.clip(np.round(buf * 32767.0), -32768, 32767).astype("<i2")

        bio = io.BytesIO()
        with wave.open(bio, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(TARGET_SR)
            wf.writeframes(pcm16.tobytes())

        return bio.getvalue(), [round(t, 4) for t in rel_times], round(total_sec, 4)
