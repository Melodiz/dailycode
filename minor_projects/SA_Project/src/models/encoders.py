"""Acoustic neural encoders, LoRA adapters, and within-device metric objectives.

Supports:
- 2D SE-ResNet acoustic encoder over Linear STFT / Mel / CQT `(B, 1, F, T)` -> L2-norm 256-d emb
- 1D Sinc/Raw CNN acoustic encoder over raw 44.1 kHz waveforms `(B, 4410)` -> L2-norm 256-d emb
- Lightweight LoRA injection for k=10, 20 target adaptation
- Within-device metric losses: SupCon, Episodic ProtoNet, Within-Device ArcFace
- Control objective: Naive Cross-Device Cross-Entropy (exposing same L2-norm penultimate emb)
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from models.frontends import SincConv1d, _highpass_fft_batch, build_frontend


class SEBlock2D(nn.Module):
    def __init__(self, ch: int, reduction: int = 8) -> None:
        super().__init__()
        mid = max(ch // reduction, 16)
        self.fc = nn.Sequential(
            nn.AdaptiveAvgPool2d(1),
            nn.Flatten(),
            nn.Linear(ch, mid),
            nn.SiLU(inplace=True),
            nn.Linear(mid, ch),
            nn.Sigmoid(),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        w = self.fc(x).unsqueeze(-1).unsqueeze(-1)
        return x * w


class ResBlock2D(nn.Module):
    def __init__(self, in_ch: int, out_ch: int, stride: tuple[int, int] = (1, 1), drop: float = 0.05) -> None:
        super().__init__()
        self.conv1 = nn.Conv2d(in_ch, out_ch, 3, stride=stride, padding=1, bias=False)
        self.bn1 = nn.BatchNorm2d(out_ch)
        self.conv2 = nn.Conv2d(out_ch, out_ch, 3, stride=1, padding=1, bias=False)
        self.bn2 = nn.BatchNorm2d(out_ch)
        self.se = SEBlock2D(out_ch)
        self.act = nn.SiLU(inplace=True)
        self.drop = nn.Dropout2d(drop) if drop > 0 else nn.Identity()
        self.shortcut = (
            nn.Sequential(nn.Conv2d(in_ch, out_ch, 1, stride=stride, bias=False), nn.BatchNorm2d(out_ch))
            if stride != (1, 1) or in_ch != out_ch
            else nn.Identity()
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = self.act(self.bn1(self.conv1(x)))
        h = self.drop(h)
        h = self.se(self.bn2(self.conv2(h)))
        return self.act(h + self.shortcut(x))


class ResBlock1D(nn.Module):
    def __init__(self, in_ch: int, out_ch: int, stride: int = 1, k: int = 7, drop: float = 0.05) -> None:
        super().__init__()
        pad = k // 2
        self.conv1 = nn.Conv1d(in_ch, out_ch, k, stride=stride, padding=pad, bias=False)
        self.bn1 = nn.BatchNorm1d(out_ch)
        self.conv2 = nn.Conv1d(out_ch, out_ch, k, stride=1, padding=pad, bias=False)
        self.bn2 = nn.BatchNorm1d(out_ch)
        self.act = nn.SiLU(inplace=True)
        self.drop = nn.Dropout(drop) if drop > 0 else nn.Identity()
        self.shortcut = (
            nn.Sequential(nn.Conv1d(in_ch, out_ch, 1, stride=stride, bias=False), nn.BatchNorm1d(out_ch))
            if stride != 1 or in_ch != out_ch
            else nn.Identity()
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = self.act(self.bn1(self.conv1(x)))
        h = self.drop(h)
        h = self.bn2(self.conv2(h))
        return self.act(h + self.shortcut(x))


class LoRALinear(nn.Module):
    """Low-rank adapter wrapping an existing frozen nn.Linear layer."""

    def __init__(self, base: nn.Linear, rank: int = 8, alpha: float = 16.0) -> None:
        super().__init__()
        self.base = base
        for p in self.base.parameters():
            p.requires_grad = False
        self.scale = alpha / rank
        self.lora_a = nn.Parameter(torch.randn(rank, base.in_features) * (1.0 / math.sqrt(base.in_features)))
        self.lora_b = nn.Parameter(torch.zeros(base.out_features, rank))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.base(x) + (x @ self.lora_a.T @ self.lora_b.T) * self.scale


class LoRAConv2d(nn.Module):
    """Low-rank 1x1 / channel adapter wrapping an existing frozen nn.Conv2d."""

    def __init__(self, base: nn.Conv2d, rank: int = 8, alpha: float = 16.0) -> None:
        super().__init__()
        self.base = base
        for p in self.base.parameters():
            p.requires_grad = False
        self.scale = alpha / rank
        self.lora_down = nn.Conv2d(
            base.in_channels,
            rank,
            kernel_size=base.kernel_size,
            stride=base.stride,
            padding=base.padding,
            bias=False,
        )
        self.lora_up = nn.Conv2d(rank, base.out_channels, kernel_size=1, bias=False)
        nn.init.kaiming_uniform_(self.lora_down.weight, a=math.sqrt(5))
        nn.init.zeros_(self.lora_up.weight)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.base(x) + self.lora_up(self.lora_down(x)) * self.scale


class AcousticEncoder2D(nn.Module):
    """2D SE-ResNet encoder over STFT / Mel / CQT spectrograms -> L2-normalized embedding."""

    def __init__(
        self,
        frontend_name: str = "stft",
        emb_dim: int = 256,
        widths: tuple[int, int, int, int] = (64, 128, 256, 384),
        drop: float = 0.05,
        spec_aug: nn.Module | None = None,
    ) -> None:
        super().__init__()
        self.frontend_name = frontend_name
        self.emb_dim = emb_dim
        self.frontend = build_frontend(frontend_name)
        self.spec_aug = spec_aug

        w1, w2, w3, w4 = widths
        self.stem = nn.Sequential(
            nn.Conv2d(1, w1, kernel_size=3, stride=(2, 1), padding=1, bias=False),
            nn.BatchNorm2d(w1),
            nn.SiLU(inplace=True),
        )
        self.stage1 = nn.Sequential(ResBlock2D(w1, w1, (1, 1), drop), ResBlock2D(w1, w1, (1, 1), drop))
        self.stage2 = nn.Sequential(ResBlock2D(w1, w2, (2, 2), drop), ResBlock2D(w2, w2, (1, 1), drop))
        self.stage3 = nn.Sequential(ResBlock2D(w2, w3, (2, 2), drop), ResBlock2D(w3, w3, (1, 1), drop))
        self.stage4 = nn.Sequential(ResBlock2D(w3, w4, (2, 2), drop), ResBlock2D(w4, w4, (1, 1), drop))

        # Mean + Std statistics pooling preserves transient peak + spectral spread
        self.head = nn.Sequential(
            nn.Linear(w4 * 2, emb_dim * 2),
            nn.LayerNorm(emb_dim * 2),
            nn.SiLU(inplace=True),
            nn.Linear(emb_dim * 2, emb_dim),
        )

    def encode(self, wav: torch.Tensor) -> torch.Tensor:
        x = self.frontend(wav)
        if self.training and self.spec_aug is not None:
            x = self.spec_aug(x)
        x = self.stem(x)
        x = self.stage1(x)
        x = self.stage2(x)
        x = self.stage3(x)
        x = self.stage4(x)
        mean = x.mean(dim=(-2, -1))
        std = torch.clamp(x.var(dim=(-2, -1), unbiased=False) + 1e-5, min=1e-5).sqrt()
        h = torch.cat([mean, std], dim=1)
        emb = self.head(h)
        return F.normalize(emb, p=2, dim=-1)

    def forward(self, wav: torch.Tensor) -> torch.Tensor:
        return self.encode(wav)


class AcousticEncoder1D(nn.Module):
    """1D Raw-Conv or SincNet waveform encoder at 44.1 kHz -> L2-normalized embedding."""

    def __init__(
        self,
        frontend_name: str = "sinc1d",  # "sinc1d" or "raw1d"
        emb_dim: int = 256,
        widths: tuple[int, int, int, int] = (64, 128, 256, 384),
        drop: float = 0.05,
    ) -> None:
        super().__init__()
        self.frontend_name = frontend_name
        self.emb_dim = emb_dim
        w1, w2, w3, w4 = widths

        if frontend_name == "sinc1d":
            self.frontend: nn.Module = SincConv1d(out_channels=w1, kernel_size=251, stride=4)
            self.is_sinc = True
        elif frontend_name == "raw1d":
            self.frontend = nn.Conv1d(1, w1, kernel_size=251, stride=4, padding=125, bias=False)
            self.is_sinc = False
        else:
            raise ValueError(f"Unknown 1D frontend: {frontend_name}")

        self.front_bn = nn.BatchNorm1d(w1)
        self.stage1 = nn.Sequential(ResBlock1D(w1, w1, stride=2, k=7, drop=drop), ResBlock1D(w1, w1, stride=1, k=7, drop=drop))
        self.stage2 = nn.Sequential(ResBlock1D(w1, w2, stride=2, k=5, drop=drop), ResBlock1D(w2, w2, stride=1, k=5, drop=drop))
        self.stage3 = nn.Sequential(ResBlock1D(w2, w3, stride=2, k=5, drop=drop), ResBlock1D(w3, w3, stride=1, k=5, drop=drop))
        self.stage4 = nn.Sequential(ResBlock1D(w3, w4, stride=2, k=3, drop=drop), ResBlock1D(w4, w4, stride=1, k=3, drop=drop))

        self.head = nn.Sequential(
            nn.Linear(w4 * 2, emb_dim * 2),
            nn.LayerNorm(emb_dim * 2),
            nn.SiLU(inplace=True),
            nn.Linear(emb_dim * 2, emb_dim),
        )

    def encode(self, wav: torch.Tensor) -> torch.Tensor:
        if self.is_sinc:
            x = self.frontend(wav)
        else:
            w = _highpass_fft_batch(wav)
            w = w / torch.clamp(w.pow(2).mean(dim=-1, keepdim=True).sqrt(), min=1e-7)
            x = F.silu(self.frontend(w.unsqueeze(1)))
        x = self.front_bn(x)
        x = self.stage1(x)
        x = self.stage2(x)
        x = self.stage3(x)
        x = self.stage4(x)
        mean = x.mean(dim=-1)
        std = torch.clamp(x.var(dim=-1, unbiased=False) + 1e-5, min=1e-5).sqrt()
        h = torch.cat([mean, std], dim=1)
        return F.normalize(self.head(h), p=2, dim=-1)

    def forward(self, wav: torch.Tensor) -> torch.Tensor:
        return self.encode(wav)

    @torch.no_grad()
    def export_first_layer_ffts(self, n_fft: int = 1024) -> dict[str, Any]:
        """Export magnitude FFTs of learned 1st-layer 1D filters (0..22.05 kHz)."""
        if self.is_sinc:
            assert isinstance(self.frontend, SincConv1d)
            return self.frontend.export_filter_ffts(n_fft=n_fft)
        w = self.frontend.weight.squeeze(1).detach().cpu().numpy()
        freqs = np.fft.rfftfreq(n_fft, d=1.0 / 44100.0)
        mag = np.abs(np.fft.rfft(w, n=n_fft, axis=1))
        peak_hz = freqs[np.argmax(mag, axis=1)]
        return {
            "sample_rate": 44100,
            "n_filters": int(w.shape[0]),
            "kernel_size": int(w.shape[1]),
            "freqs_hz": freqs.tolist(),
            "peak_hz": peak_hz.tolist(),
            "mag_response": mag.tolist(),
        }


def build_encoder(
    frontend: str = "stft",
    emb_dim: int = 256,
    widths: tuple[int, int, int, int] = (64, 128, 256, 384),
    drop: float = 0.05,
    spec_aug: nn.Module | None = None,
) -> nn.Module:
    if frontend in ("stft", "mel", "cqt"):
        return AcousticEncoder2D(frontend_name=frontend, emb_dim=emb_dim, widths=widths, drop=drop, spec_aug=spec_aug)
    if frontend in ("sinc1d", "raw1d"):
        return AcousticEncoder1D(frontend_name=frontend, emb_dim=emb_dim, widths=widths, drop=drop)
    raise ValueError(f"Unknown encoder frontend: {frontend}")


def inject_lora(encoder: nn.Module, rank: int = 8, alpha: float = 16.0) -> list[nn.Parameter]:
    """Freeze encoder and inject trainable LoRA adapters into stage3, stage4, and head."""
    for p in encoder.parameters():
        p.requires_grad = False

    # Wrap head linear layers
    if hasattr(encoder, "head") and isinstance(encoder.head, nn.Sequential):
        for i, m in enumerate(encoder.head):
            if isinstance(m, nn.Linear):
                encoder.head[i] = LoRALinear(m, rank=rank, alpha=alpha)

    # Wrap convs in stage3 and stage4 for 2D encoders
    for stage_name in ("stage3", "stage4"):
        stage = getattr(encoder, stage_name, None)
        if stage is None:
            continue
        for blk in stage:
            if isinstance(blk, ResBlock2D):
                blk.conv1 = LoRAConv2d(blk.conv1, rank=rank, alpha=alpha)
                blk.conv2 = LoRAConv2d(blk.conv2, rank=rank, alpha=alpha)
            elif isinstance(blk, ResBlock1D):
                # Unfreeze last stage convs lightly for 1D
                for p in blk.parameters():
                    p.requires_grad = True

    return [p for p in encoder.parameters() if p.requires_grad]


def count_parameters(model: nn.Module) -> dict[str, int]:
    total = sum(p.numel() for p in model.parameters())
    trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
    return {"total": int(total), "trainable": int(trainable)}


# ---------------------------------------------------------------------------
# Metric Learning & Control Loss Functions
# ---------------------------------------------------------------------------


class WithinDeviceSupConLoss(nn.Module):
    """Supervised Contrastive Loss strictly masking positives AND negatives to same device_id."""

    def __init__(self, temperature: float = 0.07) -> None:
        super().__init__()
        self.temperature = temperature

    def forward(self, emb: torch.Tensor, key_ids: torch.Tensor, device_ids: torch.Tensor) -> torch.Tensor:
        # emb: (B, D) L2-normalized
        B = emb.size(0)
        sim = torch.matmul(emb, emb.T) / self.temperature
        eye = torch.eye(B, dtype=torch.bool, device=emb.device)
        same_dev = (device_ids[:, None] == device_ids[None, :]) & (~eye)
        pos_mask = same_dev & (key_ids[:, None] == key_ids[None, :])

        # Mask out self and cross-device entries with -1e4 (fp16/bf16 safe)
        logits = sim.masked_fill(~same_dev, -1e4)
        # Numerical stability per row over same_dev entries
        row_max = logits.max(dim=1, keepdim=True).values.detach()
        logits_stable = logits - row_max
        exp_logits = torch.exp(logits_stable) * same_dev.float()
        log_denom = torch.log(exp_logits.sum(dim=1, keepdim=True) + 1e-8)
        log_prob = logits_stable - log_denom

        pos_count = pos_mask.float().sum(dim=1)
        valid = pos_count > 0
        if not torch.any(valid):
            return emb.sum() * 0.0
        mean_log_prob_pos = (pos_mask.float() * log_prob).sum(dim=1)[valid] / pos_count[valid]
        return -mean_log_prob_pos.mean()


class WithinDeviceProtoNetLoss(nn.Module):
    """Episodic Prototypical Loss computed strictly inside each device's sub-batch."""

    def __init__(self, scale: float = 18.0) -> None:
        super().__init__()
        self.scale = scale

    def forward(self, emb: torch.Tensor, key_ids: torch.Tensor, device_ids: torch.Tensor) -> torch.Tensor:
        losses = []
        unique_devs = torch.unique(device_ids)
        for d in unique_devs:
            d_mask = device_ids == d
            e_d = emb[d_mask]
            y_d = key_ids[d_mask]
            keys = torch.unique(y_d)
            if len(keys) < 2:
                continue
            protos = []
            q_embs = []
            q_targets = []
            valid_c = 0
            for k in keys:
                k_idx = torch.nonzero(y_d == k, as_tuple=False).squeeze(1)
                if len(k_idx) < 2:
                    continue
                half = len(k_idx) // 2
                sup = e_d[k_idx[:half]]
                qry = e_d[k_idx[half:]]
                protos.append(F.normalize(sup.mean(dim=0), p=2, dim=-1))
                q_embs.append(qry)
                q_targets.append(torch.full((len(qry),), valid_c, dtype=torch.long, device=emb.device))
                valid_c += 1
            if valid_c < 2:
                continue
            P = torch.stack(protos, dim=0)  # (C, D)
            Q = torch.cat(q_embs, dim=0)    # (Nq, D)
            T = torch.cat(q_targets, dim=0) # (Nq,)
            logits = torch.matmul(Q, P.T) * self.scale
            losses.append(F.cross_entropy(logits, T))

        if not losses:
            return emb.sum() * 0.0
        return torch.stack(losses).mean()


