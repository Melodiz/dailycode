"""GPU-batched anti-leakage waveform augmentations for multi-device metric learning.

Prevents encoders from exploiting per-file background room tone on one-file-per-key
corpora (MKA, JBFH, KAD) via:
1. Real SKAID ambient noise mixing (strictly excluding any held-out LODO device_id)
   blended with synthetic colored/babble noise at random +5..+25 dB SNR.
2. Random smooth spectral tilt + parametric EQ jitter (breaks mic/room coloration).
3. Random gain jitter (+-6 dB) and +-3 ms time-shift jitter.
4. Optional mild SpecAugment time/frequency masking on 2D representations.
"""

from __future__ import annotations

import math

import torch
import torch.nn as nn


class AntiLeakageWaveformAugment(nn.Module):
    """Batched GPU waveform augmentation pipeline with toggleable anti-leakage controls."""

    def __init__(
        self,
        sample_rate: int = 44100,
        win_samples: int = 4410,
        noise_bank: torch.Tensor | None = None,
        anti_leakage: bool = True,
        snr_min_db: float = 5.0,
        snr_max_db: float = 25.0,
        max_shift_ms: float = 3.0,
        p_noise: float = 0.85,
        p_eq: float = 0.75,
        p_gain: float = 0.80,
        p_shift: float = 0.80,
    ) -> None:
        super().__init__()
        self.sr = sample_rate
        self.win_samples = win_samples
        self.anti_leakage = anti_leakage
        self.snr_min_db = snr_min_db
        self.snr_max_db = snr_max_db
        self.max_shift = int(round(sample_rate * max_shift_ms / 1000.0))
        self.p_noise = p_noise
        self.p_eq = p_eq
        self.p_gain = p_gain
        self.p_shift = p_shift

        # Precompute normalized frequency grid for fast GPU spectral tilt / colored noise
        freqs = torch.fft.rfftfreq(win_samples, d=1.0 / sample_rate)
        log_f = torch.log10(torch.clamp(freqs, min=80.0) / 1000.0)
        pink_env = 1.0 / torch.sqrt(torch.clamp(freqs, min=80.0))
        pink_env[0] = 0.0
        # High-pass soft mask (>140 Hz) to attenuate low-frequency rumble
        hpf_mask = 1.0 / torch.sqrt(1.0 + (140.0 / torch.clamp(freqs, min=1.0)) ** 8)
        hpf_mask[0] = 0.0

        self.register_buffer("log_f", log_f, persistent=False)
        self.register_buffer("pink_env", pink_env, persistent=False)
        self.register_buffer("hpf_mask", hpf_mask, persistent=False)

        if noise_bank is not None and len(noise_bank) > 0:
            self.register_buffer("noise_bank", noise_bank.float(), persistent=False)
        else:
            self.noise_bank = None

    def _time_shift(self, x: torch.Tensor) -> torch.Tensor:
        if self.max_shift <= 0:
            return x
        B, T = x.shape
        shifts = torch.randint(-self.max_shift, self.max_shift + 1, (B,), device=x.device)
        mask = torch.rand(B, device=x.device) < self.p_shift
        shifts = torch.where(mask, shifts, torch.zeros_like(shifts))
        # Vectorized zero-padded shift
        idx = torch.arange(T, device=x.device)[None, :] - shifts[:, None]
        valid = (idx >= 0) & (idx < T)
        idx_clamped = idx.clamp(0, T - 1)
        out = torch.gather(x, 1, idx_clamped)
        return out * valid.to(x.dtype)

    def _spectral_eq_and_hpf(self, x: torch.Tensor) -> torch.Tensor:
        B, T = x.shape
        spec = torch.fft.rfft(x, dim=1)
        # Apply gentle 140 Hz high-pass to all augmented signals
        gain = self.hpf_mask[None, :].expand(B, -1).clone()

        if self.anti_leakage:
            apply_eq = (torch.rand(B, 1, device=x.device) < self.p_eq).float()
            # Random spectral tilt +-4.5 dB/decade
            tilt_db = (torch.rand(B, 1, device=x.device) * 9.0 - 4.5) * apply_eq
            eq_db = tilt_db * self.log_f[None, :]
            # Two smooth random Gaussian EQ bumps in log-freq space (+-3.5 dB)
            for _ in range(2):
                center = torch.empty(B, 1, device=x.device).uniform_(-0.7, 1.2)
                width = torch.empty(B, 1, device=x.device).uniform_(0.18, 0.45)
                amp_db = (torch.rand(B, 1, device=x.device) * 7.0 - 3.5) * apply_eq
                eq_db = eq_db + amp_db * torch.exp(-0.5 * ((self.log_f[None, :] - center) / width) ** 2)
            gain = gain * torch.pow(10.0, eq_db / 20.0)

        return torch.fft.irfft(spec * gain, n=T, dim=1)

    def _mix_noise(self, x: torch.Tensor) -> torch.Tensor:
        B, T = x.shape
        apply_n = (torch.rand(B, 1, device=x.device) < self.p_noise).float()
        if apply_n.sum() == 0:
            return x

        # Generate colored/babble noise on GPU
        white = torch.randn(B, T, device=x.device)
        color_exp = torch.empty(B, 1, device=x.device).uniform_(0.0, 1.5)
        n_spec = torch.fft.rfft(white, dim=1) * torch.pow(self.pink_env[None, :] + 1e-6, color_exp)
        n_spec[:, 0] = 0.0
        syn_noise = torch.fft.irfft(n_spec, n=T, dim=1)
        syn_noise = syn_noise / torch.clamp(syn_noise.pow(2).mean(dim=1, keepdim=True).sqrt(), min=1e-8)

        if self.noise_bank is not None and len(self.noise_bank) > 0:
            idx = torch.randint(0, len(self.noise_bank), (B,), device=x.device)
            real_noise = self.noise_bank[idx]
            # Random circular shift on noise clip for diversity
            r_shift = int(torch.randint(0, T, (1,)).item())
            real_noise = torch.roll(real_noise, shifts=r_shift, dims=1)
            alpha = torch.empty(B, 1, device=x.device).uniform_(0.35, 0.85)
            noise = alpha * real_noise + (1.0 - alpha) * syn_noise
        else:
            noise = syn_noise

        noise = noise / torch.clamp(noise.pow(2).mean(dim=1, keepdim=True).sqrt(), min=1e-8)
        sig_rms = torch.clamp(x.pow(2).mean(dim=1, keepdim=True).sqrt(), min=1e-7)
        snr_db = torch.empty(B, 1, device=x.device).uniform_(self.snr_min_db, self.snr_max_db)
        scale = sig_rms * torch.pow(10.0, -snr_db / 20.0) * apply_n
        return x + noise * scale

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        if not self.training:
            return x
        x = self._time_shift(x)
        x = self._spectral_eq_and_hpf(x)
        if self.anti_leakage:
            x = self._mix_noise(x)
            # Random gain jitter (+-6 dB)
            apply_g = (torch.rand(x.size(0), 1, device=x.device) < self.p_gain).float()
            gain_db = (torch.rand(x.size(0), 1, device=x.device) * 12.0 - 6.0) * apply_g
            x = x * torch.pow(10.0, gain_db / 20.0)
        return x


class SpecAugment2D(nn.Module):
    """Lightweight time/frequency masking for 2D spectrograms (B, 1, F, T)."""

    def __init__(self, freq_mask: int = 16, time_mask: int = 8, p: float = 0.5) -> None:
        super().__init__()
        self.freq_mask = freq_mask
        self.time_mask = time_mask
        self.p = p

    def forward(self, spec: torch.Tensor) -> torch.Tensor:
        if not self.training or torch.rand(1).item() > self.p:
            return spec
        B, C, F, T = spec.shape
        out = spec.clone()
        f_w = int(torch.randint(1, max(2, min(self.freq_mask, F // 4)), (1,)).item())
        f0 = int(torch.randint(0, max(1, F - f_w), (1,)).item())
        out[:, :, f0 : f0 + f_w, :] = 0.0
        t_w = int(torch.randint(1, max(2, min(self.time_mask, T // 4)), (1,)).item())
        t0 = int(torch.randint(0, max(1, T - t_w), (1,)).item())
        out[:, :, :, t0 : t0 + t_w] = 0.0
        return out
