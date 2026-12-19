# Proposal: packaging Kazi and a setup anyone can finish

**Status:** written 2026-12-11. Bedan settled all open choices the same day, in a grilling round;
section 5 lists them. The lead's gap check, approved by Bedan the same day, added steps 7a and 14–18,
widened steps 6b, 7 and 12, and opened O1–O5. Bedan's Temporal ask, the same day, added section 0
item 9, the always-on persona, choice 3, steps 19–24 and O6–O9. The reference use case (Kazi running
its own development loop), approved the same day, added its section after choice 3, steps 25–27 and
O10–O12, and became the acceptance scenario for steps 19, 20 and 24. The local-model self-hoster,
approved the same day, added section 0 item 10, a persona row, steps 28–29 and O13–O14, and corrected
O2. Committed with Bedan's OK
(tracking issue #382). The roadmap marks parts of V-13 "private until fixed" (`SECURITY.md`), so this file says what changes, not how a
weakness could be used.

**Input:**
- a friction log from bringing Kazi up three ways in a fresh codespace on 2026-12-11 (walls A1–A13,
  B1–B3, C1–C4, D). It's a maintainer note, not in the repo;
- the workarounds that run needed, kept in a private QA script (`qa-full.sh`);
- the files named in each section.

**Roadmap:** this is the plan behind **V-13** (VPS-ready packaging) and **V-14** (setup with the fewest
clicks). It builds on two plans:
- the compose infra-ports plan (merged);
- the compose CI smoke plan (draft).

Plans under `docs/plans/` named in this file are maintainer notes; not all of them are in the repo.

## 0. What the code says (corrections to the friction log)

1. **An image is already published.** `release-container.yml` pushes `ghcr.io/bedah-kym/kazi-core`
   (`vX.Y.Z` and `latest`) on every release, with cosign signatures, an SBOM and provenance.
   - It's two months stale: the last one is v0.7.0, from 2026-10-04.
   - Its `Dockerfile` (which the workflow builds) installs `requirements.txt`, not the lock, so the image isn't the set CI tests. The
     compose-smoke plan flagged this too.
   - No compose file pulls it.

   So A11 is "the image exists but nothing uses it", not "there's no image".
2. **A3's race comes from the entrypoint.** `entrypoint.sh` runs `migrate`, `seed_kazi` and
   `collectstatic` unless `SKIP_MIGRATIONS=1`. Every compose service inherits that entrypoint, so web,
   the worker, beat and the Temporal worker all migrate the empty DB at once. The fix: a one-shot
   `migrate` service, and `SKIP_MIGRATIONS=1` on every other service.
3. **`kazi doctor` already exists** (`scripts/kazi.py`, about 15 checks). It covers the host and lite
   path: Python, venv, lock, required keys, ports, migrations, beat drift, static files, shell
   token/profile, workers and the DB pool. The compose path has no doctor. Extend this one rather than
   writing a second. Its approved plan says doctor never edits `.env`, so the new tool that writes
   secrets is `setup`, and doctor stays read-only.
4. **The sidecar has a no-Django entry point**: `python -m orchestration.shell_exec`, which the lite
   launcher already uses. `qa-full.sh` started it through `manage.py run_shell_exec`, which loads
   Django settings. That's why A2 also hit the sidecar, and why the sidecar was given every app
   secret.
   - Children of the sidecar get an allow-listed env (`backends.py:79`).
   - But on the `open` profile, a command runs as the same user, in the same container, as a sidecar
     that holds those secrets.
   - A packaged sidecar should get only `SHELL_EXEC_*` values, no `.env` and no source mount.
5. **The `standard` shell profile calls `docker run`** (`backends.py:412`). A sidecar in a container
   can use `standard` only with the host's Docker socket, and access to that socket amounts to root on
   the host. Section 2 puts this choice to Bedan.
6. **B2 is narrower than it looks.** A room with exactly one person plus Kazi answers every message
   (`consumers.py:1648` and `:1703`, `turn_runner.py:1326`). `@kazi` is needed only in shared rooms. The
   superuser's signal already creates that one-person General Room, so the hint belongs in shared
   rooms.
7. **A naming trap for step 4:** the protected glob `docker-compose*.yml` doesn't match a file named
   `compose.prod.yml`. Name it `docker-compose.prod.yml`, or add the glob in the same PR.
8. **An invite flow exists, but it needs email.**
   - Platform invites: `users:send_platform_invite` (`users/views.py`). Room invites: `chatbot:invite_user`.
   - A platform invite is delivered only by `send_mail`. If sending fails, the invite is deleted and the
     admin gets a 502.
   - `settings.py` sets no email backend. So on a fresh box, the first teammate invite fails.
   - The gap is invites without email, not a missing invite flow (step 15). The failure itself is bug
     #381 (step 15a).
9. **Temporal, as the code stands.**
   - **Connection.** `get_temporal_client` (`workflows/temporal_integration.py:836`) calls
     `Client.connect(TEMPORAL_HOST, namespace=…)` only: no TLS, mTLS or API key, so Temporal Cloud
     can't be used. The Python SDK supports both (`api_key=…, tls=True`, or `TLSConfig`).
   - **Tests.** No test or CI workflow runs a real Temporal server. Nothing uses `WorkflowEnvironment`.
   - **What an in-flight run carries.** The run gets its definition, `definition_version` and capability
     manifest as start arguments (`:909`). So a later edit to the definition can't change it, which fits
     non-negotiable 8. The interpreter code, `DynamicUserWorkflow.run`, is another matter: it has no
     `workflow.patched` or Worker Versioning. Any change to its logic can break the replay of a run that
     started on the old code.
   - **Waits.** An approval wait (`:631`) has a per-step timeout from `get_approval_timeout_minutes`.
     There's no execution or run timeout, and no continue-as-new, so a weeks-long run keeps one growing
     event history.
   - **Off (`TEMPORAL_DISABLED`; lite always forces it):**
     - Workflows with no approval step run inline in the web process (`workflow_planner.py:192`). That's
       not durable: a restart mid-run loses the run.
     - Approval-gated workflows are queued as deferred and do not run until Temporal is back
       (`replay_deferred_workflows` skips while it's off).
     - Creating a scheduled trigger fails, because `create_schedule_for_trigger` needs a Temporal client,
       and the workflow's creation is rolled back.
   - **The existing `docker-compose.temporal.yml`** uses `temporalio/auto-setup:latest` and
     `temporalio/ui:latest`, unpinned, with a default database password. A `pull` upgrades the Temporal
     server silently.
   - **Temporal's own docs** say the CLI dev server "is not intended for production use". With
     `--db-filename` it keeps state across restarts; without it, runs are lost when the process dies.
     Self-hosting uses `temporalio/server` on PostgreSQL, MySQL or Cassandra. Temporal says its hosts
     shouldn't face the open internet.
10. **Local models: a route exists, under DeepSeek's name, and is unproven.**
    - **The route.** `llm_client.py:315-319` treats DeepSeek as OpenAI-compatible chat completions, at
      the full URL in `DEEPSEEK_BASE_URL` (`settings.py:691`). The model comes from `DEEPSEEK_MODEL`.
      DeepSeek also has the OpenAI-style tool-calling adapter.
    - **So** `DEEPSEEK_BASE_URL=http://<host>:11434/v1/chat/completions` plus a local model name
      should reach Ollama. The same goes for vLLM, llama.cpp's server and LM Studio, which serve the
      same path. This hasn't been run end to end.
    - **A placeholder key is needed.** A provider counts as configured only when its key is set
      (`_configured_providers`), so an empty `DEEPSEEK_API_KEY` turns the route off even though a local
      server needs no key.
    - **The room model picker** lists three fixed DeepSeek model names (`model_catalog.py`). A local
      model doesn't appear there; it's used only as the default model.
    - **Not the OpenAI route.** `OPENAI_BASE_URL` targets OpenAI's Responses API (`/v1/responses`),
      which most local servers don't serve.
    - **Docker networking.** Inside the compose stack, `localhost` is the Kazi container itself. The
      URL must use the GPU box's LAN address, or `host.docker.internal` when the model runs on the
      same host. On Linux, that needs `extra_hosts: ["host.docker.internal:host-gateway"]`.
    - **The real risk is tool calls.** Kazi's agent depends on reliable function calling
      (`run_command`, workflows). Local models vary: Ollama supports tools only for some models, and a
      weak model will chat fine but fumble tools.

## 1. Who we're building for, and their journey today

Each journey runs from a fresh box to the first answered message. Times marked *measured* are from the
2026-12-11 codespace run. Times marked *estimate* are judgment.

| Persona | Starts with | Wants | Today | Target |
|---|---|---|---|---|
| **VPS user**: rents a $5–10 Ubuntu box, can SSH and paste commands | A fresh VPS, maybe a domain | Kazi on HTTPS for themself or a small team | Expert: ~40 min, ~12 manual edits, 3 hidden walls (A1, A2, A5) *measured*. Newcomer: 2 h+ or gives up *estimate* | ≤ 10 min, ≤ 4 commands, 0 file edits |
| **Self-hoster**: home server, NAS, Coolify/Unraid, already runs a reverse proxy | Docker and a proxy they trust | Kazi as one more compose stack behind their proxy | As above, plus working out WebSocket and `X-Forwarded-Proto` proxy rules *estimate* | ≤ 10 min, 0 edits, plus pasting one proxy snippet that setup prints |
| **Non-technical user**: no terminal | A browser, a card, an LLM key (or not yet) | "Click, paste my key, chat" | No path *measured: none exists* | ≤ 5 min, 0 commands, one paid PaaS click |
| **Local-model self-hoster**: a GPU box running Ollama, vLLM, llama.cpp's server or LM Studio | A model server on the LAN or the same host, plus Kazi on Docker | Kazi answering from their own model: no cloud key, no data leaving the house | It may already work, but only by pretending to be DeepSeek: set `DEEPSEEK_BASE_URL` to the local server, pick the model, and invent a placeholder key. Undocumented and untested, and nobody knows which models handle Kazi's tool calls (section 0, item 10) | A provider named "OpenAI-compatible / local", set by URL and model in `.env` or on the first-run page. The guide covers Docker networking. A published list says which models pass Kazi's tool-calling scenarios (steps 28–29) |
| One-machine trial on a Windows, Mac or Linux laptop | A laptop, maybe Docker Desktop | Try it before committing | Lite: ~15 min, plus C1–C3 by hand *estimate from the codespace*. The `kazi` launcher refuses macOS (`MACOS_UNSUPPORTED`), and the planned `docker run --user "$(id -u)"` line is bash-only, so it fails in PowerShell | `kazi up` works the first time on Windows and Linux. Mac uses the Docker form. The setup command works as written in bash and PowerShell (step 7) |
| **Always-on home box**: a Mac mini (or a NUC) on backup power, left running | A home machine, Docker, a UPS | Workflows that run for days or weeks: approvals, schedules, follow-ups | No path. The `kazi` launcher refuses macOS, and the lite profile forces Temporal off, so long and scheduled workflows can't run there. Nothing tells anyone how to host Temporal, and the durability has never been tested (section 0, item 9) | The prod compose with the `temporal` profile, under Docker on macOS (O9). A week-long workflow survives a power cut and a Kazi update. Proven by steps 19–20, and by the power-loss drill in step 24 |
| Day-two operator (any of the above, a week later) | A running install | Update, back up, add a teammate, move from the tunnel to a domain | No update or backup guide. Invites exist but need outgoing email, which a fresh box doesn't have (section 0, item 8) *read from the code* | Each is one documented command or one page. Backups come with a restore drill (steps 14, 15; setup re-run in step 7) |

**The VPS journey today**, from the friction log and qa-full.sh:
1. Install Docker, clone, `cp .env.example .env`.
2. Generate four secrets by hand.
3. Set about 15 env vars, including DEBUG, hosts, CSRF origins and four `LLM_*_PROVIDER` values.
4. Edit the compose file: hosts override, web port, remove `temporal_worker`, add the sidecar.
5. Wait about 12 minutes for the build.
6. Run a one-shot migrate.
7. Run `createsuperuser`.
8. Hand-write a reverse proxy and TLS config with WebSocket headers.
9. Debug a bare 403 on the socket.

**The VPS journey targeted:**
```text
curl -fsSL https://get.docker.com | sh          # or the distro's docker package
mkdir kazi && cd kazi
docker run --rm -it -v "$PWD:/out" ghcr.io/bedah-kym/kazi-core:0.8 setup   # PowerShell: -v "${PWD}:/out"
docker compose up -d                             # setup prints the URL and a one-time setup link
```
Then, in the browser:
1. Open the setup link.
2. Create the admin.
3. Paste an LLM key, which is test-called before it's saved.
4. Land in the General Room, with Kazi already there.

## 2. Packaging options

The comparison is on effort, security and fit with Kazi's guarantees: fail closed, secrets never in
prompts, logs or the sandbox, and the shell sidecar as the only reach.

| Option | Effort | Security | Fit with the guarantees | Serves |
|---|---|---|---|---|
| **A. Published image + `docker-compose.prod.yml`** | M | Big gain over today: no source mount, web not public, TLS by default, migrate once, `restart: unless-stopped` | Good. Every refusal in `settings.py` stays. The sidecar gets its own network and only its own env | VPS, self-hoster, and the base for C |
| **B. `kazi setup` wizard + `kazi doctor` for compose** | M | Secrets generated on the box with `secrets`/Fernet, written to `.env` at mode 600, never printed. Doctor turns tracebacks into one line per problem | Good. Fail-closed refusals stay; only the guidance gets better | Everyone. This is what makes A usable |
| **C. One-click templates: Coolify, Railway, Render, plus a cloud-init file** | S–M each, after A | Depends on the platform's secret store. Cloud-init user-data is readable from the box's metadata service, so it carries only the domain, never an LLM key | The PaaS has no Docker, so the sidecar runs as the `open` profile in a private service, or stays off | Non-technical (Railway/Render), self-hoster (Coolify), VPS (cloud-init) |
| **D. Desktop app or single binary on the lite profile** | L–XL: bundling Django, ffmpeg and deps; Windows/macOS code signing; auto-update; Docker Desktop for `standard` | Strong while it stays loopback-only; `KAZI_INSECURE_LOCALHOST` already fits | Good: lite is a supported profile. But the sandboxed shell needs Docker Desktop, which is what a non-technical user won't install | Non-technical, later |

**Recommendation:**
- Build A and B together. Neither works for newcomers without the other.
- Then do C. Railway comes first, because it's the non-technical path and `scripts/railway/` already
  exists (decided, D5). Coolify, Render and cloud-init follow.
- Run D as a time-boxed spike after the first-run web flow (section 3) exists. That flow is what
  makes any package usable without a terminal.
- Don't ship our own `curl | sh` installer. Docker's installer or the distro package does the only
  root step. Our step is a signed image the user can check with `cosign verify`.

### What `docker-compose.prod.yml` contains

| Service | Detail |
|---|---|
| `migrate` | One-shot `migrate` + `seed_kazi`; every other app service `depends_on` it with `service_completed_successfully` |
| `web` | Pulls the image; `SKIP_MIGRATIONS=1`; published on the host's loopback only (`127.0.0.1:8000`), never on a public interface, so the SSH tunnel and a host-installed proxy have an upstream. Caddy and a containerised proxy reach it over the internal network; healthcheck on a new `/healthz` (the compose-smoke plan found there's no health URL); no `.:/app` mount |
| `celery_worker`, `celery_beat` | Same image, `SKIP_MIGRATIONS=1`, restart policy |
| `caddy` (profile `tls`) | Publishes 80/443 and gets automatic Let's Encrypt certs. Setup turns it on when a domain is given; a self-hoster with their own proxy leaves it off |
| `sidecar` (profile `shell`) | No-Django entry point, `SHELL_EXEC_*` env only, its own network shared with `web` only, a work volume, CPU and memory caps |
| `temporal_worker` | Profile `temporal`, off by default (fixes A8) |

`collectstatic` moves into the image build, so no container writes static files at boot.

### Choice 1: how the packaged shell runs (decided: (a) by default, (b) as the advanced answer, (c) never; see D2 and D7)

| Way | What it gives | Cost |
|---|---|---|
| **(a) A contained `open` profile** in the sidecar container (recommended default) | Works on any Docker host and on PaaS. A command can reach only the sidecar's network, the work volume and the internet | No fresh container per command. A command can damage the sidecar box, which a restart and the volume snapshot recover. This matches "safety by visibility and recovery" |
| (b) `standard` from a sidecar on the host, installed as a systemd unit by setup | Per-command containers, with `--cap-drop=ALL`, read-only and network off | Python on the host, a second process manager, not on PaaS |
| (c) `standard` from the container, with the Docker socket mounted | Per-command containers with no host install | The socket is root-equivalent on the host. Recommend never offering it by default |

Setup would ask: "Let Kazi run commands? 1) yes, in its own box (recommended) 2) yes, with a fresh
sandbox per command (advanced, installs a host service) 3) not now." It would say what each means in
one line.