class WithinDeviceArcFaceHead(nn.Module):
    """Per-device angular-margin softmax: each device owns an isolated key classifier subspace.

    Prevents cross-device shortcuts because sample i's denominator includes ONLY keys
    from the same device_id.
    """

    def __init__(
        self,
        emb_dim: int,
        n_devices: int,
        n_keys: int,
        scale: float = 24.0,
        margin: float = 0.25,
    ) -> None:
        super().__init__()
        self.n_devices = n_devices
        self.n_keys = n_keys
        self.scale = scale
        self.margin = margin
        self.cos_m = math.cos(margin)
        self.sin_m = math.sin(margin)
        self.th = math.cos(math.pi - margin)
        self.mm = math.sin(math.pi - margin) * margin
        # Weight tensor (n_devices, n_keys, emb_dim) — tiny: 34 * 86 * 256 * 4B ~ 3 MB
        self.weight = nn.Parameter(torch.empty(n_devices, n_keys, emb_dim))
        nn.init.xavier_uniform_(self.weight)

    def forward(
        self,
        emb: torch.Tensor,
        key_ids: torch.Tensor,
        device_ids: torch.Tensor,
        device_key_mask: torch.Tensor | None = None,
    ) -> torch.Tensor:
        W = F.normalize(self.weight, p=2, dim=-1)  # (Dev, K, D)
        # Gather each sample's device weight matrix: (B, K, D)
        W_b = W[device_ids]
        cosine = torch.bmm(W_b, emb.unsqueeze(-1)).squeeze(-1).clamp(-1.0 + 1e-6, 1.0 - 1e-6)
        sine = torch.sqrt(torch.clamp(1.0 - cosine * cosine, min=1e-6))
        phi = cosine * self.cos_m - sine * self.sin_m
        phi = torch.where(cosine > self.th, phi, cosine - self.mm)

        one_hot = F.one_hot(key_ids, num_classes=self.n_keys).to(cosine.dtype)
        logits = (one_hot * phi + (1.0 - one_hot) * cosine) * self.scale
        if device_key_mask is not None:
            # Mask out keys that never exist on this device so denominator is exact
            valid_mask = device_key_mask[device_ids]
            logits = logits.masked_fill(~valid_mask, -1e4)
        return F.cross_entropy(logits, key_ids)


class NaiveCrossDeviceCEHead(nn.Module):
    """Ablation control: standard pooled cosine/linear CE ignoring device_id."""

    def __init__(self, emb_dim: int, n_keys: int, scale: float = 20.0, label_smoothing: float = 0.05) -> None:
        super().__init__()
        self.scale = scale
        self.label_smoothing = label_smoothing
        self.weight = nn.Parameter(torch.empty(n_keys, emb_dim))
        nn.init.xavier_uniform_(self.weight)

    def forward(self, emb: torch.Tensor, key_ids: torch.Tensor) -> torch.Tensor:
        W = F.normalize(self.weight, p=2, dim=-1)
        logits = torch.matmul(emb, W.T) * self.scale
        return F.cross_entropy(logits, key_ids, label_smoothing=self.label_smoothing)
