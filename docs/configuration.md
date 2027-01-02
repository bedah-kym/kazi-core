# Configuration

Every environment variable Kazi and its start-up scripts read, grouped by what it controls. Defaults
are the values used when the variable is unset. Put these in `.env` in the repo
root (one level above `Backend/`).

`Backend/tests/test_configuration_page.py` fails when the code reads a variable
that is not on this page, when a row names one that nothing reads, or when a
plain default differs from the code. Docker Compose has a few of its own
(`POSTGRES_*`, `WEB_IMAGE`, `COMPOSE_PROFILES`, `TZ`); see `docker-compose.yml`.

**On Linux with Docker, also set `KAZI_RUN_AS`** in `.env` to `<uid>:<gid>`, the
output of `echo "$(id -u):$(id -g)"`. The containers write into your folder, so
they must run as you.

## Bootstrap (required)

| Variable | Default | Purpose |
|---|---|---|
| `DJANGO_SECRET_KEY` | — | **Required in production.** In dev, an unset value is generated and persisted to a git-ignored file. |
| `DJANGO_DEV_SECRET_KEY_FILE` | `.dev_secret_key` (repo root) | Where the generated dev secret is persisted. |
| `DJANGO_DEBUG` | `False` | Enables debug mode (dev only). |
| `DJANGO_SETTINGS_MODULE` | `Backend.settings` | The settings file Django loads. Leave it alone unless you ship your own. |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1` | Comma-separated allowed hosts. |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | empty | Comma-separated trusted origins. Required in production. |
| `DATABASE_URL` | SQLite fallback | Database URL. Use Postgres in production. |
| `DB_POOL_MAX_SIZE` | unset (no pool) | Postgres only. A whole number caps each process at that many connections in a reused pool (`CONN_MAX_AGE` becomes 0, health checks off, 10 s wait for a free connection). Unset or `0` keeps persistent per-thread connections (600 s). Set it when the server has a small client limit, such as a hosted session pooler. The limit is per process: set it above that process's concurrent requests (web needs the most), and keep the sum across processes under the server's limit. A request that finds the pool full waits, then fails. Any other value refuses to boot. |
| `REDIS_URL` | `redis://redis:6379/0` | Redis for Channels + cache + Celery. Required in production. |
| `CHANNEL_LAYER_ENCRYPTION_KEYS` | unset | Encrypts every message on the Redis channel layer. **Required when `DEBUG` is off and the layer is Redis**: the process refuses to boot without it. One or more keys of at least 32 characters, comma-separated; the first encrypts, all decrypt. With `DEBUG` on and no key the layer runs unencrypted and logs a warning. The lite profile's in-memory layer never needs it. See [deploy-safely.md](deploy-safely.md) for generating and rotating keys. |
| `REDIS_CACHE_IGNORE_EXCEPTIONS` | `1` | Fail-soft on Redis cache read errors (real-time features degrade, HTTP still serves). Room-access checks never use it: while Redis is down they refuse. |
| `CELERY_BROKER_URL` | `REDIS_URL` | Celery broker URL. |
| `ENCRYPTION_KEY` | — | **Required in production.** Fernet key (URL-safe base64, 32 bytes) for per-room message encryption. In dev it's auto-generated and saved, readable by its owner only, to `Backend/.encryption.key`. A changed/lost key makes existing rooms undecryptable. |

## Dev without Redis/Postgres (in-memory fallback)

With `DJANGO_DEBUG` on, if `DATABASE_URL` points at the Compose network (host
`db`/`postgres`) and Redis is unreachable at boot, settings fall back to an
in-memory channel layer + LocMem cache and SQLite, and Celery runs tasks inline
(`CELERY_TASK_ALWAYS_EAGER`). This lets `manage.py runserver` serve the chat UI
natively from a venv with no Docker and no services. Auto-fallback replaces only
a Compose `DATABASE_URL` with SQLite; with no `DATABASE_URL`, debug mode does
**not** fall back. Production (`DEBUG=False`) never falls back. Force it with
`KAZI_DEV_INMEMORY=1` (debug only — preserves other database URLs).

Inline means in the process that asked: the room summary, document extraction
and voice tasks run there, with real model calls if a key is set. This mode has
no worker and no scheduler, so a task that is due later is not run at all: idle
nudges are never sent and a reminder set for a future time is stored but not
delivered. A retry is the exception: a task that asks to be retried later runs
again at once, up to its retry limit. Test runs are different again: they never
run a task body inline and never reach a broker.

| Variable | Default | Purpose |
|---|---|---|
| `KAZI_DEV_INMEMORY` | auto (DEBUG + Compose `DATABASE_URL` + Redis unreachable) | Force the in-memory/SQLite dev fallback (ignored unless `DEBUG`). |

## Lite profile (chat-only, no Redis or Celery)

A small install can run the same web app with LocMem cache, in-memory Channels,
no Temporal and no Celery worker or beat. It is selected independently of
`DEBUG`, so it is safe on a server:

```bash
KAZI_LITE_PROFILE=1
```

The web process must be served by **uvicorn with exactly one worker**. In-memory
Channels do not fan a room out across processes: a second worker would split a
room's sockets. The ASGI app refuses to load when it can see one of
`KAZI_WEB_WORKERS`, `WEB_CONCURRENCY`, `GUNICORN_WORKERS` or `UVICORN_WORKERS`
set above 1. Uvicorn's `--workers` flag does not export a count, so the run page
states plainly that one worker is required. The sidecar can run separately with
`python -m orchestration.shell_exec`, which never imports Django.

The lite profile turns on the in-process scheduler (`IN_PROCESS_SCHEDULER`).
It runs the `CELERY_BEAT_SCHEDULE` entries inside the web process, claiming each
due run in the database so several workers cannot run it twice. Last-run times
are durable. It uses the same periodic task rows as beat, so do **not** start
Celery beat in this profile; beat refuses to start when the setting is on.
`REMINDER_SWEEP_SECONDS` defaults to 30 in this profile (3600 otherwise) so a
reminder set two minutes ahead is delivered from chat without an ETA broker.

See [Run the lite profile](run-lite.md).

| Variable | Default | Purpose |
|---|---|---|
| `KAZI_LITE_PROFILE` | `False` | Chat-only profile: LocMem cache, in-memory Channels, no Temporal, no Celery, in-process scheduler, one web worker. |
| `KAZI_IN_PROCESS_SCHEDULER` | `True` in lite, `False` otherwise | Run the periodic schedule inside the web process. Never combine with Celery beat. |
| `KAZI_WEB_WORKERS` | `1` | Worker count the lite guard reads first; when it is unset, the next three rows in order. More than 1 is refused when the ASGI app loads; set it when your launcher only has a `--workers` flag. |
| `WEB_CONCURRENCY` | unset (`1` in the Docker image) | Often set by a hosting platform. The Docker image and the Railway script start this many web workers. |
| `GUNICORN_WORKERS` | unset | Read when the two above are unset. |
| `UVICORN_WORKERS` | unset | Read when the three above are unset. |
| `KAZI_INSECURE_LOCALHOST` | `False` | One-machine trial only: allow plain HTTP on loopback by turning off `SECURE_SSL_REDIRECT`, secure cookies and HSTS. Refused when `DJANGO_ALLOWED_HOSTS` names a non-loopback host. Never set it on a server; the default keeps the production TLS behaviour. |
| `REMINDER_SWEEP_SECONDS` | `30` in lite, `3600` otherwise | How often the reminder sweep runs. In lite this is the delivery path for due reminders. |

