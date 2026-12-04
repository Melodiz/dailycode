# SA_Project — Keyboard Acoustic Signal Analysis

Final project for **AIE 3005: Signal Analysis and Representation** (CUHK-Shenzhen, Fall 2026).

## Overview

This repository contains the data processing, representation learning, evaluation, recording, and live demo code for **keyboard acoustic signal representation** and **audio-to-keystroke classification**.

The core method learns a device-agnostic keystroke representation via **within-device metric learning** (`SupCon`, `ArcFace`, `ProtoNet`) over multiple public keyboard datasets (`44.1 kHz`), and benchmarks rapid few-shot adaptation (`k ∈ {1, 3, 5, 10, 20}` shots/key) on unseen hardware (**MacBook Air M2**, **MacBook Pro**, and **Leave-One-Device-Out** mechanical/laptop/desktop keyboards) against Classic DSP, deep learning from scratch, and frozen general-audio SSL backbones (`BEATs`, `WavLM`).

### Headline Verified Results

- **Session-disjoint LODO (zero-train `SupCon` prototypes):** `79.71%` on unseen Laptop and `92.54%` on unseen Desktop at `k = 5` (`69.9%` / `86.1%` at **1-shot**).
- **Unseen MacBook Air M2 (built-in mic):** `SupCon Mel-128 + LoRA` reaches `56.03%` (`k = 20`) / `67.90%` (full support), and `39.70%` in real taxi noise (`pilot_taxi`).
- **Continuous typing (Monkeytype decoding):** `SupCon CQT-120 + LoRA` recovers `90.0%` of words (`10.0%` WER / `3.4%` CER); the live multi-session `SupCon CQT-120 Full-FT` demo model reaches `75.3%` Top-1 (`9.29%` WER / `3.51%` CER across 20 held-out prompts).
- **MacBook Pro 2-surface replication (`table` ↔ `pillow`):** `73.07%` (`CQT LoRA`) / `76.16%` (`Scratch STFT`) same-surface accuracy across `5,986` keystrokes, plus `2×2` surface-shift PSD analysis and `Air → Pro` zero-shot control.

## Repository Structure

| Path | Description |
| --- | --- |
| `src/data/` | Dataset auditing, canonical `44.1 kHz` window builders ([build_pretrain.py](src/data/build_pretrain.py), [build_target_m2_air.py](src/data/build_target_m2_air.py), [build_target_mbp_pro.py](src/data/build_target_mbp_pro.py)), clock-sync/padding audits, and validation gates ([validate_pretrain.py](src/data/validate_pretrain.py)). |
| `src/models/` | Signal frontends ([frontends.py](src/models/frontends.py): `STFT`, `Mel`, `CQT`, `Sinc1D`, `Raw1D`), anti-leakage GPU augmentations ([augment.py](src/models/augment.py)), 2D/1D SE-ResNet encoders with LoRA and metric objectives ([encoders.py](src/models/encoders.py)), and frozen SSL extractors ([ssl_extract.py](src/models/ssl_extract.py): `WavLM`, `BEATs`). |
| `src/train/` | Data loaders ([data_loader.py](src/train/data_loader.py)), metric pretraining ([train_metric.py](src/train/train_metric.py)), scratch & SSL baselines ([train_scratch.py](src/train/train_scratch.py)), target few-shot/LoRA evaluation ([eval_target.py](src/train/eval_target.py)), and smoke gate ([smoke.py](src/train/smoke.py)). |
| `src/eval/` | Deterministic episode generation ([build_episodes.py](src/eval/build_episodes.py)), metrics ([metrics.py](src/eval/metrics.py)), classic DSP baselines ([dsp_baselines.py](src/eval/dsp_baselines.py)), language-model beam decoding ([monkeytype_decode.py](src/eval/monkeytype_decode.py)), matched Wiener check ([matched_wiener_check.py](src/eval/matched_wiener_check.py)), MBP Pro evaluation ([eval_mbp_pro.py](src/eval/eval_mbp_pro.py)), and results summarization ([summarize_phase4.py](src/eval/summarize_phase4.py)). |
| `src/audit_*.py` | Pilot recording ([audit_pilot.py](src/audit_pilot.py)), room-tone leakage ([audit_leakage.py](src/audit_leakage.py)), and DSP keystroke baseline ([audit_keystroke_baselines.py](src/audit_keystroke_baselines.py)) audits. |
| `src/viz/` | Publication figure plotting from evaluation JSON summaries ([plot_phase4.py](src/viz/plot_phase4.py)). |
| `tools/recorder/` | Zero-dependency browser audio & keystroke recorder for collecting sample-aligned `support` / `query` / `monkeytype` sessions ([README](tools/recorder/README.md)). |
| `tools/demo/` | Offline live acoustic keystroke cockpit (FastAPI + WebSocket + Apple Silicon MPS `SupCon CQT-120` inference, live DAgger room calibration, 27-key activation heatmap, and `IncrementalTSNE` visualization) ([README](tools/demo/README.md)). |
| `tools/jobs/` | End-to-end training and evaluation job scripts (`vm1_baselines_ssl.sh`, `vm2_metric_lodo.sh`, `vm3_ablations_robustness.sh`, `mbp_pro_eval_job.sh`). |

## Quick Usage

> Raw audio recordings, processed `.npz`/`.parquet` datasets (`datasets/`), and trained model checkpoints (`checkpoints/`) are excluded from Git.

- **Browser recorder (data collection):**
  ```bash
  ./tools/recorder/run.sh --suite m2_air
  ```
- **Live acoustic cockpit demo** (requires local `datasets/` and `checkpoints/`):
  ```bash
  ./tools/demo/run.sh
  ```
- **Metric pretraining & evaluation:** see the CLI invocations in `tools/jobs/`.
