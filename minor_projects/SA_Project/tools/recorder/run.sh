#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="8000"
SUITE="0"
DEVICE=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --suite)
      SUITE="1"
      shift
      if [ "$#" -gt 0 ] && [[ "$1" != --* ]] && [[ ! "$1" =~ ^[0-9]+$ ]]; then
        DEVICE="$1"
        shift
      fi
      ;;
    --device)
      DEVICE="${2:-}"
      shift 2
      ;;
    [0-9]*)
      PORT="$1"
      shift
      ;;
    *)
      shift
      ;;
  esac
done

URL="http://localhost:${PORT}/"
if [ "$SUITE" = "1" ]; then
  URL="${URL}?suite=1"
  if [ -n "$DEVICE" ]; then
    URL="${URL}&device=${DEVICE}"
  fi
elif [ -n "$DEVICE" ]; then
  URL="${URL}?device=${DEVICE}"
fi

echo "Serving recorder at ${URL} (Ctrl+C to stop)"

if command -v open >/dev/null 2>&1; then
  (sleep 0.5 && open "${URL}") &
fi

exec python3 -m http.server "${PORT}" --bind 127.0.0.1 --directory "${SCRIPT_DIR}"
