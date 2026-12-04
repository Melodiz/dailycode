"""Frozen General Audio SSL Feature Extractors (Family 3): BEATs & WavLM.

Edge-case guards:
- Resamples 44.1 kHz -> 16 kHz inside the wrapper (preserving 44.1 kHz canonical shards).
- Pads 100 ms (1,600 samples @ 16 kHz) waveforms safely:
  - WavLM: symmetric reflect-pad to 4,000 samples (250 ms) so Conv feature extractor yields >= 11 frames.
  - BEATs: pads to 400 ms (6,400 samples -> 38 Kaldi fbank frames >= 16) so 16x16 patchify never fails.
- Extracts & caches L2-normalized `(N, 768)` embeddings once per split / SNR level.
"""

from __future__ import annotations

import math
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from scipy.signal import resample_poly


def resample_44k_to_16k(X: np.ndarray) -> np.ndarray:
    """Polyphase resample (N, 4410) @ 44.1 kHz -> (N, 1600) @ 16 kHz."""
    # gcd(16000, 44100) = 100 -> up=160, down=441
    return resample_poly(X.astype(np.float32), up=160, down=441, axis=1).astype(np.float32)


class WavLMExtractor(nn.Module):
    """Frozen microsoft/wavlm-base-plus embedding extractor (768-dim)."""

    def __init__(self, model_id: str = "microsoft/wavlm-base-plus", target_len: int = 4000) -> None:
        super().__init__()
        from transformers import WavLMModel

        self.model_id = model_id
        self.target_len = target_len
        self.model = WavLMModel.from_pretrained(model_id)
        self.model.eval()
        for p in self.model.parameters():
            p.requires_grad = False
        self.emb_dim = int(self.model.config.hidden_size)

    @torch.no_grad()
    def forward_batch(self, wav_16k: torch.Tensor) -> torch.Tensor:
        # wav_16k: (B, T) at 16 kHz; zero-mean unit-var per clip like Wav2Vec2FeatureExtractor
        mean = wav_16k.mean(dim=-1, keepdim=True)
        std = torch.clamp(wav_16k.std(dim=-1, keepdim=True), min=1e-6)
        x = (wav_16k - mean) / std
        if x.shape[-1] < self.target_len:
            pad_total = self.target_len - x.shape[-1]
            left = pad_total // 2
            right = pad_total - left
            # Zero-pad symmetrically so keystroke transient sits centered without echoing itself
            x = F.pad(x, (left, right), mode="constant", value=0.0)
        out = self.model(input_values=x, output_hidden_states=True)
        # Average last 4 transformer layers (robust speech+acoustic representation) then mean-pool time
        h = torch.stack(out.hidden_states[-4:], dim=0).mean(dim=0)  # (B, T', 768)
        emb = h.mean(dim=1)
        return F.normalize(emb.float(), p=2, dim=-1)


# ---------------------------------------------------------------------------
# Official Microsoft BEATs loader (pure PyTorch, auto-fetches official repo + ckpt)
# ---------------------------------------------------------------------------

BEATS_CKPT_URLS = [
    # Official Microsoft BEATs_iter3_plus_AS2M checkpoint mirrors
    "https://huggingface.co/lpepino/beats_ckpts/resolve/main/BEATs_iter3_plus_AS2M.pt",
    "https://huggingface.co/spaces/fffiloni/BEATs-audio-classification/resolve/main/BEATs_iter3_plus_AS2M.pt",
]

BEATS_SRC_FILES = {
    "BEATs.py": "https://raw.githubusercontent.com/microsoft/unilm/master/beats/BEATs.py",
    "backbone.py": "https://raw.githubusercontent.com/microsoft/unilm/master/beats/backbone.py",
    "modules.py": "https://raw.githubusercontent.com/microsoft/unilm/master/beats/modules.py",
    "Tokenizers.py": "https://raw.githubusercontent.com/microsoft/unilm/master/beats/Tokenizers.py",
}


