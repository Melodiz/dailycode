#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
PORT="${1:-8050}"
NO_OPEN="${DEMO_NO_OPEN:-0}"

# Prefer python3 with torch + fastapi installed
PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! "${PYTHON_BIN}" -c "import torch, fastapi, uvicorn, websockets" >/dev/null 2>&1; then
  if [ -x "/opt/homebrew/anaconda3/bin/python3" ]; then
    PYTHON_BIN="/opt/homebrew/anaconda3/bin/python3"
  fi
fi

URL="http://127.0.0.1:${PORT}/"
echo "Starting AIE 3005 Acoustic Keystroke Cockpit at ${URL}"
echo "Python: ${PYTHON_BIN} (Ctrl+C to stop)"

if [ "${NO_OPEN}" != "1" ] && command -v open >/dev/null 2>&1; then
  (sleep 1.8 && open "${URL}") &
fi

cd "${ROOT_DIR}"
exec "${PYTHON_BIN}" -m uvicorn server:app --app-dir "${SCRIPT_DIR}" --host 127.0.0.1 --port "${PORT}" --log-level warning
