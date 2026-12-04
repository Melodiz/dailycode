#!/bin/bash
# VM 1: Family 3 (Frozen WavLM & BEATs) + Family 2 (DL from Scratch: 1D Raw, 1D Sinc, 2D STFT)
set -euo pipefail
cd /content/work

COMMON="--pretrain /content/data/pretrain_v1 --target /content/data/target_m2_air_v1 --episodes /content/data/episodes_v1.json --noise-dir /content/data/noise_bank_v1 --wordlists /content/work/tools/recorder/wordlists.js --cache-dir /content/cache --out-dir /content/work/outputs"

echo "=== [VM1] 1/3 Frozen WavLM ==="
python3 -u src/train/train_scratch.py --mode ssl_wavlm $COMMON

echo "=== [VM1] 2/3 Frozen BEATs ==="
python3 -u src/train/train_scratch.py --mode ssl_beats $COMMON

echo "=== [VM1] 3/3 DL from Scratch (cnn1d_raw, cnn1d_sinc, cnn2d_stft) ==="
python3 -u src/train/train_scratch.py --mode scratch $COMMON --scratch-draws-m2 10 --scratch-draws-lodo 5

echo "=== [VM1] ALL DONE ==="
