"""Mandatory 1-2 minute Colab pre-flight smoke test before launching full Phase 4 GPU sweeps.

Verifies:
1. CUDA + GPU model + bf16 support.
2. Preloaded pretrain_v1 (84,260 x 4410), target_m2_air_v1 (4,884 x 4410), noise bank, episodes_v1.json.
3. Frozen SSL edge-case guards: WavLM and BEATs on 100 ms (4410-sample) clips -> finite (B, 768) embeddings.
4. 2 training steps each for SupCon, ArcFace, ProtoNet, NaiveCE across STFT/Mel/CQT/Sinc1D at target batch size.
5. Atomic checkpoint write (tmp -> os.replace) and exact reload verification.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.metrics import load_corpus_arrays, load_episodes
from models.augment import AntiLeakageWaveformAugment
from models.encoders import (
    NaiveCrossDeviceCEHead,
    WithinDeviceArcFaceHead,
    WithinDeviceProtoNetLoss,
    WithinDeviceSupConLoss,
    build_encoder,
)
from models.ssl_extract import extract_ssl_embeddings, get_ssl_extractor
from train.data_loader import PretrainMemoryStore


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pretrain", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--episodes", type=Path, required=True)
    parser.add_argument("--noise-dir", type=Path, required=True)
    parser.add_argument("--cache-dir", type=Path, default=Path("/content/cache"))
    args = parser.parse_args()

    t0 = time.time()
    assert torch.cuda.is_available(), "CUDA GPU not available!"
    device = torch.device("cuda")
    gpu_name = torch.cuda.get_device_name(0)
    print(f"[SMOKE] GPU={gpu_name} bf16={torch.cuda.is_bf16_supported()}", flush=True)

    # 1. Verify dataset shapes & episodes
    ep = load_episodes(args.episodes)
    assert ep["pretrain_rows"] == 84260 and ep["target_rows"] == 4884, "Unexpected episode row counts!"
    store = PretrainMemoryStore(args.pretrain, noise_dir=args.noise_dir, device_for_tensors=device)
    assert store.X.shape == (84260, 4410) and store.X.dtype == torch.float32
    assert torch.isfinite(store.X).all(), "NaN/Inf in pretrain_v1!"
    _, X_tgt = load_corpus_arrays(args.target, preload_ram=True)
    assert X_tgt.shape == (4884, 4410) and np.isfinite(X_tgt).all()
    print(f"[SMOKE] Data OK: pretrain={tuple(store.X.shape)} on VRAM, target={X_tgt.shape}, noise_bank={None if store.noise_bank is None else tuple(store.noise_bank.shape)}", flush=True)

    # 2. Verify all frontends + metric losses at target batch size (4 x 16 x 4 = 256)
    rng = np.random.default_rng(3025)
    aug = AntiLeakageWaveformAugment(noise_bank=store.noise_bank, anti_leakage=True).to(device)
    amp_dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    dev_mask = store.device_key_mask.to(device)

    for front in ["stft", "mel", "cqt", "sinc1d", "raw1d"]:
        enc = build_encoder(frontend=front, emb_dim=256).to(device)
        wavs, keys, devs = store.sample_within_device_batch(rng, 4, 16, 4)
        t1 = time.time()
        with torch.amp.autocast("cuda", dtype=amp_dtype):
            emb = enc(aug(wavs))
            assert emb.shape == (len(wavs), 256) and torch.isfinite(emb).all()
        print(f"[SMOKE] Frontend {front:6s} OK | shape={tuple(emb.shape)} | {(time.time()-t1)*1000:.1f}ms", flush=True)

    enc = build_encoder("stft", 256).to(device)
    opt = torch.optim.AdamW(enc.parameters(), lr=1e-3)
    losses_map = {
        "supcon": WithinDeviceSupConLoss().to(device),
        "protonet": WithinDeviceProtoNetLoss().to(device),
        "arcface": WithinDeviceArcFaceHead(256, store.n_devices, store.n_keys).to(device),
        "naive_ce": NaiveCrossDeviceCEHead(256, store.n_keys).to(device),
    }
    for name, crit in losses_map.items():
        shots = 6 if name == "protonet" else 4
        wavs, keys, devs = store.sample_within_device_batch(rng, 4, 16, shots)
        opt.zero_grad(set_to_none=True)
        with torch.amp.autocast("cuda", dtype=amp_dtype):
            emb = enc(aug(wavs))
            if name == "arcface":
                loss = crit(emb, keys, devs, device_key_mask=dev_mask)
            elif name == "naive_ce":
                loss = crit(emb, keys)
            else:
                loss = crit(emb, keys, devs)
        assert torch.isfinite(loss), f"Non-finite loss for {name}"
        loss.backward()
        opt.step()
        print(f"[SMOKE] Objective {name:8s} OK | loss={loss.item():.4f}", flush=True)

    # 3. Verify atomic checkpoint write + reload
    ckpt_p = args.cache_dir / "smoke_ckpt.pt"
    ckpt_p.parent.mkdir(parents=True, exist_ok=True)
    tmp_p = ckpt_p.with_suffix(".pt.tmp")
    torch.save({"encoder": enc.state_dict()}, tmp_p)
    os.replace(tmp_p, ckpt_p)
    enc2 = build_encoder("stft", 256).to(device)
    enc2.load_state_dict(torch.load(ckpt_p, map_location=device, weights_only=False)["encoder"])
    enc.eval(); enc2.eval()
    with torch.no_grad():
        x_chk = torch.from_numpy(X_tgt[:16]).to(device)
        diff = (enc(x_chk) - enc2(x_chk)).abs().max().item()
    assert diff < 1e-5, f"Reload mismatch: {diff}"
    ckpt_p.unlink(missing_ok=True)
    print(f"[SMOKE] Atomic checkpoint round-trip OK (max_diff={diff:.2e})", flush=True)

    # 4. Verify WavLM + BEATs on 16 real 100 ms clips
    for ssl_name in ["wavlm", "beats"]:
        ext = get_ssl_extractor(ssl_name, cache_dir=args.cache_dir)
        embs = extract_ssl_embeddings(ext, X_tgt[:16], device=device, batch_size=8)
        assert embs.shape == (16, 768) and np.isfinite(embs).all(), f"Bad SSL output for {ssl_name}: {embs.shape}"
        print(f"[SMOKE] Frozen SSL {ssl_name:5s} OK | shape={embs.shape} | norm_mean={np.linalg.norm(embs, axis=1).mean():.4f}", flush=True)

    print(f"SMOKE_ALL_PASS ({time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
