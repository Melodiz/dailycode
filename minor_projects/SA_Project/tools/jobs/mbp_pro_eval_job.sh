#!/bin/bash
# Thin Colab job: pre-flight smoke check first, then full compact MBP Pro evaluation suite.
set -euo pipefail
cd /content/work

COMMON="--mbp-dir /content/data/target_mbp_pro_v1 --m2-dir /content/data/target_m2_air_v1 --ckpt-dir /content/data/checkpoints --wordlists /content/work/tools/recorder/wordlists.js --cache-dir /content/cache --seed 3025"

echo "=== [MBP_PRO] 1/2 Mandatory Smoke Gate ==="
python3 -u src/eval/eval_mbp_pro.py $COMMON \
  --out-results /content/work/outputs/mbp_pro_results_smoke.json \
  --out-psd /content/work/outputs/mbp_pro_psd_smoke.json \
  --smoke
rm -f /content/work/outputs/mbp_pro_results_smoke.json /content/work/outputs/mbp_pro_psd_smoke.json
echo "SMOKE_PASS"

echo "=== [MBP_PRO] 2/2 Full Compact MBP Pro Evaluation ==="
python3 -u src/eval/eval_mbp_pro.py $COMMON \
  --out-results /content/work/outputs/mbp_pro_results.json \
  --out-psd /content/work/outputs/mbp_pro_psd_surface.json
echo "FULL_EVAL_PASS"