def ensure_beats_assets(cache_dir: Path) -> tuple[Path, Path]:
    """Download official Microsoft BEATs source files and BEATs_iter3_plus_AS2M.pt if missing."""
    src_dir = cache_dir / "beats_src"
    src_dir.mkdir(parents=True, exist_ok=True)
    for fname, url in BEATS_SRC_FILES.items():
        dst = src_dir / fname
        if not dst.exists() or dst.stat().st_size < 100:
            urllib.request.urlretrieve(url, dst)

    ckpt_path = cache_dir / "BEATs_iter3_plus_AS2M.pt"
    if not ckpt_path.exists() or ckpt_path.stat().st_size < 50_000_000:
        last_err = None
        for url in BEATS_CKPT_URLS:
            try:
                tmp = ckpt_path.with_suffix(".pt.tmp")
                urllib.request.urlretrieve(url, tmp)
                if tmp.stat().st_size > 50_000_000:
                    tmp.replace(ckpt_path)
                    break
            except Exception as e:
                last_err = e
        if not ckpt_path.exists():
            raise RuntimeError(f"Failed to download BEATs checkpoint: {last_err}")
    return src_dir, ckpt_path


class BEATsExtractor(nn.Module):
    """Frozen Microsoft BEATs_iter3_plus_AS2M embedding extractor (768-dim)."""

    def __init__(self, cache_dir: Path, target_len: int = 6400) -> None:
        super().__init__()
        import sys

        src_dir, ckpt_path = ensure_beats_assets(cache_dir)
        if str(src_dir) not in sys.path:
            sys.path.insert(0, str(src_dir))
        from BEATs import BEATs, BEATsConfig

        ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=False)
        cfg = BEATsConfig(ckpt["cfg"])
        self.model = BEATs(cfg)
        self.model.load_state_dict(ckpt["model"])
        self.model.eval()
        for p in self.model.parameters():
            p.requires_grad = False
        self.target_len = target_len  # 400 ms @ 16 kHz -> 38 Kaldi fbank frames (>= 16 for 16x16 patchify!)
        self.emb_dim = int(cfg.encoder_embed_dim)
        self.model_id = "BEATs_iter3_plus_AS2M"

    @torch.no_grad()
    def forward_batch(self, wav_16k: torch.Tensor) -> torch.Tensor:
        x = wav_16k
        # Normalize RMS cleanly before BEATs Kaldi fbank
        x = x / torch.clamp(x.pow(2).mean(dim=-1, keepdim=True).sqrt(), min=1e-6) * 0.1
        if x.shape[-1] < self.target_len:
            pad_right = self.target_len - x.shape[-1]
            # Pad on the right (keeps onset near start of 400 ms clip -> >= 2 patch columns)
            x = F.pad(x, (0, pad_right), mode="constant", value=0.0)
        padding_mask = torch.zeros(x.shape, dtype=torch.bool, device=x.device)
        reps, _ = self.model.extract_features(x, padding_mask=padding_mask)  # (B, N_patches, 768)
        emb = reps.mean(dim=1)
        return F.normalize(emb.float(), p=2, dim=-1)


@torch.no_grad()
def extract_ssl_embeddings(
    extractor: nn.Module,
    X_44k: np.ndarray,
    device: torch.device,
    batch_size: int = 128,
    use_amp: bool = True,
) -> np.ndarray:
    """Resample 44.1k -> 16k and extract batched L2-normalized embeddings (N, D) float32."""
    X_16k = resample_44k_to_16k(X_44k)
    extractor = extractor.to(device).eval()
    outs = []
    use_bf16 = device.type == "cuda" and torch.cuda.get_device_capability(device)[0] >= 8
    for i in range(0, len(X_16k), batch_size):
        xb = torch.from_numpy(X_16k[i : i + batch_size]).to(device, non_blocking=True)
        with torch.amp.autocast(device_type=device.type, dtype=torch.bfloat16, enabled=(use_amp and use_bf16)):
            eb = extractor.forward_batch(xb)
        outs.append(eb.detach().cpu().float().numpy())
    return np.concatenate(outs, axis=0).astype(np.float32)


def get_ssl_extractor(name: str, cache_dir: Path) -> nn.Module:
    name = name.lower()
    if name == "wavlm":
        return WavLMExtractor()
    if name == "beats":
        return BEATsExtractor(cache_dir=cache_dir)
    raise ValueError(f"Unknown SSL model: {name}")
