#!/usr/bin/env bash
# F-01 harness, end to end: throwaway SQLite DB -> migrate -> seed -> dev server
# -> node run.js (args passed through, e.g. --check, --update, --strict).
# HARNESS_STEPS picks the checks to run, e.g. HARNESS_STEPS="theme contrast".
# Run from a checkout with no repo-root env file (settings load it with
# override=True, which would point migrate and the seed at a real database),
# in a Python 3.11/3.12 env with requirements.lock installed and Playwright
# available to node (npm install --no-save --prefix e2e playwright@1.63.0,
# or set HARNESS_PLAYWRIGHT to a playwright module path). The server log is
# kept as out/server.log.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PORT="${HARNESS_PORT:-8765}"
OUT_LOG="$ROOT/e2e/harness/out/server.log"
STEPS="${HARNESS_STEPS:-scroll theme look rooms run contrast}"
for step in $STEPS; do
    case $step in
        scroll | theme | look | rooms | run | contrast) ;;
        *) echo "run.sh: no such check: $step" >&2; exit 2 ;;
    esac
done
case " $STEPS " in
    *" run "*) ;;
    *) if [ $# -gt 0 ]; then echo "run.sh: $* is for the run check, which HARNESS_STEPS leaves out" >&2; exit 2; fi ;;
esac

if [ -e "$ROOT/.env" ]; then
    echo "run.sh refuses to run: $ROOT/.env exists and would override the throwaway database." >&2
    echo "Run the harness from a clean checkout (or a worktree) without an env file." >&2
    exit 2
fi
if curl -fsS --max-time 2 -o /dev/null "http://127.0.0.1:$PORT/" 2>/dev/null; then
    echo "run.sh: something is already listening on port $PORT; set HARNESS_PORT." >&2
    exit 2
fi

WORK="$(mktemp -d)"
SERVER_PID=""
cleanup() {
    if [ -n "$SERVER_PID" ]; then kill "$SERVER_PID" 2>/dev/null || true; fi
    mkdir -p "$(dirname "$OUT_LOG")"
    cp "$WORK/server.log" "$OUT_LOG" 2>/dev/null || true
    rm -rf "$WORK"
}
trap cleanup EXIT

export HARNESS_DB_DIR="$WORK"
export DATABASE_URL="sqlite:///$WORK/harness.sqlite3"
export DJANGO_SECRET_KEY="${DJANGO_SECRET_KEY:-ci-test-key-not-for-prod}"
export DJANGO_DEBUG=true
export DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1
export ENCRYPTION_KEY="${ENCRYPTION_KEY:-I2m1pOTNatH-LkRdlnWXZXqZ9-8oQRm-JCwpwshx6dc=}"
export KAZI_DEV_INMEMORY=1
export PAYMENTS_ENABLED=true  # off by default; the wallet pages stay measured
export PRESENCE_BEAT_SECONDS=5  # a sign-out shows on the next beat

cd "$ROOT"
python Backend/manage.py migrate --noinput -v0
python Backend/manage.py shell < e2e/harness/seed.py
python Backend/manage.py runserver "127.0.0.1:$PORT" --noreload > "$WORK/server.log" 2>&1 &
SERVER_PID=$!

ready=""
deadline=$((SECONDS + 60))
while [ "$SECONDS" -lt "$deadline" ]; do
    if ! kill -0 "$SERVER_PID" 2>/dev/null; then cat "$WORK/server.log" >&2; exit 1; fi
    if curl -fsS --max-time 2 -o /dev/null "http://127.0.0.1:$PORT/accounts/login/"; then ready=1; break; fi
    sleep 1
done
if [ -z "$ready" ]; then
    echo "run.sh: the server did not answer on port $PORT within 60 s" >&2
    tail -50 "$WORK/server.log" >&2
    exit 1
fi

for step in $STEPS; do
    # Last by default: these rows would change what the steps before it measure.
    if [ "$step" = contrast ]; then python Backend/manage.py shell < e2e/harness/seed_pages.py; fi
    if [ "$step" = run ]; then
        node e2e/harness/run.js --base-url "http://127.0.0.1:$PORT" --seed "$WORK/seed.json" "$@"
    else
        node "e2e/harness/$step.js" --base-url "http://127.0.0.1:$PORT" --seed "$WORK/seed.json"
    fi
done
