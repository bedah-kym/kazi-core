#!/usr/bin/env bash
# F-01 harness, end to end: throwaway SQLite DB -> migrate -> seed -> dev server
# -> node run.js (args passed through, e.g. --check, --update, --strict).
# Run from the repo root in a Python 3.11/3.12 env with requirements.lock
# installed and Playwright available to node (npm --prefix e2e ci, or set
# HARNESS_PLAYWRIGHT to a playwright module path).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PORT="${HARNESS_PORT:-8765}"
WORK="$(mktemp -d)"
SERVER_PID=""
cleanup() {
    if [ -n "$SERVER_PID" ]; then kill "$SERVER_PID" 2>/dev/null || true; fi
    rm -rf "$WORK"
}
trap cleanup EXIT

export DATABASE_URL="sqlite:///$WORK/harness.sqlite3"
export DJANGO_SECRET_KEY="${DJANGO_SECRET_KEY:-ci-test-key-not-for-prod}"
export DJANGO_DEBUG=true
export DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1
export ENCRYPTION_KEY="${ENCRYPTION_KEY:-I2m1pOTNatH-LkRdlnWXZXqZ9-8oQRm-JCwpwshx6dc=}"
export KAZI_DEV_INMEMORY=1
export HARNESS_SEED_OUT="$WORK/seed.json"

cd "$ROOT"
python Backend/manage.py migrate --noinput -v0
python Backend/manage.py shell < e2e/harness/seed.py
python Backend/manage.py runserver "127.0.0.1:$PORT" --noreload > "$WORK/server.log" 2>&1 &
SERVER_PID=$!

for _ in $(seq 1 60); do
    if curl -fsS -o /dev/null "http://127.0.0.1:$PORT/accounts/login/"; then break; fi
    if ! kill -0 "$SERVER_PID" 2>/dev/null; then cat "$WORK/server.log"; exit 1; fi
    sleep 1
done

node e2e/harness/run.js --base-url "http://127.0.0.1:$PORT" --seed "$HARNESS_SEED_OUT" "$@"
