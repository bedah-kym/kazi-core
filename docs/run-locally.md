# Run Locally

The first developer flow. From a clean clone to **a paused workflow
waiting on operator approval**, no real API keys. On a small machine without
Docker, Redis or Postgres, use the [lite profile](run-lite.md) instead.

## Prerequisites

- Docker (Desktop or your distro's `docker` package).
- Python 3.11 or 3.12 if you want to run tests outside the container.
- ~2GB free disk for the Postgres + Redis + web image.

That's it. Anthropic / Gmail / Calendly / WhatsApp credentials are
**not** required for local development; they are only needed when you
swap demo connectors for real ones.

## In GitHub Codespaces

On the repo page, **Code → Codespaces → Create codespace on main**. The
`.devcontainer/` config installs `requirements.lock`, the CI dev tools and
scikit-learn, adds Docker and an SSH server (so `gh codespace ssh` works),
and runs `manage.py check`. Skip the clone step
below and run the rest in the codespace terminal. Put API keys in Codespaces
secrets (GitHub **Settings → Codespaces → Secrets**), never in the repo.

## The demo path

```bash
git clone https://github.com/bedah-kym/kazi-core.git
cd kazi-core

# The single-command demo driver. The first run builds the image.
bash scripts/demo.sh
```

`scripts/demo.sh` makes a `.env` when there is none, boots the stack in demo
mode with a Temporal server, runs migrations, ensures a demo user exists, seeds
the canonical demo workflow, and prints the curl commands to drive it through
the **human-gated runtime loop** (start → pause for approval → approve →
complete → replay-safety check). The commands already hold the demo user's login
token and the workflow's id.

When it has printed them, you're done with the boot. The full walkthrough lives
at [`examples/workflows/follow_up_email/README.md`](https://github.com/bedah-kym/kazi-core/blob/main/examples/workflows/follow_up_email/README.md).

> **On Windows:** run `bash scripts/demo.sh` from Git Bash or WSL, or skip the
> script and use the manual path below.

## What just happened

The stack you booted has:

| Service | What it does |
|---|---|
| `db` | Postgres 15. Hosts workflow definitions, executions, receipts. |
| `redis` | Cache + Channels backend + Celery broker. |
| `web` | The Django ASGI server. Runs the agent loop, the workflow runtime, and the operator API. |
| `celery_worker` | Background tasks (notifications, deferred-run watchdog). |
| `celery_beat` | Periodic scheduling (watchdog ticks, retries). |
| `temporal`, `postgresql` | The Temporal server and its own database. |
| `temporal_worker` | Runs the workflows. |

`KAZI_DEMO_MODE=true` (logged loudly at boot) enables the example
connector at `examples/connectors/echo/` and is the reason the demo
workflow can run with no credentials. See
[`docs/demo-mode.md`](demo-mode.md) for the full flag reference.

## Without the demo script

If you want the manual path:

```bash
cp .env.example .env
echo "KAZI_RUN_AS=$(id -u):$(id -g)" >> .env   # Linux only: run the containers as you
docker compose up --build -d db redis web celery_worker celery_beat
docker compose exec web python Backend/manage.py migrate
docker compose exec web python Backend/manage.py createsuperuser
# Then drive any chat or workflow surface manually.
```

For a non-Docker setup (Postgres + Redis on host), see
[`docs/quickstart.md`](quickstart.md).

### One command from a checkout

If the repository dependencies are installed in `.venv` and `db`/`redis` are
already running on the host, the repo-local launcher does the manual steps
above (doctor, migrations, beat schedule and the processes):

```bash
./kazi up
./kazi status
./kazi down
```

In PowerShell use `.\kazi up` (the `.\` is required); `cmd.exe` uses
`kazi.cmd up`. The launcher does not create an account, so run
`python Backend/manage.py createsuperuser` once on a fresh database before you
can log in.

For a host install, `.env.example` is Docker-oriented: it uses the hostnames
`db` and `redis` and leaves `DJANGO_SECRET_KEY` empty. Set
`DJANGO_SECRET_KEY` and use URLs reachable from the host, for example
`DATABASE_URL=postgres://kazi_user:kazi_password@localhost:5432/kazi`,
`REDIS_URL=redis://localhost:6379/0`, and the matching
`CELERY_BROKER_URL` / `CELERY_RESULT_BACKEND`.

See [The kazi command](kazi-command.md) for the process plan, logs, autostart
and the doctor checks.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `web` container exits immediately | Postgres or Redis health check is still failing — wait 30s and retry. |
| The browser cannot connect | The web server is still starting — the demo script's health-poll handles this; retry after 5s. |
| Boot banner missing in logs | `KAZI_DEMO_MODE` is not set in `.env`. Setting it in your shell does not reach the containers. |
| A run is `queued` and never starts | No Temporal server, or `TEMPORAL_DISABLED=1` in `.env`. See [the quick start](quickstart.md#optional-temporal-for-durable-workflows). |
| `seed_demo_workflow` says the user does not exist | The demo script creates the user automatically; if you ran without it, `createsuperuser` first. |
| Tests use SQLite, want real Postgres | Set `DATABASE_URL=postgres://...` in your env before `manage.py test`. |

## Next

- **Add a connector** → [`add-a-connector.md`](add-a-connector.md)
- **Add a workflow** → [`add-a-workflow.md`](add-a-workflow.md)
- **Operate a running workflow** → [`operate-a-workflow.md`](operate-a-workflow.md)
- **Deploy to production** → [`deploy-safely.md`](deploy-safely.md)