### Choice 2: HTTPS before a domain, A6 (decided: (a) only; see D3)

On plain HTTP over a public IP, the session cookie travels in the clear, so the refusals are right.
Three ways through, with no weakening of the refusals:

| Way | Notes |
|---|---|
| **(a) An SSH tunnel** to `127.0.0.1:8000` with `KAZI_INSECURE_LOCALHOST=1` | Works today. Setup prints the one command |
| (b) Caddy with an IP hostname service (`<ip>.sslip.io`) | A real certificate with no domain. Adds a third-party DNS dependency |
| (c) "Get a domain first" | Simplest to explain, worst for a first try |

Recommend (a) as the default, and (b) only if Bedan accepts the dependency.

### Choice 3: how Temporal runs (open: O6)

Setup asks: **"Will you run workflows that last hours or days, or on a schedule?"** A "no" means off. A
"yes" means one of the first three ways below.

| Way | What it is | Durability | Effort | Fit |
|---|---|---|---|---|
| **(a) The official server on its own Postgres DB**, as the `temporal` profile in the prod compose | Pinned `temporalio/server` (never `:latest`), with schema set up by `temporalio/admin-tools` in a one-shot service, like `migrate`. A separate `temporal` database with its own generated password. No published ports. The UI is off by default; turned on, it binds to loopback for an SSH tunnel, because it has no login | Temporal's supported self-hosted path. It survives restarts and power loss as well as Postgres does | M | VPS, always-on home box. Recommended |
| (b) The CLI dev server with `--db-filename` | One binary with a state file. It keeps state across restarts | Temporal says it "is not intended for production use", and it relaxes some security checks. There are no stated durability guarantees | S | The laptop trial only. Not offered for an always-on box |
| (c) Temporal Cloud | Kazi connects out with an API key or mTLS. Needs a code change: `TEMPORAL_API_KEY`, or a cert and key, read from a file or a scoped secret, passed to `Client.connect(…, api_key=…, tls=True)`, and never logged or put in a prompt or receipt | Temporal runs it. It costs money, and the history leaves the box | S–M | Users who already have an account, and a no-maintenance option for a small VPS |
| (d) Off | Today's default | Workflows with no approval step run inline and die with a restart. Approval-gated ones wait in a queue until Temporal is on. Scheduled triggers can't be created (section 0, item 9) | none | Chat-only installs. Setup and the guide say all three losses in plain words |