With `DJANGO_DEBUG=False` the web process must sit behind a TLS-terminating
reverse proxy that sets `X-Forwarded-Proto: https`; a plain-HTTP request
otherwise answers `301`. The run page has a minimal Caddy and nginx example.

Moderation needs the Redis profile: message buffering and the moderation batch
store live in Redis. With `KAZI_LITE_PROFILE=1`:

- an explicit `MODERATION_ENABLED=1` refuses to start, with a message that says
  moderation needs the Redis profile;
- moderation implied by `HF_API_TOKEN` is turned off, and start-up says so
  once;
- `MODERATION_ENABLED=0` is accepted and stays off.

The full profile keeps the existing behaviour: `MODERATION_ENABLED` defaults to
on when `HF_API_TOKEN` is set.

## Content Security Policy

Every response (HTML and JSON) carries an enforced
`Content-Security-Policy` header — there is no report-only policy. The
directives live in `CONTENT_SECURITY_POLICY` in `Backend/Backend/settings.py`
and are built by `build_content_security_policy()`.

The policy starts from `default-src 'self'`. Scripts and styles come from the
app itself plus the hosts the templates actually use (cdnjs, unpkg and
Calendly's asset host); fonts come from the app; images come from the app, `data:`, `blob:`, the
named avatar and OpenStreetMap tile hosts, and the media origin. `object-src`,
`base-uri`, `frame-ancestors` are locked down, and `form-action` allows the app
plus the allauth authorize origins (Google, GitHub, LinkedIn and X) so social
sign-in's POST-and-redirect works. There is no `upgrade-insecure-requests`, so
the plain-HTTP lite profile keeps working.

- **Media origin.** When `MEDIA_URL` is absolute (R2/S3 or a custom domain), its
  origin is added to `img-src`, `media-src` and `connect-src`; a relative
  `MEDIA_URL` adds nothing because the files are same-origin.
- **WebSockets.** `connect-src` allows the app origin plus the WebSocket form of
  each `DJANGO_CSRF_TRUSTED_ORIGINS` entry (`https`→`wss`, `http`→`ws`). With no
  trusted origins configured it adds no WebSocket source and same-origin `'self'`
  covers the connection. It never emits a port-less or wildcard host.
- **Vendored chat libraries.** marked, DOMPurify, highlight.js, wavesurfer,
  driver.js and emoji-mart (with its data) are served from the app's static
  files, so the picker fetches its data same-origin and needs no CDN entry in
  `connect-src`.
  Run `python scripts/check_vendored_libs.py` (standard library only; it reads
  `Backend/chatbot/static/vendor/MANIFEST.json` and never downloads, installs
  or edits a library) to check the shipped versions for published advisories
  and newer releases. It contacts only `api.github.com` (advisories) and
  `registry.npmjs.org` (latest dist-tags) over https with a generic
  `User-Agent: vendor-check` and no token. Exit `0` means no reviewed or malware
  advisory affects a shipped version (newer releases are listed but do not
  fail; GitHub's unreviewed advisories name no package, so they can't be
  matched); exit `1` means at least one advisory that isn't withdrawn affects a
  shipped version; exit `2` means the check could not be completed (network error,
  timeout, non-200 or rate limit, unexpected JSON shape, missing or empty
  manifest, an entry without `package` or `version`, more result pages than it
  read, an advisory with no npm entry for our package, a canary
  (`marked@1.0.0` or `chalk@5.6.1`, both known to be bad) coming back empty, or
  the script itself failing). An advisory found alongside a failed lookup is
  still printed and exits `1`.
  To update a library:
  1. Add a new versioned folder `vendor/<package>-<version>/` instead of
     overwriting the old one.
  2. Save the file from the manifest entry's `source_url` for the new version
     (including any referenced source map) in that folder.
  3. Compute its `sha384` (`openssl dgst -sha384 -binary <file> | openssl
     base64 -A`) and add the new `MANIFEST.json` entry with `name`, `package`,
     `version`, `source_url`, `sha384` and `license`; remove the old folder and
     entry.
  4. Put the licence text in the folder using an exact base name `LICENSE`,
     `LICENCE` or `COPYING`, with no extension or a `.md` / `.txt` suffix (for
     example `LICENSE`, `LICENSE.md` or `license`), matching the manifest's
     `license`; other names are not treated as licence files.
  5. Point the template tags to the new `{% static 'vendor/<folder>/<file>' %}`
     path (and the emoji data template tag if it applies), update the paths and
     versions pinned in `Backend/tests/test_vendored_libs.py`, then run
     `python Backend/manage.py test tests.test_vendored_libs` and
     `python scripts/check_vendored_libs.py`.
- **Adding a host.** Add the origin only when a page really loads a resource
  from it. `Backend/tests/test_csp.py` inventories the templates and first-party
  static JS and fails when a loaded host is missing from the matching directive,
  so a new CDN tag comes with a policy change.
- **Exceptions.** `CSPMiddleware` sits just after `SecurityMiddleware`, so
  responses from later middleware — including WhiteNoise static files and the
  axes lockout page — carry the header. Django's `DEBUG` 404 and 500 pages are
  exempt because django-csp deliberately skips them.

## LLM providers & routing

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | — | Claude API key. |
| `HF_API_TOKEN` | — | Hugging Face token. |
| `DEEPSEEK_API_KEY` | — | DeepSeek API key (OpenAI-compatible, full tool-calling). |
| `DEEPSEEK_MODEL` | `deepseek-v4-flash` | Model name for DeepSeek. A name that is not in Kazi's model list gets replies of at most 4,096 tokens and no pictures. |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com/v1/chat/completions` | DeepSeek endpoint. |
| `OPENAI_API_KEY` | — | OpenAI API key. Also used for voice-note transcription and voice-mode speech. |
| `OPENAI_MODEL` | `gpt-6.1-sol` | Default OpenAI model. |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1/responses` | OpenAI Responses endpoint (native adapter, not Chat Completions). |
| `OPENAI_REASONING_EFFORT` | `low` | Reasoning effort sent to OpenAI (`low` leaves room in the output limit and keeps cost down). |
| `LLM_DEFAULT_PROVIDER` | empty | Provider that answers a chat turn when the room has no model override. |
| `LLM_PLANNER_PROVIDER` | `anthropic` | Reserved for a planner role. No code asks for that role today, so it changes nothing. |
| `LLM_PLANNER_MODEL` | empty | Reserved, like the row above. |
| `LLM_EXECUTOR_PROVIDER` | `huggingface` | Provider for tool execution. |
| `LLM_EXECUTOR_MODEL` | empty | Override the model used for tool execution. |
| `LLM_REVIEWER_PROVIDER` | `anthropic` | Provider for the workflow reviewer. |
| `LLM_REVIEWER_MODEL` | empty | Reviewer model. The scheduled reviewer runs only when this names a model different from the authoring models; empty keeps it off. |
| `LLM_MAX_TOKENS` | `700` | Hard per-call token ceiling. |
| `LLM_PROMPT_CHAR_LIMIT` | `4000` | User prompt truncation cap. |
| `LLM_CACHE_ENABLED` | `True` | Response caching toggle. |
| `LLM_CACHE_TTL_SECONDS` | `600` | Cache TTL. |
| `LLM_CACHE_MIN_TEMP` | `0.3` | Don't cache calls below this temperature. |

A chat turn is answered by the **operator's default provider**: set
`LLM_DEFAULT_PROVIDER=deepseek` (or `anthropic` / `huggingface` / `openai`) and
adding a second provider's key later does not change which provider answers — the
extra key only adds fallbacks and the models the per-room picker can offer. With
`LLM_DEFAULT_PROVIDER` unset, the first configured provider in the order
anthropic, deepseek, huggingface answers, and the boot log states which one. The
harness does not pick a model from the message shape, with one exception; the
provider resolves its own default model unless the room chose one. The exception
is pictures: when the default model cannot see, a model that can answers first,
from the default provider or one of its fallbacks (`PICTURES_TO_MODEL`).

**OpenAI is used only when named**: a room's model choice (`openai/...`) or
`LLM_DEFAULT_PROVIDER=openai`. Adding `OPENAI_API_KEY` alone never makes OpenAI
a chat fallback, because that key is also the credential for voice. It does,
however, send voice notes to OpenAI for transcription (`STT_MODEL`) and enable
OpenAI speech in voice mode (`TTS_*`); the existing providers are unchanged.
Once a room (or the default) names OpenAI, that turn's prompt, tool results and
reply are processed on OpenAI's servers (V-4).

OpenAI uses the native **Responses API** because its current reasoning models
need it for tool calling. Each OpenAI reply's full output is kept in an opaque
`provider_state` content block: OpenAI's reasoning items (encrypted by OpenAI),
plus the reply's own message text and tool-call arguments in plain form, so a
later call can send them back in their original order. The block is kept in the
paused state so a resumed turn can continue. On the durable Turn the whole
paused state is encrypted at rest. The legacy cache fallback stores the paused
state as plain JSON, as it already does for the rest of the conversation (user
text, tool results), so the block adds no new kind of data there. It is never
sent to Anthropic, DeepSeek or Hugging Face, never shown to users, and never
written to telemetry or receipts. Switching a room away from OpenAI
mid-conversation loses only the reasoning.

The **model catalog** (`orchestration/model_catalog.py`) is a fixed list of
models the chatroom picker offers; which ones are available is gated purely by
which provider keys are set. Users override the model **per room** from the
chatroom header (or `GET/POST /api/rooms/<id>/model/`) — the override is stored
as a Redis preference, not an env var. Leave it on *Auto* to use the default
provider above.

## Quotas

| Variable | Default | Purpose |
|---|---|---|
| `LLM_TOKEN_QUOTA_ENABLED` | `True` | Per-user token quota enforcement. |
| `LLM_TOKEN_LIMIT_PER_USER_PER_HOUR` | `200000` | Rolling-hour **work-token** budget per user. |

The hourly quota counts **work tokens** — what the model generates plus the
input it newly reads — in the same unit as `AGENT_TURN_TOKEN_BUDGET` (T-F3b). The
system prompt, tool list and history resent on every call are *not* charged, so
a long conversation does not spend the hour's limit just by being resent. A
single-shot call has nothing resent, so it counts what it actually sent and
received. A recording that goes to a model that can hear counts by its length, 1,200
tokens a minute, once each time its turn starts or goes on after a pause. Staff and
superusers are exempt.

Usage is kept in short-lived buckets and read back over a true **rolling hour**:
usage older than an hour stops counting even while the user keeps calling.
Recordings are atomic, so concurrent calls (two rooms, parallel delegations,
several worker processes for one user) are never dropped, and every bucket keeps
a TTL so it always ages out. The default limit is at least twice the default turn
budget, so a user can finish one full default turn and start another within the
hour.

When the hour is full, a call is refused with a message that says the hourly
limit was reached and roughly when capacity frees up. A turn blocked mid-way ends
like a budget stop: its state is kept, so the user can reply **continue** once it
frees up and pick up where it stopped without redoing finished work. Resuming a
quota stop is **not** a budget grant: it never raises the turn's budget or its
extension count (a turn stopped by its own budget still extends as before).
Replying **continue** while the hour is still full says so and keeps the paused
turn, instead of claiming the limit freed.

The check **fails closed**: if usage cannot be read, a call that needs the quota
is refused rather than allowed. This matters for self-hosters because the
production cache (`REDIS_CACHE_IGNORE_EXCEPTIONS`, default on) deliberately
swallows cache errors so HTTP views keep serving during a Redis outage. The quota
read bypasses that and surfaces the outage, so during a Redis outage a non-staff
user's quota-bound calls are refused with a "could not be checked" message;
room-access checks also refuse (tools in a room are denied, and open
chats close and reconnect by themselves); every other cache user keeps today's
ignore-and-serve behaviour. If Redis is down
for an extended time and you would rather fail open for the quota too, set
`LLM_TOKEN_QUOTA_ENABLED=False` — but that lifts the limit for everyone.

## Memory & context budgets

| Variable | Default | Purpose |
|---|---|---|
| `CONTEXT_PROMPT_MAX_CHARS` | `8000` | Cap on room context injected into the system prompt. |
| `HISTORY_MAX_CHARS` | `60000` | History budget before compaction. |
| `HISTORY_MAX_MESSAGES` | `50` | Max history turns kept per agent loop. |
| `HISTORY_COMPACTION_ENABLED` | `True` | Trim the oldest turns when the budget is exceeded (opt-out). |

## Turn budget (T-F3)

One **work-token budget** ends a normal agent turn. "Work tokens" count what the
model generates plus the input it newly reads (new messages, tool results); the
system prompt, tool list and history resent on every call are *not* counted, so
a long conversation does not spend the budget just by being resent.

| Variable | Default | Purpose |
|---|---|---|
| `AGENT_TURN_TOKEN_BUDGET` | `100000` | Work-token bound for one agent turn. |
| `AGENT_TURN_TOKEN_BUDGET_MAX` | `500000` | Largest bound an operator may choose; also the bound a legacy caps-off install maps to. |
| `AGENT_REPLY_TOKENS_MAX` | `32000` | The longest single reply an agent asks a model for. Never more than the model allows, than what is left of the turn's budget, or than what is left of the person's hour; near the end of those two it can still be 4,096. A model that Kazi does not know gets 4,096, and so does every model with `KAZI_TOKEN_STREAMING=false`. A value under 4096 counts as 4096. |

The model sees the budget used and left from its very first call (the note rides
on the new user message; the cached system + tools prefix is untouched) and on
every call after, and can end a turn by calling `request_more_budget` (which
reads to the user as its own message). The user grants more with a whole-message
reply — **more budget**, or a plain **yes**/**ok**, or **continue**,
**go on**, **carry on** — and the work resumes where it stopped, without
repeating a finished step. A whole-message **no** or **stop** ends the paused
turn. Any other message drops the paused work (the reply says so once) and
starts a new turn as usual.

Reaching the bound without the model asking ends the turn the same way: the
state is kept, the harness note says plainly what ran (how many tool calls and
which tools) and offers the same reply, and a grant resumes from where it
stopped. The note is the harness's words, separate from the model's, and claims
no success.

A delegated run gets a share of what the parent turn has left, and what the
sub-run spends is charged back to the parent, so a second delegation sees less
and the delegations cannot together exceed the bound. A parent with too little
left refuses to delegate. A grant never raises the turn above
`AGENT_TURN_TOKEN_BUDGET_MAX`; once the turn is at that maximum and runs out
again it ends for good, the harness note says so plainly, no further grant is
offered and no state is kept to resume.

The old all-or-nothing **Enforce agent budget caps** switch (Settings >
Capabilities) is gone; the per-turn bound is the setting above. A stored off
value from an earlier install is left untouched and maps to
`AGENT_TURN_TOKEN_BUDGET_MAX`, so a former caps-off install never silently gets
a smaller bound. Hard runaway backstops remain far above the bound: 10k
iterations, 10k tool calls and a 30-minute wall clock.

## Turn approvals

| Variable | Default | Purpose |
|---|---|---|
| `CONSENT_SKEW_SECONDS` | `2` | A reply counts as approval only when its message arrived more than this many seconds after the pending prompt was created. |
| `AGENT_PAUSE_TTL_SECONDS` | `600` | How long a paused turn (approval, budget or quota) waits for its answer before it expires. |

A whole-message **yes** or **autopilot** is consent only if it was sent after
the prompt it answers. A reply that waited on a running turn, or came from a
second tab, cannot approve a prompt created after it was sent: the action stays
pending and the message runs as a new turn, with the prompt shown again last. A
**no** or **stop** still cancels, whichever timestamp it carries.

The margin absorbs small clock differences between app hosts, so keep every
host on NTP. A missing or unreadable timestamp fails closed and runs nothing.

## Turn leases

A running Turn carries an owner (`host:pid:boot-uuid`) and a database-clock
lease. One heartbeat per process renews only the Turn ids still in its
in-memory registry, and the owner fences itself before the lease can lapse.

| Variable | Default | Purpose |
|---|---|---|
| `TURN_LEASE_SECONDS` | `90` | How long a claimed Turn stays owned without a renewal. |
| `TURN_HEARTBEAT_SECONDS` | `30` | How often the process renews its live Turns. |
| `TURN_LEASE_FENCE_MARGIN_SECONDS` | `30` | How long before lease expiry the owner stops dispatching. |
| `TURN_REAPER_SECONDS` | `30` | How often the reaper looks for turns whose owner is gone. |
| `TURN_QUEUE_MAX` | `3` | Messages that may wait behind a running turn, per person and room. The next one is saved, with a notice that it was not queued. |
| `TURN_SHUTDOWN_GRACE_SECONDS` | `20` | How long a graceful shutdown waits for live Turns. |
| `TURN_CANCEL_POLL_SECONDS` | `2` | How often a worker with a live Turn checks for a stop written by another worker. A stop in the same worker is immediate. |
| `KAZI_STREAM_V2` | `True` | `False` makes the server use stream protocol 1 for every new socket. Open ones change when they reconnect. Read at start-up. |
| `KAZI_TOKEN_STREAMING` | `True` | Show a reply while the model writes it. `False` sends each step's text as one block. |

The first three are validated together: unless
`0 < TURN_HEARTBEAT_SECONDS < TURN_LEASE_SECONDS -
TURN_LEASE_FENCE_MARGIN_SECONDS` and the margin is not negative, Kazi logs one
warning and uses `90`/`30`/`30`. A heartbeat that is not shorter than
`lease - margin`, or a margin at least the lease, would fence every Turn
between beats.

A 30-second beat task (`reap_lapsed_turns`) ends lapsed Turns. On a
database-scheduler install, after upgrading run
`python Backend/manage.py sync_beat_schedule` (or restart beat) so the reaper
is scheduled.

## Skills

| Variable | Default | Purpose |
|---|---|---|
| `SKILL_MAX_CHARS` | `8000` | Cap on a loaded skill's instruction body. |

## Identity & demo mode

| Variable | Default | Purpose |
|---|---|---|
| `KAZI_AGENT_NAME` | `Kazi` | The agent's display name. |
| `KAZI_DEMO_MODE` | `False` | Boot with example connectors and no real credentials. See [Demo Mode](demo-mode.md). |
| `ORCHESTRATION_STRICT_STARTUP_CHECKS` | `True` | Fail fast on malformed connector catalog entries at boot rather than warn-and-skip. |

## Messaging

| Variable | Default | Purpose |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | empty | Enables the Telegram bot connector. |
| `EMAIL_HOST` | empty | Mail server for invites. Empty means no email: the inviter gets a link to copy instead. |
| `EMAIL_PORT` | `587` | Port of that server. `465` uses TLS from the first byte. |
| `EMAIL_HOST_USER` / `EMAIL_HOST_PASSWORD` | empty | Its login, if it needs one. |
| `EMAIL_USE_TLS` | `1` | STARTTLS. Set `0` for a local relay without it. Any value but `0`, `false`, `no` or `off` keeps it on. |
| `DEFAULT_FROM_EMAIL` | the login if it is an address, else `kazi@localhost` | The sender people see. |
| `MAILGUN_API_KEY` / `MAILGUN_DOMAIN` | empty | Sends notification and reminder emails, and Kazi's own `send_email` action. Without them nothing goes out through Mailgun, and Kazi says so. Reminders use a person's connected Gmail instead when there is one. Each person chooses which events email them in Settings. |
| `MAILGUN_API_BASE` | `https://api.mailgun.net` | Mailgun's address. Accounts in the EU region need `https://api.eu.mailgun.net`. |
| `MAILGUN_USE_SANDBOX` | empty (off) | `1` sends through the sandbox pair below instead. |
| `MAILGUN_API_KEY_SANDBOX` / `MAILGUN_DOMAIN_SANDBOX` | — | The key and domain of a Mailgun sandbox. |
| `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN` | — | WhatsApp through Twilio. Both are needed, and the sender below. |
| `TWILIO_FROM_NUMBER` | — | The sender, such as `whatsapp:+254...`. |
| `WHATSAPP_PROVIDER` | `twilio` | The WhatsApp provider. Twilio is the only one today. |

## Presence

The server keeps the heartbeat; the page sends nothing.

| Variable | Default | Purpose |
|---|---|---|
| `PRESENCE_BEAT_SECONDS` | `30` | How often each open chat connection refreshes its presence entry. Values below `1` are raised to `1`. |
| `PRESENCE_WINDOW_SECONDS` | `75` | How long after its last beat a connection still counts as online. This bounds how long a user stays "online" after a web process dies without closing its sockets. Values below `2 × beat + 15` are raised to that, so one late beat does not drop a connected user. |

## Moderation & scheduled sweeps

| Variable | Default | Purpose |
|---|---|---|
| `MODERATION_ENABLED` | auto (on if `HF_API_TOKEN` is set) | Content moderation toggle. Needs Redis; the lite profile refuses an explicit `1` and ignores the `HF_API_TOKEN` default. |
| `MODERATION_FLUSH_SECONDS` | `600` | Moderation batch flush interval. |
| `WORKFLOW_REPLAY_SCHEDULE_SECONDS` | `300` | Replay-safety watchdog interval. |
| `REMINDER_MISSED_WINDOW_HOURS` | `4` | A pending reminder more than this many hours past its scheduled time is marked `missed` by the delivery task or reminder sweep instead of sent late. Accepts a number above zero and up to `8760` (one year); anything else, an empty value included, falls back to the default `4` with a warning in the log. A missed reminder appears once in the daily digest (newest first, up to five, with a count of any others; the due time is shown in the reminder's own `timezone`), shows on the Reminders page, and needs an explicit new reminder request to re-arm. |

`REMINDER_SWEEP_SECONDS` is in the [lite profile](#lite-profile-chat-only-no-redis-or-celery) table, where it matters most.

## Integrations (all optional)

| Variable | Default | Purpose |
|---|---|---|
| `OPENWEATHER_API_KEY` | empty | Weather connector. |
| `GIPHY_API_KEY` | empty | GIF connector. |
| `EXCHANGE_RATE_API_KEY` | empty | Currency conversion. |
| `CALENDLY_CLIENT_ID` / `CALENDLY_CLIENT_SECRET` | — | Calendly OAuth. |
| `CALENDLY_WEBHOOK_SIGNING_KEY` | falls back to `CALENDLY_CLIENT_SECRET` | Checks that a webhook really comes from Calendly. |
| `Webhook_signing_key` | — | Old name of `CALENDLY_WEBHOOK_SIGNING_KEY`, still read. |
| `GMAIL_OAUTH_CLIENT_ID` / `GMAIL_OAUTH_CLIENT_SECRET` | — | Gmail OAuth. Falls back to `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`. |
| `GMAIL_OAUTH_REDIRECT_URI` | empty | Gmail OAuth redirect. |
| `PAYMENTS_ENABLED` | off | Wallet, invoices and payment tools, for the whole install. `1`, `true` or `yes` turns them on. **For development only: the IntaSend link does not work yet (#535).** While off, the pages are not found and Kazi has no payment tools; the IntaSend callback stays open, and nothing saved is lost. |
| `INTASEND_PUBLISHABLE_KEY` / `INTASEND_API_KEY` | — | IntaSend payments. Both are needed. |
| `INTASEND_IS_TEST` | `True` | Use IntaSend's test mode. **Any value but `True` moves real money.** |
| `INTASEND_WEBHOOK_SECRET` | — | IntaSend webhook verification. |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | `dummy_google_client_id` / `dummy_google_secret` (does not work) | Sign in with Google. |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` | `dummy_github_client_id` / `dummy_github_secret` (does not work) | Sign in with GitHub. |
| `LINKEDIN_CLIENT_ID` / `LINKEDIN_CLIENT_SECRET` | `dummy_linkedin_id` / `dummy_linkedin_secret` (does not work) | Sign in with LinkedIn. |
| `TWITTER_CLIENT_ID` / `TWITTER_CLIENT_SECRET` | `dummy_twitter_id` / `dummy_twitter_secret` (does not work) | Sign in with Twitter. |

## Which tools are offered (T-F2)

A turn is offered only the tools that can work for this user in this room. Three
things cut the list, and nothing adds or removes a tool based on the words of a
message.

1. **Configured at boot.** An action whose connector did not load is never
   offered. A connector is skipped when `validate_config()` fails — a missing
   key (`TELEGRAM_BOT_TOKEN`, `SHELL_EXEC_TOKEN`, `OPENWEATHER_API_KEY`,
   `GIPHY_API_KEY`, `EXCHANGE_RATE_API_KEY`, `CALENDLY_CLIENT_ID` /
   `CALENDLY_CLIENT_SECRET`, `TWILIO_ACCOUNT_SID` /
   `TWILIO_AUTH_TOKEN`, `MAILGUN_API_KEY` / `MAILGUN_DOMAIN`,
   `GMAIL_OAUTH_CLIENT_ID` / `GMAIL_OAUTH_CLIENT_SECRET`), a missing library
   (the IntaSend SDK), payments being off (`PAYMENTS_ENABLED`), and so on. A connector that can only mock a send without
   credentials (Mailgun, WhatsApp) is offered only when `KAZI_DEMO_MODE` is set;
   outside demo mode a missing key means the group is not offered. In
   `manage.py shell`: `get_skipped_connectors()` lists what was skipped (with
   the actions it would own); `get_available_actions()` is the live set.
2. **Capability flags.** Each group has a gate; turning it off removes its
   tools. The sensitive gates fail closed: a missing flag means off, as at
   execution. Every other gate keeps the old default — missing means on.

   | Gate | Group | Default |
   |---|---|---|
   | `allow_email` | Email | on (sensitive) |
   | `allow_whatsapp` | WhatsApp | on (sensitive) |
   | `allow_payments` | Payments (wallet, invoices, IntaSend), when `PAYMENTS_ENABLED` is on | on (sensitive) |
   | `allow_calendar` | Calendly | on |
   | `allow_travel` | Trips | on |
   | `allow_web_search` | Search, weather, GIF, currency | on |
   | `allow_reminders` | Reminders & notifications | on |
   | `allow_telegram` | Telegram | on (newly gated) |
   | `allow_voice` | `generate_speech` | on (newly gated) |

   Telegram and voice default **on**, so an install already using them keeps
   them; the gates only let a user turn a group off.
3. **Persona scope.** In a room whose active persona has a `tool_scope`, tools
   outside it are not offered. The execution-time refusal stays as a second line.

The prompt follows the tools: the shell "Where you are running" section is sent
only with `run_command` (and says whether the room's profile is sandboxed, plus
the network that profile gives the shell — open: full; standard: none unless a
command asks and is approved; locked: none), and the memory/contact/reminder/
voice guidance only when its group is offered. With no search tool the prompt
says only that there is no web-search tool, not that the network is unreachable.
The model sees one `run_command` description, with a `network` parameter,
whichever shell profile the room uses.

## Voice / modality

`generate_speech` puts a voice note in the chat, with its words and a player (v0.6 §4.2).
The model is told that it is there and never gets the sound. A workflow that starts by itself puts its note
in the chat it was made in; a test run leaves the note out. Per-channel flags
(`supports_voice`, `supports_image`, `max_audio_bytes`) live in
`notifications/capabilities.py`; a channel without voice degrades to text + a
note.

The connector is **provider-agnostic**: it speaks the OpenAI-compatible
`/audio/speech` shape, so OpenAI, a self-hosted Llama/Kokoro/LocalAI server, or
any compatible endpoint all work. Pick a provider and (for self-hosted) point
`TTS_URL` at it. The spoken replies people turn on in Settings use the same settings.

> **OpenAI removes its speech models on 6 January 2027**, and their replacement does not
> work on this endpoint. To keep Kazi's voice from that day, start the
> [voice service](quickstart.md#optional-kazis-voice) that comes with `docker-compose.yml`, or use
> another one: set `TTS_PROVIDER=openai_compatible`, `TTS_URL` and `TTS_MODEL`, and `TTS_API_KEY` if
> it needs a key. Without one, replies stay text and the log says why.

| Variable | Default | Purpose |
|---|---|---|
| `TTS_PROVIDER` | `openai` | Provider preset: `openai` or `openai_compatible` (self-hosted / any compatible endpoint). |
| `TTS_URL` | provider default | Speech endpoint. Required for `openai_compatible`. `OPENAI_API_KEY` is never sent to an address set here; that server gets `TTS_API_KEY` or no key. |
| `TTS_API_KEY` | empty | Key for the speech server. Without it, OpenAI's own address gets `OPENAI_API_KEY`. Optional for a self-hosted server that needs no key. |
| `TTS_MODEL` | provider default | TTS model. |
| `TTS_VOICE` | provider default | Default voice. |
| `STT_MODEL` | `gpt-transcribe` | OpenAI model that turns a voice note into text. Uses `OPENAI_API_KEY`. |
| `VOICE_TO_MODEL` | `True` | A model that can hear (GPT-6.3 Astra) gets the recording of a voice note with its words, up to 5 minutes and 10 MB. `False`: the words only, also in turns that were saved before. Before you go back to a version older than this setting: set it to `False`, restart, and let every paused turn finish or cancel it. The switch does not take the mark of a recording out of a turn that is already paused, and older versions do not know that mark. |
| `PICTURES_TO_MODEL` | `True` | A model that can see gets the latest pictures of the chat, at most 4 from the last 9 messages, each made smaller (1,568 px on the long side) and without its hidden data, such as the place it was taken. A picture over 10 MB, or over 25 million pixels (a JPEG: 50 million), is not read, and Kazi says so. They go to the provider of the chat's model. On Auto, when the default model cannot see, one that can answers instead, from the default provider or one of its fallbacks, so never from OpenAI unless it is the default. A picture that a model got marks the whole chat as untrusted for a while, as a web search does (`AGENT_TAINT_TTL_SECONDS`). Later messages get the picture again while it is among the last 9, so the time starts again, and each pays for it again (up to about 13,000 tokens for four large pictures). `False`: the model gets the link only, as before. Going back to an older version works as for `VOICE_TO_MODEL`. |

## Object storage (Cloudflare R2 / S3)

| Variable | Default | Purpose |
|---|---|---|
| `R2_ENABLED` | `False` | Use R2/S3-compatible storage. |
| `R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` | — | Credentials. |
| `R2_BUCKET_NAME` | — | Bucket. |
| `R2_ENDPOINT_URL` | — | S3 endpoint. |
| `R2_REGION` | `auto` | Region. |
| `R2_PUBLIC_BASE_URL` | empty | Public base URL for stored files. |

Without R2, files stay in `Backend/uploads` and Kazi checks the room before it opens a chat file.
With R2, anyone who has a file's link can open it, except spoken replies and Kazi's voice notes: they always stay on the
server's disk, behind the room check. See `docs/security.md`, "Uploaded files".

## Workflows & Temporal

| Variable | Default | Purpose |
|---|---|---|
| `TEMPORAL_HOST` | `localhost:7233` | Temporal server address. |
| `TEMPORAL_NAMESPACE` | `default` | Temporal namespace. |
| `TEMPORAL_TASK_QUEUE` | `user-workflows` | Task queue. |
| `TEMPORAL_DISABLED` | `False` | Disable Temporal entirely. |
| `WORKFLOW_WITHDRAW_MAX` | `10000` | Max withdraw amount for gated workflow steps. |
| `WORKFLOW_APPROVALS_UPDATE_API` | `False` | Deliver approval decisions via the Temporal Workflow Update API instead of fire-and-forget signals. Reversible. |
| `WORKFLOW_REPLAY_MAX_ATTEMPTS` | `6` | How often a workflow that could not start is tried again before it is given up. |
| `WORKFLOW_REPLAY_BACKOFF_BASE` | `30` | Seconds to wait after the first failed retry. Each later wait is twice as long. Retries run only every `WORKFLOW_REPLAY_SCHEDULE_SECONDS`, so a short wait is rounded up to that. |
| `WORKFLOW_REPLAY_BACKOFF_MAX` | `600` | The longest wait between two retries, in seconds. |
| `WORKFLOW_REPLAY_BATCH_LIMIT` | `25` | Workflows retried per pass. |
| `WORKFLOW_REPLAY_GUARD_SECONDS` | `120` | How long retries stay off after Temporal could not be reached. |
| `WORKFLOW_APPROVAL_SWEEP_SECONDS` | `300` | Interval for the stuck-approval sweeper beat job. |
| `WORKFLOW_APPROVAL_SWEEP_BATCH_LIMIT` | `100` | Max approvals the sweeper handles per pass. |
| `WORKFLOW_APPROVAL_MAX_PENDING_AGE_SECONDS` | `86400` | Age after which a pending approval is dead-lettered. |

### Skills, routines, grants and health (v0.7)

| Variable | Default | Purpose |
|---|---|---|
| `PROMOTION_MIN_OCCURRENCES` | `3` | Times a tool sequence must repeat before it is mined as a skill candidate. |
| `PROMOTION_MIN_SUCCESS_RATE` | `0.8` | Minimum success rate of those runs. |
| `ROUTINE_ABSENCE_IDLE_DAYS` | `14` | Owner idle time before the keep-running prompt for schedule and webhook workflows. |
| `ROUTINE_ABSENCE_PROMPT_WINDOW_DAYS` | `3` | Days to answer that prompt before the workflows are paused. |
| `ROUTINE_HISTORY_LIMIT` | `20` | Routine history entries kept. |
| `SKILL_STALE_AFTER_DAYS` | `90` | Unused days before the curator marks a skill stale. |
| `SKILL_ARCHIVE_AFTER_DAYS` | `180` | Unused days before the curator archives it. |
| `STANDING_GRANT_LIFETIME_DAYS` | `30` | Lifetime of a standing grant before it lapses. |
| `APPROVAL_TELEMETRY_WINDOW_DAYS` | `1` | Window for the nightly approval telemetry rollup. |
| `APPROVAL_PROMOTE_THRESHOLD_RATE` | `0.95` | Approval rate at which a rule becomes a promotion candidate. |
| `APPROVAL_PROMOTE_THRESHOLD_COUNT` | `50` | Minimum decisions before a rule can be a candidate. |
| `WORKFLOW_HEALTH_WINDOW_HOURS` | `24` | Window the hourly health check looks at. |
| `WORKFLOW_HEALTH_FAILURE_SPIKE` | `3` | Failed runs in the window that auto-pause a workflow. |
| `WORKFLOW_HEALTH_DEGRADED_RATE` | `0.3` | Failure rate at which a workflow is reported degraded. |
| `SHADOW_REPLAY_WINDOW` | `10` | Recorded runs a shadow replay uses, unless the definition sets its own. |
| `WORKFLOW_REVIEWER_ENABLED` | `true` | Master switch for the weekly reviewer. It still needs `LLM_REVIEWER_MODEL`. |
| `WORKFLOW_REVIEWER_WINDOW_DAYS` | `30` | Execution history window the reviewer reads. |
| `HANDOFF_DEFAULT_BUDGET` | `20` | Default tool-call budget for a handoff. |
| `HANDOFF_MAX_BUDGET` | `50` | Upper bound on a handoff's budget. |

## Governed shell (v0.6)

`run_command` executes one command through a deliberately dumb sidecar process
in a sandboxed container (non-root, read-only rootfs, `--cap-drop=ALL`,
network off by default, memory/PID caps). Start the sidecar with
`python Backend/manage.py run_shell_exec`, or with
`python -m orchestration.shell_exec` from `Backend/`. Both run the same server
with the same settings; the `-m` entry point does not start a Django process
and reads `.env` directly. A `SHELL_EXEC_TOKEN` already present in the process
environment takes precedence over the `.env` value, so a launcher can rotate the
token without editing the file; the rest of `.env` keeps its usual precedence.
The sandbox is the security boundary; the command classifier is UX and a
tripwire. See the
[credential-scoping contract](contracts/credential-scoping.md).

Isolation profiles (roadmap §3), resolved per room (override) else the global
default:

| | `open` | `standard` (default) | `locked` |
|---|---|---|---|
| Backend | direct subprocess | Docker | Docker |
| Root filesystem | full | read-only | read-only |
| Writable | full | `/workspace` (read-write) | none — `/workspace` is mounted read-only |
| Network | full | off by default | none |
| Environment | minimal allowlist (below) | none inherited from the sidecar | none inherited from the sidecar |

`open` is never the default and logs a loud boot warning — it runs unsandboxed
on the host, so only enable it on a disposable box.

A command under `open` does **not** inherit the sidecar's environment. The
sidecar passes only a fixed allowlist: `PATH`, `HOME` (or `USERPROFILE`), a temp
directory (`TMPDIR`/`TEMP`/`TMP`), locale and terminal settings, and the Windows
variables `cmd.exe` needs to start (`SystemRoot`, `COMSPEC`, `PATHEXT`, and the
like). Every other variable is dropped, including every key in `.env` — provider
keys, `DATABASE_URL`, `REDIS_URL`, `CELERY_*`, `DJANGO_SECRET_KEY`,
`ENCRYPTION_KEY` and `SHELL_EXEC_TOKEN`. Because it is an allowlist and not a
denylist, a variable an operator adds to the sidecar's environment is dropped
too. There is no setting to widen it.

On Windows, `open` runs through `cmd.exe`, which splits a command at a line
break and would run only the first line. A command that contains a line break is
therefore refused before it starts (exit 2, with the reason on stderr) instead of
half-running. Keep the command on one line — chain steps with `&` or `&&`, or
write a script with a one-line `python -c` and run it.

This closes the environment, not the filesystem: an `open` command runs as the
sidecar's operating-system user and can read any file that user can read,
including `.env`. Run an `open` sidecar as a separate user that cannot read the
Kazi checkout, and start it without secrets in its environment.

A command under `locked` can read the room workspace but not change it: the
workspace is mounted read-only, so create/change/delete fail. `standard` keeps
the read-write `/workspace` mount.

The per-room workspace (`<SHELL_EXEC_ROOT>/workspaces/<room_id>`) persists across
commands. Before a **destructive** command the sidecar tars it to
`<SHELL_EXEC_ROOT>/snapshots/<room_id>/`; roll back with
`python Backend/manage.py shell_rollback --room <room_id> --snapshot <file>`.

| Variable | Default | Purpose |
|---|---|---|
| `SHELL_EXEC_TOKEN` | empty | Shared bearer token between Kazi and the sidecar. **Empty disables `run_command`.** |
| `SHELL_EXEC_HOST` | `127.0.0.1` | Sidecar bind host (and the host Kazi connects to). |
| `SHELL_EXEC_PORT` | `8765` | Sidecar bind/connect port. |
| `SHELL_EXEC_PROFILE` | `standard` | Default profile. `standard`/`locked` run in the Docker sandbox; `open` runs unsandboxed on the host. See the profile table above for what each may see and write. |
| `SHELL_EXEC_PROFILES` | the profile above | Comma-separated profiles the sidecar will serve. A request for any other profile is rejected with 400. Add `open` only on a disposable box. |
| `SHELL_EXEC_ROOT` | `<repo>/shell_workspaces` | Root for per-room workspaces mounted at `/workspace`. |
| `SHELL_EXEC_IMAGE` | `alpine:3.20` | Container image for the Docker backend. |
| `SHELL_EXEC_USER` | `65534:65534` | Non-root uid:gid the container runs as. |
| `SHELL_EXEC_MEMORY` | `256m` | Docker `--memory` cap. |
| `SHELL_EXEC_PIDS_LIMIT` | `128` | Docker `--pids-limit` cap. |
| `SHELL_EXEC_TIMEOUT_DEFAULT` | `120` | Default per-command timeout (seconds). |
| `SHELL_EXEC_TIMEOUT_MAX` | `600` | Hard per-command timeout ceiling (seconds). |
| `SHELL_EXEC_OUTPUT_BYTES_MAX` | `65536` | Truncate returned stdout/stderr beyond this many bytes. |
| `SHELL_EGRESS_PROXY` | `false` | Enforced egress for the `standard` profile. Each network command gets its own internal network and its own stock Squid, and can only open HTTPS tunnels to approved hosts. On an untainted run, HTTPS-capable commands (`pip`, `npm`, `git` over https, `curl`) then run **without a prompt**; a tainted run, and any publish/push/upload command, still asks. Needs Docker Engine 28+. Run `python scripts/verify_shell_egress.py` on the sidecar host first. |
| `SHELL_EGRESS_DEFAULT_HOSTS` | built-in registry list | Comma-separated hosts every room may reach through the proxy. Unset = the built-in list of package registries and their CDNs (`orchestration/shell/egress.py`). Set it, even to an empty value, to replace that list. A leading dot matches subdomains (`.example.com`). An approved host is trusted for upload as well as download. |
| `SHELL_EGRESS_PROXY_IMAGE` | `kazi-egress-squid:1` | Image that runs Squid. Built on first use from `Backend/orchestration/shell_exec/egress/Dockerfile` (Debian `squid-openssl`). |
| `SHELL_HOST_GRANT_DAYS` | `30` | Lifetime of a room's host approval (the chat reply `allow host <name>`). |
| `SHELL_HOST_GRANT_MAX_DAYS` | `365` | Upper bound on a host approval's lifetime, however it is created. |
| `SHELL_HOST_GRANT_APPROVERS` | `members` | Who may approve a new host for a room: `members` (any member of the room) or `staff` (a staff user who is a member). Any member may revoke. Unrecognised values mean `staff`. |
| `AGENT_TAINT_TTL_SECONDS` | `900` | How long a room stays tainted, for every member, after untrusted text (shell or web-search output, or a picture that a model saw) enters it. While tainted, egress shell commands (including allowlisted hosts) and stored "auto" rules for sensitive actions ask again, and so does every Telegram message, edit or delete. The window restarts when new untrusted output arrives. Longer than that window, a turn also starts tainted while an answer that read such text is among the messages the model gets; `0` leaves only that rule and the run that picked the text up. |
| `SHELL_AUTOPILOT_MINUTES` | `30` | Default length of the human-armed autopilot window. Only the unsandboxed `open` profile has one; sandboxed profiles auto-run anything that stays inside the sandbox and ask only for network. |
| `SHELL_AUTOPILOT_MAX_MINUTES` | `120` | Hard ceiling on an autopilot window, however it is armed (chat, ops inbox, `manage.py shell_autonomy`). |
| `SHELL_EXEC_NETWORK_ALLOWLIST` | empty | Comma-separated hosts whose network commands run **without a prompt** (e.g. your ISP/gateway). A UX shortlist, **not** a firewall — the sandbox still runs the command non-root, read-only, on the Docker bridge. With `SHELL_EGRESS_PROXY` on, host names here are also added to every room's enforced proxy allowlist (IP entries are ignored there). |

## Eval

| Variable | Default | Purpose |
|---|---|---|
| `SCENARIO_PACK_MIN_SIZE` | `3` | Minimum scenarios each capability pack in the golden harness must ship. Guarded by `test_scenario_packs`. See [Eval](eval.md). |

## Learning (preference mining)

Approve/deny history is mined nightly into room-scoped learned approval
overrides (v0.6 L2, #152). Denials outrank approvals; learned overrides are
reversible and never override an explicit user setting.

| Variable | Default | Purpose |
|---|---|---|
| `PREFERENCE_MINING_ENABLED` | `True` | Enable the nightly mining task. |
| `PREFERENCE_MINING_MIN_APPROVALS` | `3` | Approvals (with zero denials) needed to earn an `auto` override. |
| `PREFERENCE_MINING_WINDOW_DAYS` | `30` | How far back approval history is mined. |
| `PROACTIVE_BUDGET_PER_DAY` | `2` | Max proactive actions (rung 4) per user per day. |

The initiative ladder (#154) also adds a morning daily digest
(`send_daily_digest`) listing fired watches and open proposals, and approved-rule
promotion. Proactive actions never exceed the safe tier unless an approved rule
exists, and every rung-4 run writes a receipt.

## Celery tunables

| Variable | Default | Purpose |
|---|---|---|
| `CELERY_TASK_IGNORE_RESULT` | `True` | Don't store task results by default. |
| `CELERY_RESULT_BACKEND` | `django-db` | Celery result backend (env-overridable; `.env.example`/compose point it at Redis). |
| `CELERY_CONCURRENCY` | `1` | Worker concurrency. |
| `CELERY_WORKER_MAX_TASKS_PER_CHILD` | `200` | Tasks per worker child. |
| `CELERY_WORKER_MAX_MEMORY_PER_CHILD` | `250000` | Memory cap (KiB) per child. |
| `CELERY_RESULT_EXPIRES` | `3600` | Result expiry (seconds). |

The scheduler is `django_celery_beat`'s database scheduler, fixed in
`settings.py`. `python Backend/manage.py sync_beat_schedule` writes the beat
schedule into the database, and `kazi up` runs it at each start. It puts the declared entries back and
turns the others off, so a change made only in the database does not last: change `CELERY_BEAT_SCHEDULE`.

## The `kazi` command and repository scripts

| Variable | Default | Purpose |
|---|---|---|
| `KAZI_WEB_HOST` | `127.0.0.1` | The address `kazi up` makes the web server listen on. **`0.0.0.0` opens it to the network.** |
| `KAZI_WEB_PORT` | `8000` | The port `kazi up` makes the web server listen on. |
| `KAZI_WORKER_SHUTDOWN_SECONDS` | `300` | How long `kazi` waits for the worker to stop. At least 10. |
| `KAZI_VERIFY_EXEC_IMAGE` | `python:3.12-alpine` | Image used by `scripts/verify_shell_egress.py`. |
| `GATE_RUN_TIMEOUT` | `900` | Seconds one test run may take in `scripts/gate.py`. |

## Docker, Railway and the demo

Read by `Dockerfile`, `entrypoint.sh`, `scripts/railway/` and `scripts/demo.sh`.

| Variable | Default | Purpose |
|---|---|---|
| `PORT` | `8000` | The port the web server listens on. |
| `GUNICORN_TIMEOUT` | `120` | Seconds before gunicorn restarts a web worker that does not answer. |
| `SKIP_MIGRATIONS` | `0` | `1` starts the container without running the database migrations. |
| `CELERY_POOL` | `prefork` | How the Railway worker runs tasks. |
| `CELERY_AUTOSCALE` | unset | `max,min` worker processes on Railway. Replaces `CELERY_CONCURRENCY` when set. |
| `KAZI_DEMO_USER` / `KAZI_DEMO_EMAIL` | `demo` / `demo@example.com` | The account `scripts/demo.sh` creates. |
| `KAZI_DEMO_PASSWORD` | `demo-password-change-me` | Its password. |

## See also

- [Deploy Safely](deploy-safely.md) — the production checklist
- [Run Locally](run-locally.md) — a minimal `.env` that works
