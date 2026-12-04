"""44.1 kHz signal-representation frontends for AIE 3005 frontend ablations.

Implements four modular frontends taking raw mono waveforms `(B, 4410)`:
1. `stft`: Linear STFT log-magnitude `(B, 1, 257, 69)` — preserves high-freq click detail.
2. `mel`: 128-band Mel-spectrogram `(B, 1, 128, 69)` — auditory warped frequency axis.
3. `cqt`: 120-bin Constant-Q log-frequency filterbank `(B, 1, 120, 69)` — geometric spacing.
4. `sinc1d`: Learnable 1D SincNet-style bandpass filterbank `(B, 64, T')` with exact
   Fourier frequency-response export for AIE 3005 learned-vs-Fourier filter comparison.
"""

from __future__ import annotations

import math

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

SR = 44100


def _instance_norm_2d(x: torch.Tensor, eps: float = 1e-5) -> torch.Tensor:
    mean = x.mean(dim=(-2, -1), keepdim=True)
    std = x.std(dim=(-2, -1), keepdim=True)
    return (x - mean) / (std + eps)


def _highpass_fft_batch(x: torch.Tensor, sr: int = SR, cutoff_hz: float = 150.0) -> torch.Tensor:
    """Fast zero-phase Butterworth-magnitude 150 Hz HPF on GPU."""
    T = x.shape[-1]
    freqs = torch.fft.rfftfreq(T, d=1.0 / sr, device=x.device, dtype=x.dtype)
    h = 1.0 / torch.sqrt(1.0 + (cutoff_hz / torch.clamp(freqs, min=1.0)) ** 8)
    h[0] = 0.0
    return torch.fft.irfft(torch.fft.rfft(x, dim=-1) * h, n=T, dim=-1)


class LinearSTFTFrontend(nn.Module):
    """High-resolution 44.1 kHz Linear STFT log-magnitude frontend -> (B, 1, 257, T)."""

    def __init__(self, n_fft: int = 512, hop_length: int = 64, apply_hpf: bool = True) -> None:
        super().__init__()
        self.n_fft = n_fft
        self.hop_length = hop_length
        self.apply_hpf = apply_hpf
        self.register_buffer("window", torch.hann_window(n_fft), persistent=False)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        if self.apply_hpf:
            x = _highpass_fft_batch(x)
        # RMS normalize per clip for amplitude invariance
        x = x / torch.clamp(x.pow(2).mean(dim=-1, keepdim=True).sqrt(), min=1e-7)
        stft = torch.stft(
            x,
            n_fft=self.n_fft,
            hop_length=self.hop_length,
            win_length=self.n_fft,
            window=self.window,
            center=True,
            return_complex=True,
        )
        mag = torch.log(torch.abs(stft) + 1e-5)
        return _instance_norm_2d(mag.unsqueeze(1))


class MelFrontend(nn.Module):
    """128-band Mel-spectrogram frontend at 44.1 kHz -> (B, 1, 128, T)."""

    def __init__(
        self,
        n_fft: int = 512,
        hop_length: int = 64,
        n_mels: int = 128,
        f_min: float = 80.0,
        f_max: float = 22050.0,
        apply_hpf: bool = True,
    ) -> None:
        super().__init__()
        self.n_fft = n_fft
        self.hop_length = hop_length
        self.apply_hpf = apply_hpf
        self.register_buffer("window", torch.hann_window(n_fft), persistent=False)

        fft_hz = np.fft.rfftfreq(n_fft, 1.0 / SR)
        m_min = 2595.0 * np.log10(1.0 + f_min / 700.0)
        m_max = 2595.0 * np.log10(1.0 + f_max / 700.0)
        edges = 700.0 * (10.0 ** (np.linspace(m_min, m_max, n_mels + 2) / 2595.0) - 1.0)
        fb = np.zeros((n_mels, len(fft_hz)), dtype=np.float32)
        for i in range(n_mels):
            lo, mid, hi = edges[i], edges[i + 1], edges[i + 2]
            fb[i] = np.maximum(0.0, np.minimum((fft_hz - lo) / max(mid - lo, 1e-9), (hi - fft_hz) / max(hi - mid, 1e-9)))
        self.register_buffer("mel_fb", torch.from_numpy(fb), persistent=False)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        if self.apply_hpf:
            x = _highpass_fft_batch(x)
        x = x / torch.clamp(x.pow(2).mean(dim=-1, keepdim=True).sqrt(), min=1e-7)
        stft = torch.stft(
            x,
            n_fft=self.n_fft,
            hop_length=self.hop_length,
            win_length=self.n_fft,
            window=self.window,
            center=True,
            return_complex=True,
        )
        power = stft.abs().pow(2)
        mel = torch.matmul(self.mel_fb, power)
        log_mel = torch.log(mel + 1e-6)
        return _instance_norm_2d(log_mel.unsqueeze(1))