Setup sizing (step 16) counts the `temporal` profile: the server, its Postgres database, and the Kazi
`temporal_worker`.

### Reference use case: Kazi runs its own development loop (approved by Bedan, 2026-12-11)

This is Bedan's real workflow today, run by hand. Here it becomes one durable workflow on the
always-on home box, running for weeks. It's the dogfood showcase, and a safe place to grow the
self-improving SDLC (V-15, V-16). It's also the acceptance scenario for steps 19, 20 and 24.

**Why only Temporal can run it:**
- After a power cut mid-step, it resumes at the wait, and never launches a second coder.
- Waiting days for a person costs nothing.
- One-time promises ("re-request once") survive restarts.
- "Which phase is this, and what is it waiting on?" has an exact answer in the history.

Today's manual loop dies when the PC sleeps, and it depends on handoff files.

**Each loop step mapped to the code as it stands** (read on 2026-12-11; nothing here has run end to
end):

| Loop step | Kazi piece today | Missing |
|---|---|---|
| 1. Start a coder round | A step runs as `run_step_activity` → `execute_workflow_step` → the connector registry. The workflow catalog lists the `shell` service, so a step can name `run_command` (risk `high`, confirmation `always`). | **Launch and return.** `run_command` is synchronous and capped by `SHELL_EXEC_TIMEOUT_MAX` (default 600 s, set by env), and a coder round takes 1–2 h. So the step must start the round and return a handle; the end arrives as an event (row 2). **Launch once.** Step activities retry (`max_attempts` defaults to 3), so a retry or replay could start a second coder. The launch needs an idempotency key (run id + round) that's checked before launching, and `max_attempts: 1` |
| 2. Wait on CI | Signals exist only for approvals and cancelling (`submit_approval`, `record_approval_decision`, `cancel_run`). Webhook handlers exist for Calendly and IntaSend, and they **start** workflows (`webhook_handlers.py`) | A **wait-for-event step**: a named signal with a timeout. An **inbound webhook that signals a running run** instead of starting a new one. For GitHub, that means verifying the request's signature and mapping it to the execution by an id the run registered |
| 3. Wait on the review bot; re-request once after ~2 h | Timeouts exist only on approval waits (`get_approval_timeout_minutes`, default 60) | The same event wait with a timeout, then a step that runs once. Its "already done" mark lives in workflow state, so it survives replay and restarts |
| 4. Run QA; on failure, loop back with findings | Steps run once, top to bottom; `condition` can only skip a step | **Rounds.** Either a bounded loop construct, or continue-as-new per round, carrying the round number and the findings (O11). Continue-as-new also keeps each run's history short (O8) |
| 5. Ask Bedan over WhatsApp, wait for days | Approval waits work (`wait_condition`). `workflow.approval` notifications go out in-app, by email and by WhatsApp (`notifications/services.py:45`). A step sets `approval_timeout_minutes` for a days-long wait | **Answering from WhatsApp.** I found no path for a WhatsApp reply to answer an approval; today the link opens the approval card. That's fine for v1 (step 27 is optional) |
| 6. On yes, merge, then start the next phase from its brief | A step after the approval; a condition on its result | **Reaching GitHub** to merge (O10). Starting the next phase means starting a new run from the next brief, through the same launch-once rule |

