#!/bin/bash
# VM 2 (A100): Family 4 Objectives (SupCon, ArcFace, ProtoNet vs Naive Cross-Device CE) + LODO Metric Folds
set -euo pipefail
cd /content/work

COMMON="--pretrain /content/data/pretrain_v1 --target /content/data/target_m2_air_v1 --episodes /content/data/episodes_v1.json --noise-dir /content/data/noise_bank_v1 --wordlists /content/work/tools/recorder/wordlists.js --out-dir /content/work/outputs --steps 4500 --resume"

echo "=== [VM2] 1/8 Within-Device SupCon (STFT, 100% pretrain_v1) ==="
python3 -u src/train/train_metric.py --run-name metric_supcon_stft --objective supcon --frontend stft $COMMON --lora-draws 10

echo "=== [VM2] 2/8 Within-Device ArcFace (STFT, 100% pretrain_v1) ==="
python3 -u src/train/train_metric.py --run-name metric_arcface_stft --objective arcface --frontend stft $COMMON --lora-draws 10

echo "=== [VM2] 3/8 Within-Device Episodic ProtoNet (STFT, 100% pretrain_v1) ==="
python3 -u src/train/train_metric.py --run-name metric_protonet_stft --objective protonet --frontend stft $COMMON --lora-draws 10

echo "=== [VM2] 4/8 Control: Naive Cross-Device CE (STFT, 100% pretrain_v1) ==="
python3 -u src/train/train_metric.py --run-name control_naive_ce_stft --objective naive_ce --frontend stft $COMMON --lora-draws 10

echo "=== [VM2] 5/8 LODO SupCon: kad_mech ==="
python3 -u src/train/train_metric.py --run-name lodo_supcon_kad_mech --objective supcon --frontend stft --exclude-device kad_mech --eval-lodo-only $COMMON --lora-draws 5

echo "=== [VM2] 6/8 LODO SupCon: skaid_qt_1749405175802 (Laptop) ==="
python3 -u src/train/train_metric.py --run-name lodo_supcon_skaid_1749405175802 --objective supcon --frontend stft --exclude-device skaid_qt_1749405175802 --eval-lodo-only $COMMON --lora-draws 5

echo "=== [VM2] 7/8 LODO SupCon: skaid_qt_1749404117992 (Desktop) ==="
python3 -u src/train/train_metric.py --run-name lodo_supcon_skaid_1749404117992 --objective supcon --frontend stft --exclude-device skaid_qt_1749404117992 --eval-lodo-only $COMMON --lora-draws 5

echo "=== [VM2] 8/8 LODO SupCon: skaid_qt_1753275076740 (Laptop) ==="
python3 -u src/train/train_metric.py --run-name lodo_supcon_skaid_1753275076740 --objective supcon --frontend stft --exclude-device skaid_qt_1753275076740 --eval-lodo-only $COMMON --lora-draws 5

echo "=== [VM2] ALL DONE ==="
