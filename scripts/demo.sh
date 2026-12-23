#!/usr/bin/env bash
# Demo script: boots Kazi Core in demo mode with Temporal, seeds the canonical
# follow-up-email workflow, and prints the curl commands that take it to the
# approval step and past it. No real API keys required.
#
# The demo's settings are in scripts/demo.settings. They apply inside the
# containers only; your .env is not changed.
#
# See: examples/workflows/follow_up_email/README.md

set -euo pipefail

# Resolve repo root (this script lives in scripts/).
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

DEMO_USER="${KAZI_DEMO_USER:-demo}"
DEMO_PASSWORD="${KAZI_DEMO_PASSWORD:-demo-password-change-me}"
DEMO_EMAIL="${KAZI_DEMO_EMAIL:-demo@example.com}"
COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.temporal.yml -f scripts/demo.compose.yml)
COMPOSE_SERVICES=(db redis postgresql temporal web celery_worker celery_beat temporal_worker)

# Color helpers — falls back to plain text if not a TTY.
if [[ -t 1 ]]; then
  CYAN=$'\033[0;36m'; GREEN=$'\033[0;32m'; YELLOW=$'\033[0;33m'; RESET=$'\033[0m'
else
  CYAN=''; GREEN=''; YELLOW=''; RESET=''
fi

step() { echo "${CYAN}==>${RESET} $*"; }
ok()   { echo "${GREEN}OK${RESET} $*"; }
warn() { echo "${YELLOW}!!${RESET} $*"; }

if ! command -v docker >/dev/null 2>&1; then
  echo "docker is required. Install Docker Desktop or your distro's docker package." >&2
  exit 1
fi

if [[ ! -f .env ]]; then
  cp .env.example .env
  ok "Made .env from .env.example. It holds no keys; add yours there later."
elif database="$(grep -E '^[[:space:]]*(export[[:space:]]+)?DATABASE_URL=' .env | tail -n 1)" \
     && [[ "$database" != *@db[:/]* ]]; then
  warn "DATABASE_URL in .env is not this stack's own database ('db')."
  warn "The demo adds a staff user with a public password, so it does not run there. Nothing was started."
  exit 1
fi

step "Booting Kazi Core in demo mode (the first build takes several minutes)"
"${COMPOSE[@]}" up --build -d "${COMPOSE_SERVICES[@]}"
ok "Stack started."

step "Waiting for the web service to be reachable on http://localhost:8000"
for i in {1..90}; do
  if curl --silent --fail --max-time 2 http://localhost:8000/health/ >/dev/null 2>&1 \
     || curl --silent --fail --max-time 2 http://localhost:8000/ >/dev/null 2>&1; then
    ok "Web service is up."
    break
  fi
  if [[ $i -eq 90 ]]; then
    warn "Web service did not respond in 3 minutes. Check 'docker compose logs web' and retry."
    exit 1
  fi
  sleep 2
done

step "Ensuring demo user '${DEMO_USER}' exists"
"${COMPOSE[@]}" exec -T -e DEMO_USER="$DEMO_USER" -e DEMO_PASSWORD="$DEMO_PASSWORD" -e DEMO_EMAIL="$DEMO_EMAIL" \
  web python Backend/manage.py shell <<'PY'
import os
from django.contrib.auth import get_user_model
User = get_user_model()
username = os.environ["DEMO_USER"]
user, created = User.objects.get_or_create(
    username=username,
    defaults={"email": os.environ["DEMO_EMAIL"]},
)
user.set_password(os.environ["DEMO_PASSWORD"])
user.is_staff = True
user.save()
print(f"{'created' if created else 'updated'} user {username}")
PY
MADE="$("${COMPOSE[@]}" exec -T web python Backend/manage.py drf_create_token "$DEMO_USER" 2>&1)" || true
TOKEN="$(sed -n 's/^Generated token \([0-9a-f]*\) for user.*/\1/p' <<<"$MADE")"
if [[ -z "$TOKEN" ]]; then
  warn "Could not make a login token for the demo user:"
  echo "$MADE"
  exit 1
fi
ok "Demo user ready."

step "Seeding the canonical follow-up-email workflow"
SEEDED="$("${COMPOSE[@]}" exec -T web python Backend/manage.py seed_demo_workflow --user "$DEMO_USER" 2>&1)" || true
WORKFLOW_ID="$(sed -n 's/.*demo workflow id=\([0-9]*\).*/\1/p' <<<"$SEEDED")"
if [[ -z "$WORKFLOW_ID" ]]; then
  warn "The demo workflow was not seeded:"
  echo "$SEEDED"
  exit 1
fi
ok "Workflow ${WORKFLOW_ID} seeded."

step "Waiting for the Temporal worker"
for i in {1..60}; do
  if "${COMPOSE[@]}" exec -T temporal_worker python - >/dev/null 2>&1 <<'PY'
import asyncio

from temporalio.api.enums.v1 import TaskQueueType
from temporalio.api.taskqueue.v1 import TaskQueue
from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest
from temporalio.client import Client


async def polling():
    client = await Client.connect("temporal:7233")
    seen = await client.workflow_service.describe_task_queue(DescribeTaskQueueRequest(
        namespace="default",
        task_queue=TaskQueue(name="user-workflows"),
        task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW,
    ))
    return bool(seen.pollers)

raise SystemExit(0 if asyncio.run(polling()) else 1)
PY
  then
    ok "Workflows can run."
    break
  fi
  if [[ $i -eq 60 ]]; then
    warn "The Temporal worker is not ready. Check the logs of 'temporal' and 'temporal_worker'."
    exit 1
  fi
  sleep 2
done

cat <<EOF

${GREEN}===============================================================${RESET}
  Demo stack is up and the workflow is seeded.
${GREEN}===============================================================${RESET}

  Demo user:     ${DEMO_USER}
  Demo password: ${DEMO_PASSWORD}
  Web URL:       http://localhost:8000/
  Workflow API:  http://localhost:8000/api/workflows/

Next, drive the human-gated loop. The commands log in as the demo user.

  ${CYAN}1. Start a run${RESET}. The answer holds its execution_id:
     curl -X POST http://localhost:8000/api/workflows/${WORKFLOW_ID}/run/ \\
       -H "Authorization: Token ${TOKEN}" -H "Content-Type: application/json" \\
       -d '{"trigger_data": {}}'

  ${CYAN}2. Look at it${RESET}. It is "waiting" on 'send_follow_up':
     curl http://localhost:8000/api/workflows/executions/<execution_id>/ \\
       -H "Authorization: Token ${TOKEN}"

  ${CYAN}3. Approve${RESET}, then look again. It is "completed":
     curl -X POST http://localhost:8000/api/workflows/executions/<execution_id>/approve/ \\
       -H "Authorization: Token ${TOKEN}" -H "Content-Type: application/json" \\
       -d '{"comment": "ok send it"}'

  ${CYAN}4. Try to run it again${RESET}. It is refused, because 'send_follow_up' would send twice.
     With "force": true added it starts, and asks for approval again:
     curl -X POST http://localhost:8000/api/workflows/executions/<execution_id>/rerun/ \\
       -H "Authorization: Token ${TOKEN}" -H "Content-Type: application/json" \\
       -d '{"from_step": "draft_follow_up"}'

  ${CYAN}Stop the demo${RESET}:
     ${COMPOSE[*]} down

Full walkthrough: examples/workflows/follow_up_email/README.md
Production warning: demo mode must NEVER be used in production.
EOF
