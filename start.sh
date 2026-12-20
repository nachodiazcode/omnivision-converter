#!/usr/bin/env bash
set -euo pipefail

# Start bgutil PO Token HTTP server in the background on loopback only (port 4416)
(
  cd /app
  export DENO_DIR=/app/.cache/deno
  exec /usr/bin/deno run \
    --allow-env \
    --allow-net \
    --allow-ffi=/app/node_modules \
    --allow-read=/app/node_modules \
    /app/src/main.ts --host 127.0.0.1 --port 4416
) &
POT_PID=$!

# Wait briefly for POT provider to become ready (non-fatal if slow)
for _ in $(seq 1 20); do
  if curl -fsS http://127.0.0.1:4416/ping >/dev/null 2>&1; then
    echo "[start.sh] bgutil POT provider ready on 127.0.0.1:4416 (pid=${POT_PID})"
    break
  fi
  sleep 0.5
done

# Start OmniVision FastAPI converter server
cd /srv/omnivision
exec /opt/venv/bin/uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers 1