class CQTFrontend(nn.Module):
    """GPU-native Constant-Q filterbank at 44.1 kHz -> (B, 1, n_bins, T).

    Uses a multi-resolution STFT (`n_fft=1024`) projected onto exact log-spaced Constant-Q
    triangular/Gaussian kernels (`f_min=110 Hz`, `bins_per_octave=16`, `120` bins up to ~19.9 kHz)
    for fast, artifact-free GPU execution.
    """

    def __init__(
        self,
        n_fft: int = 1024,
        hop_length: int = 64,
        f_min: float = 110.0,
        bins_per_octave: int = 16,
        n_bins: int = 120,
        apply_hpf: bool = True,
    ) -> None:
        super().__init__()
        self.n_fft = n_fft
        self.hop_length = hop_length
        self.apply_hpf = apply_hpf
        self.register_buffer("window", torch.hann_window(n_fft), persistent=False)

        fft_hz = np.fft.rfftfreq(n_fft, 1.0 / SR)
        centers = f_min * (2.0 ** (np.arange(n_bins) / bins_per_octave))
        q = 1.0 / (2.0 ** (1.0 / bins_per_octave) - 1.0)
        fb = np.zeros((n_bins, len(fft_hz)), dtype=np.float32)
        df = SR / n_fft
        for i, fc in enumerate(centers):
            bw = max(fc / q, 1.25 * df)
            sigma = 0.5 * bw
            w = np.exp(-0.5 * ((fft_hz - fc) / sigma) ** 2)
            w_sum = float(w.sum())
            if w_sum > 1e-9:
                fb[i] = w / w_sum
        self.register_buffer("cqt_fb", torch.from_numpy(fb), persistent=False)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        if self.apply_hpf:
            x = _highpass_fft_batch(x)
        x = x / torch.clamp(x.pow(2).mean(dim=-1, keepdim=True).sqrt(), min=1e-7)
        stft = torch.stft(
            x,
            n_fft=self.n_fft,
            hop_length=self.hop_length,
            win_length=self.n_fft,
            window=self.window,
            center=True,
            return_complex=True,
        )
        power = stft.abs().pow(2)
        cqt = torch.matmul(self.cqt_fb, power)
        log_cqt = torch.log(cqt + 1e-6)
        return _instance_norm_2d(log_cqt.unsqueeze(1))


