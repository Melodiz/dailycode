#!/bin/bash
# VM 3 (A100/L4): Frontend Ablations (Mel, CQT, Sinc1D, Raw1D) + Anti-Leakage Ablation + LODO Naive-CE Controls
set -euo pipefail
cd /content/work

COMMON="--pretrain /content/data/pretrain_v1 --target /content/data/target_m2_air_v1 --episodes /content/data/episodes_v1.json --noise-dir /content/data/noise_bank_v1 --wordlists /content/work/tools/recorder/wordlists.js --out-dir /content/work/outputs --steps 4500 --resume"

echo "=== [VM3] 1/8 Frontend Ablation: Mel-128 (SupCon) ==="
python3 -u src/train/train_metric.py --run-name ablation_front_mel --objective supcon --frontend mel $COMMON --lora-draws 5

echo "=== [VM3] 2/8 Frontend Ablation: CQT-120 (SupCon) ==="
python3 -u src/train/train_metric.py --run-name ablation_front_cqt --objective supcon --frontend cqt $COMMON --lora-draws 5

echo "=== [VM3] 3/8 Frontend Ablation: Sinc1D (SupCon + 1st-layer filter FFTs) ==="
python3 -u src/train/train_metric.py --run-name ablation_front_sinc1d --objective supcon --frontend sinc1d $COMMON --lora-draws 5

echo "=== [VM3] 4/8 Frontend Ablation: Raw1D (SupCon + 1st-layer filter FFTs) ==="
python3 -u src/train/train_metric.py --run-name ablation_front_raw1d --objective supcon --frontend raw1d $COMMON --lora-draws 5

echo "=== [VM3] 5/8 Anti-Leakage Augmentation Ablation: OFF (SupCon, STFT) ==="
python3 -u src/train/train_metric.py --run-name ablation_no_antileak_stft --objective supcon --frontend stft --no-anti-leakage $COMMON --lora-draws 5

echo "=== [VM3] 6/8 LODO Naive-CE Control: kad_mech ==="
python3 -u src/train/train_metric.py --run-name lodo_naive_ce_kad_mech --objective naive_ce --frontend stft --exclude-device kad_mech --eval-lodo-only $COMMON --lora-draws 5

echo "=== [VM3] 7/8 LODO Naive-CE Control: skaid_qt_1749405175802 (Laptop) ==="
python3 -u src/train/train_metric.py --run-name lodo_naive_ce_skaid_1749405175802 --objective naive_ce --frontend stft --exclude-device skaid_qt_1749405175802 --eval-lodo-only $COMMON --lora-draws 5

echo "=== [VM3] 8/8 LODO Naive-CE Control: skaid_qt_1749404117992 (Desktop) ==="
python3 -u src/train/train_metric.py --run-name lodo_naive_ce_skaid_1749404117992 --objective naive_ce --frontend stft --exclude-device skaid_qt_1749404117992 --eval-lodo-only $COMMON --lora-draws 5

echo "=== [VM3] ALL DONE ==="
