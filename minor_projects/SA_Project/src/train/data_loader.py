"""Fast RAM/VRAM data preloading and device-balanced within-device episodic sampler.

Key design choices:
- `pretrain_v1` is 84,260 x 4410 float32 (~1.49 GB): preloaded straight into RAM/VRAM
  for zero disk I/O bottleneck during training.
- `SKAID` is ~83% of `pretrain_v1`: devices are sampled with `1 / sqrt(N_device)` weight
  so smaller multi-hardware sets (MKA, JBFH, KAD, Pinto) receive strong representation.
- Every batch consists of `D_per_batch` devices x `C_per_device` keys x `M_per_key` shots
  strictly within the same `device_id`, guaranteeing valid within-device positives & negatives
  for SupCon, Episodic ProtoNet, and Within-Device ArcFace.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import torch

from eval.metrics import load_corpus_arrays


class PretrainMemoryStore:
    """In-memory waveform & metadata container with LODO exclusion support."""

    def __init__(
        self,
        pretrain_dir: str | Path,
        exclude_devices: list[str] | None = None,
        noise_dir: str | Path | None = None,
        device_for_tensors: torch.device | None = None,
    ) -> None:
        df, X = load_corpus_arrays(pretrain_dir, preload_ram=True)
        excl = set(exclude_devices or [])
        if excl:
            keep_mask = ~df["device_id"].isin(excl).to_numpy()
            df = df.loc[keep_mask].reset_index(drop=True)
            X = X[keep_mask]

        self.df = df
        self.X_np = np.ascontiguousarray(X, dtype=np.float32)
        self.X = torch.from_numpy(self.X_np)
        if device_for_tensors is not None and device_for_tensors.type == "cuda":
            # 1.49 GB fits effortlessly inside A100 40/80GB or L4 24GB VRAM!
            self.X = self.X.to(device_for_tensors, non_blocking=True)

        self.devices = sorted(df["device_id"].unique().tolist())
        self.keys = sorted(df["key_label"].unique().tolist())
        self.dev2id = {d: i for i, d in enumerate(self.devices)}
        self.key2id = {k: i for i, k in enumerate(self.keys)}

        self.device_ids_np = np.array([self.dev2id[d] for d in df["device_id"]], dtype=np.int64)
        self.key_ids_np = np.array([self.key2id[k] for k in df["key_label"]], dtype=np.int64)

        # Build device -> key -> indices lookup and valid device_key_mask (n_dev, n_key)
        self.dev_key_indices: dict[int, dict[int, np.ndarray]] = {}
        self.device_key_mask = torch.zeros((len(self.devices), len(self.keys)), dtype=torch.bool)
        self.eligible_devices: list[int] = []
        self.dev_weights: list[float] = []

        for d_name, d_id in self.dev2id.items():
            d_idx = np.flatnonzero(self.device_ids_np == d_id)
            k_map: dict[int, np.ndarray] = {}
            for k_id in np.unique(self.key_ids_np[d_idx]):
                rows = d_idx[self.key_ids_np[d_idx] == k_id]
                self.device_key_mask[d_id, int(k_id)] = True
                if len(rows) >= 2:  # need >=2 samples for within-device positive pair
                    k_map[int(k_id)] = rows
            if len(k_map) >= 4:
                self.dev_key_indices[d_id] = k_map
                self.eligible_devices.append(d_id)
                # 1 / sqrt(N_device) weight balances SKAID vs MKA/JBFH/KAD/Pinto
                self.dev_weights.append(1.0 / math.sqrt(float(len(d_idx))))

        w_arr = np.array(self.dev_weights, dtype=np.float64)
        self.dev_probs = w_arr / w_arr.sum()

        # Load SKAID ambient noise bank (excluding any LODO held-out device_id!)
        self.noise_bank: torch.Tensor | None = None
        if noise_dir is not None:
            ndir = Path(noise_dir)
            nb_path = ndir / "skaid_noise_bank.npy"
            nm_path = ndir / "skaid_noise_meta.json"
            if nb_path.exists():
                nb = np.load(nb_path).astype(np.float32)
                if nm_path.exists() and excl:
                    nm = json.loads(nm_path.read_text())
                    n_devs = nm.get("device_ids", [])
                    if len(n_devs) == len(nb):
                        keep_n = np.array([d not in excl for d in n_devs], dtype=bool)
                        nb = nb[keep_n]
                self.noise_bank = torch.from_numpy(np.ascontiguousarray(nb))

    @property
    def n_samples(self) -> int:
        return len(self.df)

    @property
    def n_devices(self) -> int:
        return len(self.devices)

    @property
    def n_keys(self) -> int:
        return len(self.keys)

    def sample_within_device_batch(
        self,
        rng: np.random.Generator,
        devices_per_batch: int = 4,
        keys_per_device: int = 16,
        shots_per_key: int = 4,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """Sample a balanced batch of (D x C x M) waveforms strictly within device_ids."""
        chosen_devs = rng.choice(
            self.eligible_devices,
            size=min(devices_per_batch, len(self.eligible_devices)),
            replace=False,
            p=self.dev_probs,
        )
        idxs = []
        y_keys = []
        y_devs = []
        for d_id in chosen_devs:
            k_map = self.dev_key_indices[int(d_id)]
            avail_keys = list(k_map.keys())
            n_k = min(keys_per_device, len(avail_keys))
            chosen_keys = rng.choice(avail_keys, size=n_k, replace=False)
            for k_id in chosen_keys:
                pool = k_map[int(k_id)]
                replace = len(pool) < shots_per_key
                chosen_rows = rng.choice(pool, size=shots_per_key, replace=replace)
                idxs.extend(chosen_rows.tolist())
                y_keys.extend([int(k_id)] * shots_per_key)
                y_devs.extend([int(d_id)] * shots_per_key)

        idx_t = torch.tensor(idxs, dtype=torch.long, device=self.X.device)
        wavs = self.X[idx_t]
        keys_t = torch.tensor(y_keys, dtype=torch.long, device=self.X.device)
        devs_t = torch.tensor(y_devs, dtype=torch.long, device=self.X.device)
        return wavs, keys_t, devs_t

    def sample_uniform_ce_batch(
        self,
        rng: np.random.Generator,
        batch_size: int = 256,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """Standard device-balanced random batch for Naive Cross-Device CE control."""
        # Sample devices using same 1/sqrt(N_device) probability so data exposure matches metric runs,
        # while objective itself ignores device_id (pure pooled cross-device CE).
        return self.sample_within_device_batch(
            rng,
            devices_per_batch=8,
            keys_per_device=16,
            shots_per_key=max(2, batch_size // 128),
        )


import math  # placed cleanly for sqrt in PretrainMemoryStore