class SincConv1d(nn.Module):
    """Parameterized 1D Sinc bandpass filterbank (Ravanelli & Bengio) at 44.1 kHz.

    Directly connects AIE 3005 classical FIR bandpass filter design with learned neural filters.
    """

    def __init__(
        self,
        out_channels: int = 64,
        kernel_size: int = 251,
        sr: int = SR,
        stride: int = 4,
        min_low_hz: float = 100.0,
        min_band_hz: float = 120.0,
        apply_hpf: bool = True,
    ) -> None:
        super().__init__()
        if kernel_size % 2 == 0:
            kernel_size += 1
        self.out_channels = out_channels
        self.kernel_size = kernel_size
        self.sr = sr
        self.stride = stride
        self.min_low_hz = min_low_hz
        self.min_band_hz = min_band_hz
        self.apply_hpf = apply_hpf

        # Initialize center frequencies on Mel scale from 150 Hz to 19 kHz
        mel_lo = 2595.0 * np.log10(1.0 + 150.0 / 700.0)
        mel_hi = 2595.0 * np.log10(1.0 + 19000.0 / 700.0)
        hz = 700.0 * (10.0 ** (np.linspace(mel_lo, mel_hi, out_channels + 1) / 2595.0) - 1.0)
        self.low_hz_ = nn.Parameter(torch.from_numpy(hz[:-1].astype(np.float32)))
        self.band_hz_ = nn.Parameter(torch.from_numpy(np.diff(hz).astype(np.float32)))

        half = (kernel_size - 1) // 2
        n_lin = torch.linspace(0, half - 1, steps=half)
        window = 0.54 - 0.46 * torch.cos(2.0 * math.pi * n_lin / kernel_size)
        n = 2.0 * math.pi * torch.arange(-half, 0, dtype=torch.float32) / sr
        self.register_buffer("window_", window, persistent=False)
        self.register_buffer("n_", n[None, :], persistent=False)

    def get_filters(self) -> torch.Tensor:
        low = self.min_low_hz + torch.abs(self.low_hz_)
        high = torch.clamp(low + self.min_band_hz + torch.abs(self.band_hz_), max=self.sr / 2.0 - 100.0)
        band = (high - low)[:, None]

        f_lo = low[:, None] * self.n_
        f_hi = high[:, None] * self.n_
        band_pass_left = ((torch.sin(f_hi) - torch.sin(f_lo)) / (self.n_ / 2.0)) * self.window_[None, :]
        band_pass_center = 2.0 * band
        band_pass_right = torch.flip(band_pass_left, dims=[1])
        filters = torch.cat([band_pass_left, band_pass_center, band_pass_right], dim=1)
        filters = filters / (2.0 * band + 1e-8)
        return filters[:, None, :]

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        if self.apply_hpf:
            x = _highpass_fft_batch(x)
        x = x / torch.clamp(x.pow(2).mean(dim=-1, keepdim=True).sqrt(), min=1e-7)
        filters = self.get_filters()
        out = F.conv1d(x.unsqueeze(1), filters, stride=self.stride, padding=self.kernel_size // 2)
        return torch.log(torch.abs(out) + 1e-4)

    @torch.no_grad()
    def export_filter_ffts(self, n_fft: int = 1024) -> dict[str, list]:
        """Export learned bandpass kernels & magnitude frequency responses (0..22.05 kHz)."""
        w = self.get_filters().squeeze(1).detach().cpu().numpy()
        freqs = np.fft.rfftfreq(n_fft, d=1.0 / self.sr)
        mag = np.abs(np.fft.rfft(w, n=n_fft, axis=1))
        low = (self.min_low_hz + torch.abs(self.low_hz_)).detach().cpu().numpy()
        high = np.minimum(low + self.min_band_hz + np.abs(self.band_hz_.detach().cpu().numpy()), self.sr / 2.0 - 100.0)
        return {
            "sample_rate": self.sr,
            "n_filters": int(self.out_channels),
            "kernel_size": int(self.kernel_size),
            "freqs_hz": freqs.tolist(),
            "low_hz": low.tolist(),
            "high_hz": high.tolist(),
            "mag_response": mag.tolist(),
        }


def build_frontend(name: str) -> nn.Module:
    name = name.lower()
    if name == "stft":
        return LinearSTFTFrontend()
    if name == "mel":
        return MelFrontend()
    if name == "cqt":
        return CQTFrontend()
    if name == "sinc1d":
        return SincConv1d()
    raise ValueError(f"Unknown frontend: {name}")