**High-risk steps stay gated.** This stays at the "what changes" level (V-13 note).
- **Coder launch:** a standing grant (`StandingGrant`, `always_allow`), scoped to this workflow,
  version, trigger and the `shell` capability, given by Bedan on a real approval card. It lapses on a
  new workflow version, an out-of-scope attempt, or expiry, and every autonomous run writes a receipt.
- **Merge:** a fresh approval every time, never a standing grant. Today a grant matching the run's version,
  trigger and capability satisfies an approval step (`resolve_step_grant` runs before the approval),
  unless the user's per-action "always ask" setting comes first (`grants.py:126`). Grants are keyed by
  capability, not action, so a coder-launch grant on `shell` would also cover a merge done through
  `run_command` (O10a). That makes the per-step "approval only, no grant" marker (part of step 25)
  required, not optional.
- **GitHub credentials** come as a scoped, short-lived token per step. Never a standing token in the
  sidecar (non-negotiable 5).

**Second example, for non-developers: a month of collecting payments.**
- **The flow:**
  - 40 invoices, each with an IntaSend payment link (M-Pesa and card).
  - WhatsApp reminders on days 3, 7 and 14.
  - A payment webhook stops that customer's reminders and records the payment in the ledger.
  - On day 21, the owner approves a payment plan or a late fee.
- **What exists:** the IntaSend link and status actions, the WhatsApp and invoice connectors, the
  ledger (`JournalEntry`, `LedgerEntry`), and an IntaSend webhook handler.
