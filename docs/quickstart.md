# Quick Start

The shortest path from a fresh clone to a working conversation with
**Kazi**, Kazi's built-in AI assistant. You'll end with a self-hosted stack
running in Docker and a chat room where your messages are answered by your own
LLM key.

> **In a hurry?** The [README](https://github.com/bedah-kym/kazi-core#quick-start)
> has the four-command version. This page is the full walkthrough — every step
> explained, every pitfall called out, and a troubleshooting table at the end.

## The journey

```
  git clone ──► cp .env.example .env ──► docker compose up ──► createsuperuser ──► say hi
                 (add your LLM key)       (migrate + seed       (your login)       (Kazi replies)
                                          the Kazi bot)
```

**Time to first reply:** ~5 minutes on a warm Docker cache, ~15 on a cold one.
**What you need:** git, Docker (Desktop or engine + Compose), and one LLM API key.

---

## 0. Prerequisites

Check the boxes before you start:

- [ ] Docker is installed **and the daemon is running** (`docker info` succeeds).
- [ ] Docker Compose is available (`docker compose version`).
- [ ] You have an API key for at least one LLM provider (see the tabs below).

!!! warning "Windows users, read this first"
    The shell scripts in this repo are Linux-formatted. The repo ships a
    [`.gitattributes`](https://git-scm.com/docs/gitattributes) file that forces
    `LF` line endings on checkout, so a normal `git clone` is safe. If you see
    errors like `set: Illegal option -` or `no such file or directory` when
    containers start, your files have `CRLF` endings — re-clone rather than
    hand-editing scripts.

---

## 1. Clone and configure `.env`

```bash
git clone https://github.com/bedah-kym/kazi-core.git
cd kazi-core
cp .env.example .env
```

Open `.env` in your editor. Two things matter for a first run: **your LLM key**
and the **encryption key**.

### 1a. Pick an LLM provider

Set *one* of these. `LLM_DEFAULT_PROVIDER` names the provider that answers a chat
turn; with it unset, the first one you configured wins in this order:
Anthropic → DeepSeek → Hugging Face. Adding a second key later does **not** change
which provider answers — the extra key only adds a fallback and more models for
the per-room picker.

=== "Anthropic (recommended)"

    ```ini
    ANTHROPIC_API_KEY=sk-ant-...
    LLM_DEFAULT_PROVIDER=anthropic
    ```

    Best reasoning quality.

=== "DeepSeek"

    ```ini
    DEEPSEEK_API_KEY=sk-...
    LLM_DEFAULT_PROVIDER=deepseek
    ```

    Good balance of cost and quality. OpenAI-compatible with full tool-calling.

=== "Hugging Face (free tier)"

    ```ini
    HF_API_TOKEN=hf_...
    LLM_DEFAULT_PROVIDER=huggingface
    ```

    Free tier available. Some models require router access on your HF token.

### 1b. Leave `ENCRYPTION_KEY` blank (for dev)

This key encrypts every room's message key in the database. In development it's
handled for you: the first time the app boots it generates a key and persists it
to `Backend/.encryption.key` (git-ignored), so it stays stable across restarts.

!!! danger "On Linux: one more line, before the first start"
    The containers write into your folder (this key, the static files, uploads),
    so they must run as you:

    ```bash
    echo "KAZI_RUN_AS=$(id -u):$(id -g)" >> .env
    ```

    Without it Kazi refuses to start, because the key would be lost at the next
    start and older rooms could no longer be read. `scripts/demo.sh` does this by
    itself. Docker Desktop on Windows and macOS does not need it.

    If you ran Kazi in this folder before, also take over the files its containers
    made there, the generated keys too. This leaves out what the shell sandbox
    wrote, which must stay the sandbox's own:

    ```bash
    sudo find . -path './shell_workspaces/*/*' -prune -o -exec chown -h "$(id -u):$(id -g)" {} +
    ```

    If `SHELL_EXEC_ROOT` names another folder inside this one, write that folder in
    place of `./shell_workspaces`.

    To run `docker-compose.oci.yml` from the image alone:

    - Replace all four `.:/app` lines with `./Backend/uploads:/app/Backend/uploads`.
      The web server and the workers must share the uploads, and the uploads must
      outlive the containers.
    - Leave `KAZI_RUN_AS` empty (the image's files belong to its own user), and give
      that user the uploads folder:

        ```bash
        mkdir -p Backend/uploads
        docker compose -f docker-compose.oci.yml run --rm --no-deps --user root \
          --entrypoint chown web -R django:django /app/Backend/uploads
        ```

    - Set `ENCRYPTION_KEY` and `DJANGO_SECRET_KEY` yourself: the containers no longer
      share a folder to keep generated keys in. If Kazi ran in this folder before, use
      the contents of `Backend/.encryption.key` and `.dev_secret_key`. With a new
      `ENCRYPTION_KEY`, older rooms can no longer be read.

!!! danger "Production: set it yourself"
    In production (`DJANGO_DEBUG=0`) the app starts without `ENCRYPTION_KEY`,
    but creating a user or a room **fails**, and no message can be read or
    saved. Generate a permanent key once, before the first user, and keep it:

    ```bash
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    ```

    If `ENCRYPTION_KEY` changes after rooms exist, those rooms can no longer be
    decrypted and the chat socket rejects the connection (`403`) — a room that
    never loads. Treat it like a password: keep it out of git, and never rotate
    it without a re-encryption plan.

---

## 2. Boot the stack

```bash
docker compose up --build -d
```

This one command builds the image and starts six services. The `web` service's
entrypoint waits for Postgres, then **automatically** runs migrations, seeds the
Kazi bot user, and collects static files — no manual `migrate` step.

| Service | Role | Key detail |
|---|---|---|
| `db` | Postgres 15 | Workflow definitions, executions, receipts, chat data. |
| `redis` | Redis 7 | Cache + Channels backend + Celery broker. |
| `web` | Django ASGI server | Runs the agent loop and serves the chat UI. |
| `celery_worker` | Background tasks | Notifications, deferred-run watchdog. |
| `celery_beat` | Scheduler | Watchdog ticks, retries. |
| `temporal_worker` | Durable workflows | Restarts again and again until a Temporal server runs. Harmless; see [Temporal](#optional-temporal-for-durable-workflows). |
| `voice` | Speaks Kazi's replies | Only when you turn it on; see [Voice](#optional-kazis-voice). |

### Confirm it's up

```bash
docker compose ps
```

Wait until `db` and `redis` report `healthy` and `web` shows `Up`. Then check the
web logs for the gunicorn boot line:

```bash
docker compose logs web | grep "Booting worker"
```

If you see `Booting worker with pid: …`, the server is accepting requests.
Full startup can take ~30s the first time (image build + migrations).

---

## 3. Create your login

```bash
docker compose exec web python Backend/manage.py createsuperuser
```

Follow the prompts (username, email, password).

!!! info "What just happened under the hood"
    Creating the user fires a signal that:

    1. Creates a `UserProfile` for you.
    2. Creates a **General Room**.
    3. Adds the **Kazi** bot as a participant (it already exists — step 2
       seeded it).
    4. Drops a welcome message from Kazi into the room.

    So you land in a room that's already wired for AI — no extra setup.

---

## 4. Log in and say hi

1. Open **<http://localhost:8000/accounts/login/>** and log in.
2. After login you land on the dashboard. Open your **General Room** (or visit
   **<http://localhost:8000/chatbot/redirect/>** to be taken straight to your
   first room).
3. Type a message and send it.

Because your General Room contains Kazi plus exactly one human, **every
message routes to the AI automatically** — no special prefix needed. Try one of
these to prove the loop works end-to-end:

- `hi — what can you help me with?`
- `what's the weather in Nairobi?`
- `remind me to call John tomorrow at 9am`

!!! tip "Prefix with `@Kazi` anywhere else"
    In a room with multiple humans (or one you create without Kazi), only
    messages starting with `@Kazi` trigger the AI. The General Room is the
    exception because it's a 1-human + Kazi room.

---

## Verify it actually works

- **Kazi replies** → your LLM key is good and the agent loop ran.
- **Message echoed, no reply** → see the "no AI reply" pitfall below.
- **Room never loads (spinner forever)** → see the `403` / encryption pitfall.

---

## Pitfalls and how to solve them

| Symptom | Likely cause | Fix |
|---|---|---|
| `ERROR: Couldn't find env file .env` | You skipped step 1. | `cp .env.example .env`, then `docker compose up -d` again. |
| Kazi answers that the server has no API key, or that the model provider failed | No LLM key set, or an invalid key. | Add a key to `.env`, then `docker compose restart web celery_worker`. |
| Room won't load; browser console shows a `403` on `/ws/chat/...` | `ENCRYPTION_KEY` (or `Backend/.encryption.key`) changed/lost after rooms were created. | Restore the original key, or wipe the DB volume (`docker compose down -v`) and start over. |
| On Linux, the containers stop with `Kazi cannot save its generated DJANGO_SECRET_KEY`, `Kazi cannot read or save its encryption key` or `Permission denied: '/app/Backend/staticfiles'` | They run as their own user, which may not write into your folder. | Add the `KAZI_RUN_AS` line from [step 1b](#1b-leave-encryption_key-blank-for-dev), then `docker compose up -d` again. |
| `web` container exits immediately | Postgres/Redis health check still failing. | Wait ~30s and retry; check `docker compose logs db`. |
| `set: Illegal option -` in container logs | Scripts have `CRLF` line endings. | Re-clone (`.gitattributes` fixes this on checkout). |
| "Kazi user not found" warning in logs | You created a user *before* the web container finished seeding. | Run `docker compose exec web python Backend/manage.py seed_kazi`. |
| Changed `POSTGRES_*` but can't connect | `DATABASE_URL` still points at the old creds. | Update `DATABASE_URL` in `.env` to match `POSTGRES_USER`/`POSTGRES_PASSWORD`/`POSTGRES_DB`. |

!!! success "The two most common mistakes"
    Almost every "it doesn't work" report comes down to one of two things:
    **(1)** no LLM key in `.env`, or **(2)** a changed/lost `ENCRYPTION_KEY`.
    Check those first.

---

## Local development without Docker

Prefer the host? You need Python 3.11 or 3.12. Postgres and Redis are optional
for a trial with `DJANGO_DEBUG=1`: set `KAZI_DEV_INMEMORY=1` and Kazi uses SQLite
and memory. Reminders for later are then not delivered. To run without them for
real, use the [lite profile](run-lite.md).

Kazi reads `.env` from the repo root by itself, and its values win over the ones
in your shell. `.env.example` is written for Docker: to use a Postgres and Redis on
your machine, change the hosts `db` and `redis` to `localhost`.

=== "Linux / macOS"

    ```bash
    python -m venv .venv && source .venv/bin/activate
    pip install -r requirements.lock
    python Backend/manage.py migrate
    python Backend/manage.py seed_kazi
    python Backend/manage.py runserver
    ```

=== "Windows (PowerShell)"

    ```powershell
    python -m venv .venv
    . .venv/Scripts/Activate.ps1
    pip install -r requirements.lock
    python Backend/manage.py migrate
    python Backend/manage.py seed_kazi
    python Backend/manage.py runserver
    ```

With Redis running, in two more terminals, from the `Backend/` folder:

```bash
celery -A Backend worker -l info
celery -A Backend beat -l info --scheduler django_celery_beat.schedulers:DatabaseScheduler
```

> The Docker path is recommended for first-time setup — it sidesteps the
> Postgres/Redis/credentials plumbing.

---

## Optional: Kazi's voice

OpenAI removes its speech models on 6 January 2027. Kazi can speak with
[Kokoro](https://github.com/remsky/Kokoro-FastAPI) instead: free, no key, and the
text stays on your machine. If Kazi runs from `docker-compose.yml`, add this to `.env`:

```bash
COMPOSE_PROFILES=voice
TTS_PROVIDER=openai_compatible
TTS_URL=http://voice:8880/v1/audio/speech
TTS_MODEL=kokoro
TTS_VOICE=af_heart
```

Run `docker compose up -d`, then turn on spoken replies in Settings.

- **Size:** the first start downloads 1.5 GB and needs 5 GB of disk; the service uses
  about 1.3 GB of memory.
- **Speed:** without a graphics card it is slow. On 2 cores, a 10-second reply took 19
  seconds to make and a 3-minute one almost 4 minutes. The text always comes first. Other
  background work, such as reminders, waits meanwhile unless `CELERY_CONCURRENCY` is 2 or
  more; each reply being spoken holds one. A voice note you ask for in the chat must be
  ready within 30 seconds, which is about 15 seconds of speech on 2 cores.
- **Languages:** English, Spanish, French, Hindi, Italian, Japanese, Portuguese and
  Mandarin, but not Swahili. The
  [voice list](https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md) has the
  other names for `TTS_VOICE`.
- **Turn it off:** remove the five lines, then run `docker compose --profile voice rm -sf voice`
  and `docker compose up -d`.

**Any other install** (without Docker, or `docker-compose.oci.yml`) has no `voice` service.
Without Docker for Kazi itself, start only the voice in a container:

```bash
docker run -d --name kazi-voice --restart unless-stopped -p 127.0.0.1:8880:8880 ghcr.io/remsky/kokoro-fastapi-cpu:v0.10.0@sha256:f54c5960c2b9387f6349080a9944f8bc7e8cdb98a4ef9238cb0b0f9ff9795f44
```

Then leave out `COMPOSE_PROFILES`, set `TTS_URL=http://localhost:8880/v1/audio/speech` and
restart Kazi. With `docker-compose.oci.yml`, point `TTS_URL` at a voice server its containers
can reach.

---

## Optional: Temporal for durable workflows

Without a Temporal server, a workflow you ask for in the chat runs at once when no
step needs approval. One that needs approval is only queued, and schedules and
webhooks do not start. For those, set these in `.env`:

```bash
TEMPORAL_DISABLED=0
TEMPORAL_HOST=temporal:7233
```

Then start the stack together with the Temporal server:

```bash
docker compose -f docker-compose.yml -f docker-compose.temporal.yml up -d
```

Workflows then pause for approval and survive restarts. See
[Operate a Workflow](operate-a-workflow.md) for what that unlocks.

---

## Next steps

- [Add a connector](add-a-connector.md) — teach Kazi a new skill in one file
- [Add a workflow](add-a-workflow.md) — sequence tools with approval gates
- [Configuration](configuration.md) — every environment variable, grouped
- [Architecture](architecture.md) — how a message flows through the engine
