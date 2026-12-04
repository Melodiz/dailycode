"""Train Family 4 (Within-Device Metric Encoder), Naive CE control, Frontend/Aug ablations & LODO.

Atomic checkpoints (`*.tmp -> os.replace`) + resume support + automatic end-of-run evaluation.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn as nn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from models.augment import AntiLeakageWaveformAugment, SpecAugment2D
from models.encoders import (
    NaiveCrossDeviceCEHead,
    WithinDeviceArcFaceHead,
    WithinDeviceProtoNetLoss,
    WithinDeviceSupConLoss,
    build_encoder,
    count_parameters,
)
from train.data_loader import PretrainMemoryStore
from train.eval_target import evaluate_encoder_full_suite, evaluate_encoder_on_lodo_device


def atomic_torch_save(obj: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    torch.save(obj, tmp)
    os.replace(tmp, path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-name", type=str, required=True)
    parser.add_argument("--pretrain", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--episodes", type=Path, required=True)
    parser.add_argument("--noise-dir", type=Path, default=None)
    parser.add_argument("--wordlists", type=Path, default=Path("tools/recorder/wordlists.js"))
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--objective", type=str, default="supcon", choices=["supcon", "arcface", "protonet", "naive_ce"])
    parser.add_argument("--frontend", type=str, default="stft", choices=["stft", "mel", "cqt", "sinc1d", "raw1d"])
    parser.add_argument("--emb-dim", type=int, default=256)
    parser.add_argument("--steps", type=int, default=4500)
    parser.add_argument("--devices-per-batch", type=int, default=4)
    parser.add_argument("--keys-per-device", type=int, default=16)
    parser.add_argument("--shots-per-key", type=int, default=4)
    parser.add_argument("--lr", type=float, default=1.5e-3)
    parser.add_argument("--weight-decay", type=float, default=1e-4)
    parser.add_argument("--seed", type=int, default=3025)
    parser.add_argument("--no-anti-leakage", action="store_true")
    parser.add_argument("--exclude-device", type=str, default=None, help="Held-out LODO device_id to exclude from pretrain")
    parser.add_argument("--eval-lodo-only", action="store_true")
    parser.add_argument("--skip-snr", action="store_true")
    parser.add_argument("--skip-monkeytype", action="store_true")
    parser.add_argument("--skip-diagnostics", action="store_true")
    parser.add_argument("--lora-draws", type=int, default=10)
    parser.add_argument("--save-every", type=int, default=1500)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    t_start = time.time()
    torch.manual_seed(args.seed)
    np.random.seed(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    torch.backends.cudnn.benchmark = True

    exclude_list = [args.exclude_device] if args.exclude_device else []
    print(
        f"[{args.run_name}] Loading pretrain_v1 onto {device} (exclude={exclude_list}, obj={args.objective}, front={args.frontend}, anti_leak={not args.no_anti_leakage})...",
        flush=True,
    )
    store = PretrainMemoryStore(
        args.pretrain,
        exclude_devices=exclude_list,
        noise_dir=args.noise_dir,
        device_for_tensors=device if device.type == "cuda" else None,
    )
    print(
        f"[{args.run_name}] Loaded {store.n_samples} samples, {store.n_devices} devices, {store.n_keys} keys, "
        f"noise_bank={0 if store.noise_bank is None else len(store.noise_bank)}",
        flush=True,
    )

    spec_aug = SpecAugment2D(freq_mask=14, time_mask=6, p=0.4) if (args.frontend in ("stft", "mel", "cqt") and not args.no_anti_leakage) else None
    encoder = build_encoder(frontend=args.frontend, emb_dim=args.emb_dim, spec_aug=spec_aug).to(device)
    aug = AntiLeakageWaveformAugment(
        noise_bank=store.noise_bank,
        anti_leakage=not args.no_anti_leakage,
    ).to(device)

    extra_modules: list[nn.Module] = []
    if args.objective == "supcon":
        criterion: nn.Module = WithinDeviceSupConLoss(temperature=0.07).to(device)
    elif args.objective == "protonet":
        criterion = WithinDeviceProtoNetLoss(scale=18.0).to(device)
    elif args.objective == "arcface":
        criterion = WithinDeviceArcFaceHead(args.emb_dim, store.n_devices, store.n_keys, scale=24.0, margin=0.25).to(device)
        extra_modules.append(criterion)
    elif args.objective == "naive_ce":
        criterion = NaiveCrossDeviceCEHead(args.emb_dim, store.n_keys, scale=20.0, label_smoothing=0.05).to(device)
        extra_modules.append(criterion)
    else:
        raise ValueError(args.objective)

    all_params = list(encoder.parameters()) + [p for m in extra_modules for p in m.parameters()]
    optimizer = torch.optim.AdamW(all_params, lr=args.lr, weight_decay=args.weight_decay)

    warmup_steps = min(300, max(50, args.steps // 15))

    def lr_lambda(step: int) -> float:
        if step < warmup_steps:
            return float(step + 1) / float(warmup_steps)
        prog = float(step - warmup_steps) / float(max(1, args.steps - warmup_steps))
        return 0.02 + 0.98 * 0.5 * (1.0 + float(np.cos(np.pi * prog)))

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, lr_lambda=lr_lambda)

    run_dir = args.out_dir / args.run_name
    run_dir.mkdir(parents=True, exist_ok=True)
    ckpt_path = run_dir / "checkpoint.pt"

    start_step = 0
    loss_history: list[float] = []
    if args.resume and ckpt_path.exists():
        ck = torch.load(ckpt_path, map_location=device, weights_only=False)
        encoder.load_state_dict(ck["encoder"])
        if "criterion" in ck and extra_modules:
            criterion.load_state_dict(ck["criterion"])
        optimizer.load_state_dict(ck["optimizer"])
        scheduler.load_state_dict(ck["scheduler"])
        start_step = int(ck["step"])
        loss_history = list(ck.get("loss_history", []))
        print(f"[{args.run_name}] Resumed from step {start_step}", flush=True)

    device_key_mask = store.device_key_mask.to(device)
    amp_dtype = torch.bfloat16 if device.type == "cuda" and torch.cuda.is_bf16_supported() else torch.float16
    use_scaler = device.type == "cuda" and amp_dtype == torch.float16
    scaler = torch.amp.GradScaler("cuda", enabled=use_scaler)

    rng = np.random.default_rng(args.seed + start_step)
    # Use 6 shots/key for ProtoNet (3 support + 3 query per key)
    shots = max(6, args.shots_per_key) if args.objective == "protonet" else args.shots_per_key

    t_train = time.time()
    running_loss = 0.0
    log_every = 250

    for step in range(start_step + 1, args.steps + 1):
        encoder.train()
        aug.train()
        if args.objective == "naive_ce":
            wavs, keys_t, devs_t = store.sample_uniform_ce_batch(
                rng, batch_size=args.devices_per_batch * args.keys_per_device * shots
            )
        else:
            wavs, keys_t, devs_t = store.sample_within_device_batch(
                rng,
                devices_per_batch=args.devices_per_batch,
                keys_per_device=args.keys_per_device,
                shots_per_key=shots,
            )

        if wavs.device != device:
            wavs = wavs.to(device, non_blocking=True)
            keys_t = keys_t.to(device, non_blocking=True)
            devs_t = devs_t.to(device, non_blocking=True)

        wavs_aug = aug(wavs)
        optimizer.zero_grad(set_to_none=True)
        with torch.amp.autocast(device_type=device.type, dtype=amp_dtype, enabled=(device.type == "cuda")):
            emb = encoder(wavs_aug)
            if args.objective == "arcface":
                loss = criterion(emb, keys_t, devs_t, device_key_mask=device_key_mask)
            elif args.objective == "naive_ce":
                loss = criterion(emb, keys_t)
            else:
                loss = criterion(emb, keys_t, devs_t)

        if use_scaler:
            scaler.scale(loss).backward()
            scaler.unscale_(optimizer)
            torch.nn.utils.clip_grad_norm_(all_params, 2.0)
            scaler.step(optimizer)
            scaler.update()
        else:
            loss.backward()
            torch.nn.utils.clip_grad_norm_(all_params, 2.0)
            optimizer.step()
        scheduler.step()

        lv = float(loss.detach().item())
        running_loss += lv

        if step % log_every == 0 or step == args.steps:
            avg_l = running_loss / (log_every if step % log_every == 0 else (step % log_every))
            loss_history.append(round(avg_l, 5))
            elapsed = time.time() - t_train
            sps = (step - start_step) / max(elapsed, 1e-6)
            print(
                f"[{args.run_name}] step {step}/{args.steps} | loss={avg_l:.4f} | lr={scheduler.get_last_lr()[0]:.2e} | {sps:.1f} step/s",
                flush=True,
            )
            running_loss = 0.0

        if step % args.save_every == 0 or step == args.steps:
            state = {
                "run_name": args.run_name,
                "step": step,
                "objective": args.objective,
                "frontend": args.frontend,
                "emb_dim": args.emb_dim,
                "anti_leakage": not args.no_anti_leakage,
                "exclude_device": args.exclude_device,
                "encoder": encoder.state_dict(),
                "optimizer": optimizer.state_dict(),
                "scheduler": scheduler.state_dict(),
                "loss_history": loss_history,
            }
            if extra_modules:
                state["criterion"] = criterion.state_dict()
            atomic_torch_save(state, ckpt_path)

    train_sec = round(time.time() - t_train, 2)
    meta = {
        "run_name": args.run_name,
        "objective": args.objective,
        "frontend": args.frontend,
        "emb_dim": args.emb_dim,
        "anti_leakage": not args.no_anti_leakage,
        "exclude_device": args.exclude_device,
        "pretrain_samples": store.n_samples,
        "pretrain_devices": store.n_devices,
        "steps": args.steps,
        "batch_shape": f"{args.devices_per_batch}x{args.keys_per_device}x{shots}",
        "lr": args.lr,
        "seed": args.seed,
        "train_elapsed_sec": train_sec,
        "final_loss": loss_history[-1] if loss_history else None,
        "gpu_name": torch.cuda.get_device_name(0) if device.type == "cuda" else "cpu",
        "params": count_parameters(encoder),
    }

    # Export learned 1D filter FFTs if sinc1d/raw1d
    if hasattr(encoder, "export_first_layer_ffts"):
        ffts = encoder.export_first_layer_ffts()
        (run_dir / "learned_1d_filter_ffts.json").write_text(json.dumps(ffts) + "\n")

    noise_bank_path = (args.noise_dir / "skaid_noise_bank.npy") if args.noise_dir else None

    if args.exclude_device is not None:
        lodo_res = evaluate_encoder_on_lodo_device(
            encoder, meta, args.episodes, args.pretrain, args.exclude_device,
            device=device, run_lora=True, lora_draws=min(5, args.lora_draws),
        )
        (run_dir / f"lodo_{args.exclude_device}.json").write_text(json.dumps(lodo_res, indent=2) + "\n")
        print(
            f"[{args.run_name}] LODO {args.exclude_device} DONE | "
            f"k5 proto={lodo_res['results']['cosine_proto']['5']['top1']['mean']*100:.2f}% | "
            f"k20 probe={lodo_res['results']['cosine_linear_probe']['20']['top1']['mean']*100:.2f}%",
            flush=True,
        )

    if not args.eval_lodo_only:
        eval_res = evaluate_encoder_full_suite(
            encoder,
            meta,
            args.episodes,
            args.target,
            device=device,
            noise_bank_path=noise_bank_path,
            wordlists_js=args.wordlists,
            run_lora=True,
            run_snr=not args.skip_snr,
            run_monkeytype=not args.skip_monkeytype,
            run_diagnostics=not args.skip_diagnostics,
            lora_draws=args.lora_draws,
        )
        (run_dir / "eval_m2_air.json").write_text(json.dumps(eval_res, indent=2) + "\n")
        p5 = eval_res["m2_air_core36"]["cosine_proto"]["5"]["top1"]["mean"] * 100
        l20 = eval_res["m2_air_core36"]["cosine_linear_probe"]["20"]["top1"]["mean"] * 100
        lo20 = eval_res["m2_air_core36"]["lora_ft"]["20"]["top1"]["mean"] * 100
        print(
            f"[{args.run_name}] EVAL DONE ({round(time.time()-t_start,1)}s) | "
            f"m2_air k5_proto={p5:.2f}% k20_probe={l20:.2f}% k20_lora={lo20:.2f}%",
            flush=True,
        )


if __name__ == "__main__":
    main()