- **What's missing:** the same as the dev loop:
  - timers between reminders;
  - a webhook that signals the running run (today's IntaSend handler starts new workflows);
  - one run per invoice, so a payment signal reaches exactly one run.
- **Guarantees it proves:** no double reminder, no double charge (non-negotiable 7 over time), and
  nobody forgotten after a power cut.
- **Gates:** a late fee or a payment plan moves money, so it's a fresh approval every time, never a
  grant.

## 3. First-run experience in the app

| # | What | How it stays safe | Fixes |
|---|---|---|---|
| F1 | **Setup link.** While no superuser exists, `/setup/` asks for a one-time token that setup prints once (on PaaS, the template generates it as a variable). It creates the admin and the General Room (the existing signal), then the route returns 404 forever | Fails closed: no token, a used token or an existing superuser means 404. The token is compared in constant time, expires after 24 h, and is never logged. Without it, a scanner could claim a fresh public URL first | B1 |
| F2 | **LLM provider and key in the browser.** The admin picks a provider, pastes a key, and Kazi makes one cheap test call. The key is stored encrypted with `ENCRYPTION_KEY`; an env key still wins if set. One key means every role uses that provider. For "OpenAI-compatible / local" (step 28), a base URL field and a model field join the key field, and the key is optional. The test call there includes one tool call, so a model that can chat but can't call tools gets a plain warning, not a silent "OK" | The key is shown only as the last 4 characters, never in logs, receipts or prompts. Only staff can see the page. If decryption fails, that provider counts as unconfigured (fail closed). It also shrinks C4, since keys leave the process env | A13, C4 |
| F3 | **`@kazi` hint** in shared rooms: the composer placeholder reads "Mention @kazi to ask Kazi". An empty shared room shows the same line | UI only | B2 |
| F4 | **"Waiting for your approval" banner**, pinned above the composer whenever the room has a paused turn. It links to the card, and the room list shows a dot | UI only. The approval itself is unchanged | B3 |
| F5 | **Plain errors.** A socket rejected for its Origin logs one line naming the Origin and the setting to change. A boot refusal prints the fix line first, before Django's traceback | Says what to set, never a secret's value | A5, pattern 3 |

## 4. Order, as issue-sized steps

Protected means listed in `.claude/protected_paths.txt`, so the step needs a plan in `docs/plans/` and
Bedan's OK. Sizes: S ≤ ½ day, M 1–2 days, L more. The release split was decided as D1, D13 and D14.

| # | Release | Step | Size | Protected paths touched | Notes |
|---|---|---|---|---|---|
| 0 | v0.8 | Close #380 (model drift) and #378 (test env leak) | S each | `Backend/**/migrations/*` (#380) | Already filed. A4 makes every install look broken |
| 1 | v0.8 | One key drives every role: role providers default to "the default provider" instead of `anthropic`/`huggingface` | S | none (`settings.py`, `llm_client.py`; the LLM client is high-risk, so add tests on both sides) | Quick win for A13. Also helps lite and the dev container |
| 2 | v0.8 | Dockerfile: install from `requirements.lock`, move `collectstatic` to build time, multi-stage build, arm64 too | S–M | none for the Dockerfile; `.github/workflows/release-container.yml` for arm64 | The image becomes the set CI tests. First check the image can be pulled without signing in (open fact, below) |
| 3 | v0.8 | Publish a signed image on every merge to `main`, tagged `edge` and `sha-<short>` (D12) | S | `.github/workflows/*` | The prod compose and the Railway template can track `main`; the smoke tests the image a user pulls |
| 4 | v0.8 | `docker-compose.prod.yml` (section 2), `/healthz`, and the entrypoint honouring `SKIP_MIGRATIONS` per service. The quick start and README move to it; `docker-compose.yml` gets a "dev only, not for a server" header and loses `DJANGO_ALLOWED_HOSTS=*` (D8) | M | `docker-compose*.yml` | Disclosure as in V-13 part 1 (D10): PRs say what changes; a private advisory goes out with the release |
| 5 | v0.8 | Compose CI smoke covering the prod file: boots, migrates once, web healthy, sidecar reachable from web only and unable to reach db/redis, nothing published except 80/443 (with `tls`) and `127.0.0.1:8000`; the SSH-tunnel path is exercised against that loopback port | M | `.github/workflows/*` | The draft plan `2026-11-compose-ci-smoke.md`, widened |
| 6a | v0.8 | One-line errors (F5): a WebSocket rejected for its Origin logs the Origin and the setting to change; boot refusals print the fix first | S | none | D13 |
| 6b | v0.9 | `kazi doctor` for compose installs (A1, A2, A5–A9, A12). It also warns when there's no recovery-kit record, or when the record's key fingerprint doesn't match `ENCRYPTION_KEY` (step 7a). It adds two Temporal checks:<br>• Temporal is enabled but `TEMPORAL_HOST` is unreachable;<br>• workflows are pending (running executions, or queued deferred runs) with no worker polling `TEMPORAL_TASK_QUEUE`.<br>Each prints one line with the fix | M | none | Shares its checks with setup. Doctor stays read-only: it reads the record and never writes it |
| 7 | v0.9 | `kazi setup`. It:<br>• asks about domain, proxy and shell;<br>• generates secrets into `.env` (mode 600) and writes the compose profile choice;<br>• prints the one-time setup link, and with no domain, the SSH tunnel command (D3).<br>**Proxy snippet:** with "I have my own proxy", it prints a ready snippet for Caddy, nginx and Traefik: WebSocket upgrade on `/ws/`, `X-Forwarded-Proto`, `Host` passed through.<br>**Safe to re-run:** it keeps every existing secret and changes only the keys the new answers touch, so moving from the tunnel to a domain (hosts, CSRF origins, the `tls` profile) leaves `ENCRYPTION_KEY` and the rest alone.<br>**Windows and Mac:** it runs as root in the container, reads the owner of the mounted folder, and gives its files that owner, so no `--user "$(id -u)"` is needed. On Docker Desktop the owner question doesn't arise. The guide shows `-v "$PWD:/out"` (bash) and `-v "${PWD}:/out"` (PowerShell).<br>It runs from the image (`docker run … setup`) and from a checkout | M | `.env.example` (split "required for compose" from optional) | Writes the user's `.env` on their box. It never touches the repo's `.env*`. Tests: a re-run with other answers leaves every secret byte-identical; files on a Linux bind mount end up owned by the folder's owner |
| 7a | v0.9 | **Recovery kit (first of the gaps).** Setup's last step:<br>• shows where `ENCRYPTION_KEY` lives (the `.env` path);<br>• says plainly what's lost without it: every encrypted chat and the DB-stored LLM keys (D4);<br>• asks the user to save `.env`, or the key, somewhere off the box.<br>On confirmation, it writes a record (the date and a short fingerprint of the key, never the key) that doctor checks | S | none | O1 decides how the user confirms. The v0.8 day-two guide (step 14) carries the same warning for people who write `.env` by hand |
| 8 | v0.9 | First run, part 1: setup token and admin creation (F1, D9) | M | none, unless it needs a model (then a migration) | Plan anyway: it's an auth surface |
| 9 | v0.9 | First run, part 2: install-wide LLM keys, encrypted in the DB (F2, D4, D6) | M–L | `Backend/**/migrations/*` | Secrets at rest. Plan and security note required |
| 10 | v0.8 | Room hint and approval banner (F3, F4) | S each | none | D14: they ride in a related open UI PR. Check the approval card's literal rendering (`plans/2026-11-literal-approval-rendering.md`) |
| 11 | v0.9 | Lite fixes: `kazi up` offers `collectstatic` (C1), accepts system Python inside a container (C2), and setup generates `SHELL_EXEC_TOKEN` (C3) | S | none | `kazi.py` keeps its "never edits `.env`" rule; generating the token is setup's job |
| 12 | v0.9 | Templates. Railway first:<br>• update `scripts/railway/`;<br>• generate `KAZI_SETUP_TOKEN`;<br>• run the contained shell as a private service;<br>• on first boot, print the setup URL without the token, and say exactly where the token is: the project's private Variables tab, `KAZI_SETUP_TOKEN`. The token never goes to the deploy log or any other log (F1, D9).<br>Then Coolify, Render and a cloud-init file | S–M each | none in the repo, unless a compose variant is added (`docker-compose*.yml`) | D5. Railway is paid only (about $5–20 a month); say so before the button. O2 covers a free option. Each template runs the measured journey before it's announced |
| 13 | after v0.9 | Spike: a desktop/lite package, time-boxed to 2 days, with a go/no-go note | L | none | Only after 8–9 |
| 14 | v0.8 | Day-two guide for the prod compose (O3 decides how much becomes a command in v0.9).<br>**Update:** pin a release tag, back up first, then `docker compose pull` and `docker compose up -d`. The one-shot `migrate` service reruns safely: `migrate` applies only what's missing, and `seed_kazi` is idempotent. But `seed_kazi` stops with an error if a person owns the `kazi` username, and then no app service starts. The guide says so, and says what to do.<br>**Rolling back:** an older image doesn't undo migrations, so restore the backup instead.<br>**Workflows still running:** the guide says how to list them, what the release notes promise about them (step 20), and to update only when the notes say in-flight runs are safe.<br>**Backups:** `pg_dump` of Kazi's database and, with Temporal on, of Temporal's database, plus `.env`, all copied off the box. Take both dumps at one quiet moment, so the two match: stop every service that can start or change a workflow (web, which takes webhooks and chat; the Celery worker and beat; the Temporal worker; and the Temporal server itself), leaving only the two databases running. Then do a restore drill on a fresh box (step 23) | S–M | none for docs; `docker-compose*.yml` if a backup service is added | Step 5's CI smoke proves the rerun: `up`, then `up` again, and `migrate` exits 0 both times |
| 15 | v0.9 | Invite teammates without email. With no email backend configured, the admin gets a copyable one-time invite link (today's 7-day expiry and quota) instead of a 502. Setup can optionally take SMTP settings | S–M | none | O4. Builds on the #381 fix (step 15a) |
| 15a | v0.8 | Fix #381 (bug). When `send_mail` fails, `send_platform_invite` returns a misleading 502 ("try again"), deletes the invite, and logs the invitee's email address in the error. The fix says plainly that email isn't set up, and keeps the address out of the log | S | none | Filed as #381 on the v0.8 milestone. The copyable link (step 15) stays in v0.9 |
| 16 | v0.9 | Small-box sizing. Setup reads the box's RAM and picks the web and Celery worker counts; today `web` hard-codes 4 workers. D11's release run records the peak memory of each service. Do one 1 GB run before the "$5 VPS" target is announced | S | `docker-compose*.yml` (worker counts become variables) | The 1 GB stack (4 web workers, Celery worker and beat, Postgres, Redis, Caddy, sidecar) is untested |
| 17 | v0.9 | "Get an LLM key" guide, per provider: sign-up, adding billing, where to copy the key, rough cost per month of light use. Linked from the first-run key page | S | none | Ships with step 9. Likely the biggest wall for non-technical users |
| 18 | after v0.9 | Spike: moving a lite trial's data to a server install (`kazi export` / `kazi import`) | M | none | O5. It needs the same `ENCRYPTION_KEY`; SQLite to Postgres through `dumpdata` is untested |
| 19 | v0.8 | **Temporal durability, proven.** Every test runs against the dev-loop shape (reference use case). In v0.8 that's the part today's step types can build: a launch step with `max_attempts: 1`, a week-long approval wait, a timeout branch, and a step after the approval. Once step 25 lands, the full loop becomes the acceptance test. A CI lane with a real Temporal test server (`WorkflowEnvironment`):<br>• **Time skipping:** a workflow waits a week on an approval, gets it, and finishes. A second one times out by policy. Record the event history size of the week-long run (O8).<br>• **Worker killed** mid-run, then restarted, including during the launch step: the run resumes, and no step is started twice by a retry. In v0.8 that proves at most one launch, not exactly one: a worker that dies during the launch leaves it unknown, and the run must end in a stated "launch unknown" state that asks a human, never a silent second launch. Exactly-once needs the launch key to reach the sidecar, and `ShellConnector` doesn't forward the runtime's `idempotency_key` today; that lands in step 25, and the test is tightened to exactly one coder then.<br>• **Server killed** mid-run (`start_local` with a persistent store, or the compose server), then restarted: the run resumes. | M | `.github/workflows/*` | Every test is shown failing first (non-negotiable 9). Kill the worker by signalling the process, never by a fixed sleep. Ledger entries per non-negotiable 10 |
| 20 | v0.8 | **Upgrades with workflows still running.**<br>• A written versioning policy for `DynamicUserWorkflow` (O7).<br>• A CI replay guard: event histories recorded from the previous release's dev-loop run (paused at each wait: launch, approval, timeout branch, and later the event waits and rounds from step 25), plus a schedule and a retry, are replayed with Temporal's `Replayer` against the new code. A non-determinism error fails the build.<br>• The release notes state whether in-flight runs are safe. | M | `.github/workflows/*` (replay lane); `docs/contracts/*` if the policy becomes a contract | Ties to non-negotiable 8. The definition is already snapshotted per run (section 0, item 9). This covers the interpreter code, which isn't. Without the guard, any edit to the workflow code is a gamble for weeks-old runs |
| 21 | v0.9 | The `temporal` profile in the prod compose (choice 3, way (a)), setup's "hours or days?" question, and a hosting guide covering ways (a) to (d), with what "off" loses. In the same plan, pin and fix `docker-compose.temporal.yml` (no `:latest`, no default password) or retire it | M | `docker-compose*.yml`, `.env.example` | O6 |
| 22 | v0.9 | Temporal Cloud and remote servers: TLS, mTLS and API-key settings, as files or scoped secrets, passed to `Client.connect`, redacted from logs, receipts and errors. A test proves the key never shows up in a log line or an error message | S–M | none (`settings.py`, `temporal_integration.py`) | Secrets rule (non-negotiable 5). Needs Bedan's OK as a new outside dependency option |
| 23 | v0.9 | The backup and restore drill covers Temporal. `kazi backup` (O3) dumps both databases at one quiet moment, with web, Celery, the Temporal worker and the Temporal server stopped (step 14). On a fresh box, the restore drill checks that every running Kazi execution has its Temporal run and the other way round. No run is lost, and no step with side effects runs twice after the restore | M | none, unless a backup service is added (`docker-compose*.yml`) | The pairing check could also become a doctor line |
| 24 | v0.9 | **The power-loss drill** joins the release measurement (D11), and the always-on box gets a guide. On a real box with the `temporal` profile, start the dev loop (with a fake coder) and pull the power twice: once while it waits for approval, and once in the middle of the launch step. Boot each time, and check that it resumes, that exactly one coder was launched, and that it finishes. The guide covers Docker autostart, the OS "start after a power failure" setting, and the UPS | S per run | none | Bedan's box, once per minor release. The Mac route is O9 |
| 25 | v0.9 (O12) | **Workflow pieces for the reference use case**, in `DynamicUserWorkflow`:<br>• a wait-for-event step (a named signal with a timeout);<br>• a run-once mark kept in workflow state;<br>• rounds (O11);<br>• launch-once (an idempotency key checked before an outside start; `ShellConnector` forwards the runtime's `idempotency_key` to the sidecar, which refuses a key it has seen; step 19's kill test then asserts exactly one coder);<br>• a per-step "approval only, no standing grant" marker for merges and money.<br>Every change goes through step 20's versioning policy and replay guard | L | `docs/contracts/*` if the workflow definition contract changes; `Backend/**/migrations/*` if the "no grant" marker or an event id needs storage | Each piece is shown failing first. The "no grant" marker is a security change: test that a grant no longer satisfies a marked step, and that an unmarked step still uses its grant |
| 26 | v0.9 (O12) | **Inbound webhooks that signal a running run:**<br>• a GitHub endpoint that verifies the request signature and maps the event (CI finished, review posted) to the run that registered for it;<br>• the IntaSend handler gets the same signal path for the payments example.<br>Unknown or unmatched events are dropped and logged without their contents | M | none | The webhook secret lives in settings and is never logged. Fails closed: if the signature or the mapping is missing, no signal goes out |
| 27 | later | Answer an approval by replying on WhatsApp | M | none | Optional. Until then, the WhatsApp notification links to the approval card. Who may answer must be as strict as the card |
| 28 | v0.8 if it stays small (≤ ~150 non-test lines); otherwise early v0.9 | **An "OpenAI-compatible / local" provider**, named plainly instead of borrowing DeepSeek's names (O13):<br>• a base URL, a model and an optional key;<br>• configured when the URL and model are set, with no placeholder key;<br>• it reuses the chat-completions and tool-calling path DeepSeek already uses;<br>• step 1's "one key drives every role" counts it like any provider;<br>• the room picker shows its model.<br>A short guide covers Ollama, vLLM, llama.cpp's server and LM Studio: which URL, Docker networking (LAN address, or `host.docker.internal` with `host-gateway` on Linux), and a plain warning that tool calling depends on the model. The first-run URL field (F2) arrives with step 9 in v0.9 | S–M | none (`settings.py`, `llm_client.py`, `model_catalog.py`); `.env.example` (new keys) is protected | **Why v0.8:** today's only route is a trap (DeepSeek names plus an invented key), the code path exists, and the change is mostly naming and configuration. If it grows past a small PR, it waits; it isn't a wall for most users. Tests: configured with no key; the URL and model reach the chat and tool paths; DeepSeek is unchanged.<br>**Security:**<br>• The URL is set only by an admin, in `.env` or on the staff-only first-run page. Never from chat, a room setting, tool output or a workflow definition. A test proves a message can't change it.<br>• The web service calling a LAN address is expected for this provider. It's web's own outbound call, not the shell sidecar's, so the sandbox's egress rules don't change.<br>• No key is needed. If one is set, it's handled like any other secret: encrypted at rest (D4), never logged, never in a prompt or receipt.<br>• Plain `http` on a LAN sends prompts unencrypted across that network. The guide says so, and suggests the same host or a trusted LAN |
| 29 | v0.9 | **Local-model compatibility check.** Run Kazi's golden scenarios (`run_golden_eval --allow-llm`) against local models served by Ollama or vLLM, and publish a table of which models pass tool calling, and which only chat. Rerun per minor release, and when a popular model ships | M | none for the runner on outside compute; `.github/workflows/*` if a small CPU-model smoke runs in CI | GPU work. GitHub's runners can't serve big models, so this fits a Modal-style GPU burst. A small model can still run as a CPU smoke in CI. The table feeds the guide and the first-run warning (O14) |

**Added 2026-12-19 (Bedan), both in v0.9:**
- **N2, "keep this room local", after step 28.** A room switch that allows only the local provider. It fails closed: if the
  local model is down, the turn says so and never falls back to the cloud. It also covers transcription, native web
  search, the reviewer and sub-agents.
- **N4, agent commits name their record, with steps 25–26.** Git trailers give the model, task and approver. Changes to
  dependencies, CI, auth or secrets wait for a person. On a one-person install, a change to the guard itself needs
  the owner's sign-off plus a 24-hour wait, recorded as one person.

**Measure it at each release (D11).** The lead session runs the published guide in a fresh codespace
for every release. Bedan does one run on a real $5 VPS per minor release. Record the minutes, the
commands typed, the file edits, every wall, and the peak memory of each service (step 16). With
Temporal on, the run also includes the power-loss drill (step 24). The release notes print those numbers next to the
2026-12-11 baseline: 40 minutes, about 12 edits, 3 hidden walls.

**Open fact:** whether `ghcr.io/bedah-kym/kazi-core` can be pulled without signing in. The prod compose
and the Railway template need it public. The lead's token lacks `read:packages`, so this wasn't checked.

## 5. Decisions (Bedan, 2026-12-11)

| # | Question | Decision |
|---|---|---|
| D1 | When | Split: steps 0–5 (plus 6a and 10) in v0.8 as hardening; setup, the compose doctor, the first-run flow and templates are the theme of v0.9 |
| D2 | Packaged shell default | The `open` profile in its own container, holding only `SHELL_EXEC_*` values. Host `standard` is setup's advanced answer. The Docker socket mount is never offered |
| D3 | HTTPS before a domain | SSH tunnel only; setup prints the command. The secure-cookie refusals stay. sslip.io isn't offered for now |
| D4 | Where LLM keys live | In the DB, encrypted with `ENCRYPTION_KEY`, set on an admin-only page that tests the key and shows its last 4 characters. An env key wins. Failed decryption means unconfigured |
| D5 | First one-click platform | Railway. Render, Coolify and cloud-init follow; the desktop app is a later spike |
| D6 | Whose keys | Install-wide only, managed by staff. Keys per user can come later |
| D7 | Shell container network | Open internet egress, on its own network: only web reaches it, and it can't reach Postgres or Redis. Resource caps and a persistent work volume |
| D8 | Dev compose and quick start | The quick start and README move to the prod compose. `docker-compose.yml` stays the contributor file, with a "dev only" header and no `ALLOWED_HOSTS=*` |
| D9 | Claiming a fresh install | A one-time setup token: printed once by setup, or generated as a Railway variable. `/setup/` returns 404 without it, once used, after 24 h, or once an admin exists. Never logged |
| D10 | Disclosure | Like V-13 part 1: PRs say what changes, and a private advisory goes out with the release |
| D11 | Measuring | A fresh codespace every release, plus one real $5 VPS run per minor release |
| D12 | Edge image | Signed, on every merge to `main`, tagged `edge` and `sha-<short>` |
| D13 | Doctor and errors | One-line errors in v0.8; the compose doctor in v0.9 with setup |
| D14 | Room hint and approval banner | v0.8, riding in a related open UI PR |

### Open questions (added 2026-12-11: O1–O5 from the lead's gap check, O6–O9 from Bedan's Temporal ask, O10–O12 from the reference use case, O13–O14 from the local-model self-hoster)

| # | Status | Question | Options | Recommendation |
|---|---|---|---|---|
| O1 | open | How does the user confirm they saved the recovery kit (step 7a)? | (a) A checkbox, "I saved it somewhere off this box"; doctor warns until the record exists. (b) Retype the key's last 6 characters. (c) Download a kit file | (a). It matches "safety by visibility, not more gates": doctor's warning is the visibility. (b) adds a gate, and (c) leaves a second copy of the key on the user's laptop |
| O2 | open | Railway is paid only. What's the free option for a non-technical user? | (a) Document the Hugging Face free tier (`HF_API_TOKEN` already works) for the LLM. (b) Local models through Ollama: a new provider, which needs RAM a 1 GB VPS doesn't have, so it fits a laptop. (c) A PaaS free tier, most of which sleep when idle and break WebSockets and beat | (a) now in the key guide (step 17), and (b) as part of the desktop spike (step 13). Correction: a local-model path likely exists already (section 0, item 10). Kazi's DeepSeek route speaks OpenAI-compatible chat completions to any URL, but it needs an invented key, hasn't run end to end, and tool calling depends on the model. Step 28 makes it a real provider, and step 29 says which models work. Hosting itself stays paid; say so plainly |
| O3 | open | Backups: how far do we go? | (a) Documented commands only (v0.8, step 14). (b) Also `kazi backup` / `kazi restore` in v0.9, writing one archive the user copies off the box. (c) A scheduled backup service in the prod compose | (a) in v0.8, then (b) in v0.9. Hold (c): a backup on the same box doesn't survive losing the box, and it would look like protection it isn't |
| O4 | open | Teammate invites on a box without email | (a) A copyable one-time invite link, admin-only, with today's expiry and quota. (b) Require SMTP in setup before invites work | (a). It removes the wall without a new outside dependency; SMTP stays optional in setup. Either way, the #381 bug fix (step 15a) lands in v0.8 first |
| O5 | open | Can a lite trial's data move to a server install? | (a) No: the guide says "start over" plainly. (b) A supported `kazi export` / `kazi import` | (a) for v0.9, plus the spike in step 18. Promise (b) only after the spike shows encrypted chats survive the move |
| O6 | open | When setup hears "yes, long workflows", how does Temporal run (choice 3)? | (a) The official server on its own Postgres database (compose profile). (b) The CLI dev server with a state file. (c) Temporal Cloud | (a) by default, (c) when the user already has an account. (b) only for the laptop trial, because Temporal says the dev server isn't for production |
| O7 | open | Versioning policy for changes to workflow code (step 20) | (a) `workflow.patched()` → `deprecate_patch()` → remove, with one worker and the CI replay guard. (b) Worker Versioning (Deployment Versions): old and new workers run side by side until old runs drain | (a) for now. One box runs one worker, and (b) asks a home user to run two versions at once. A patch is removed only after a release note says no run older than it can still be in flight. Revisit (b) if a hosted fleet appears |
| O8 | open | Weeks-long runs: is there an overall cap, and what about history size? | (a) No overall cap; the UI and doctor show "running for N days". (b) A default execution timeout, say 90 days. Separately: continue-as-new now, or only when a run nears Temporal's history limits | (a), because long runs are the point, plus visibility. Measure history size in step 19's week-long test, and add continue-as-new only if a real workflow comes near the limit (check Temporal's current numbers then) |
| O9 | open | The always-on Mac: how does it run Kazi? | (a) Docker on macOS (Docker Desktop, or colima or OrbStack) with the prod compose and the `temporal` profile, set to start at boot. (b) Teach the `kazi` launcher macOS with launchd; lite forces Temporal off, so this needs Temporal outside lite too | (a). It needs no new launcher code, and the lite profile can't run Temporal anyway. The guide covers autostart after a power cut (step 24). Note: Docker Desktop on Mac starts only after a user logs in |
| O10 | open | How does the dev loop reach GitHub to launch a coder and to merge? | (a) `run_command` in the sidecar, with a short-lived token scoped to one repo, minted per step (for example a GitHub App installation token) and passed only to that command. (b) A typed GitHub connector | (a). The shell is Kazi's reach story, and typed sysops connectors were retired (#129). A per-step token keeps standing credentials out of the sandbox (non-negotiable 5). Merge stays behind a fresh approval whatever the answer |
| O11 | open | How does the loop go back to step 1 when QA fails? | (a) Continue-as-new per round, carrying the round number and findings, with a round cap. (b) A loop construct in the definition, with a max-rounds cap | (a). It keeps each run's history short (O8), each round has a clean replay boundary for the versioning guard, and the definition format doesn't change. Either way, a cap stops it looping forever |
| O12 | **decided (a)**, 2026-12-19 | When do steps 25–26 land? | (a) v0.9, as the reason for the Temporal profile. (b) v1.0, with V-15/V-16 | (a). Without them, strong Temporal support has no real user. The dev loop is Bedan's daily work and the best proof that the v0.9 durability promises hold. Steps 19 and 20 stay in v0.8 on today's step types |
| O13 | open | How is a local model configured (step 28)? | (a) A new provider, "OpenAI-compatible / local", with its own base URL, model and optional key. (b) Only document the DeepSeek-name route, with a placeholder key. (c) Make every chat-completions provider (DeepSeek, Hugging Face, local) a generic "URL + model + key" entry | (a). It's honest naming at small cost, and DeepSeek keeps its own settings. (b) teaches a trap that a later rename breaks. (c) is a bigger refactor of the LLM client for no user gain now; revisit if a fourth compatible provider arrives |
| O14 | open | What does Kazi do when the chosen local model isn't on step 29's passing list? | (a) Warn on the first-run page and in doctor ("this model failed Kazi's tool-calling checks; chat works, tools may not"), and never block. (b) Refuse models that aren't on the list. (c) Say nothing | (a). It fits "safety by visibility, not more gates": the user owns the hardware and the choice. (b) would block new models the check hasn't seen yet, and (c) leaves a broken agent looking like Kazi's fault |