# Security & Trust

Security isn't a feature we bolted on after the fact — it sits *inside* the
loop, between the agent and every tool it calls. Here's what stands between a
prompt and a mistake.

## The layers

### Prompt-injection detection
Pattern checks catch common injection attempts at two points. When a message or a
tool call's own parameters match, a sensitive action is refused; the message itself
still reaches the model. A command's own text is left to the sandbox. Text that comes back from a tool has known injection
phrases replaced by `[FILTERED]` before the model reads it. Patterns miss new
attacks and new wordings, so they are a first filter, not the boundary: approvals,
taint and the sandbox are what hold when a prompt gets through. Tests run a set of
known injections (`orchestration/eval/golden_scenarios.json`), so a detector that
stops catching one fails CI.

### Parameter sanitization
Restricted keys — `api_key`, `token`, `password`, `user_id`, `room_id` and a few
more — are removed from the parameters the model writes, so it cannot choose whose
account or which room a tool call acts for.

### Risk-level gates
Actions are graded by risk. Low-risk actions run immediately. High-risk
actions — sending email, moving money — pause for confirmation first.

### Room-scoped access
Users can only act inside their own chatrooms. Someone who is in two rooms can link
them; from then on each room's shared notes and its latest daily summary are part of
the other room's context, for everyone in it. Private notes are not shared, but the
summary covers what was said in the chat. The access check is cached but
**fails closed** — a membership change invalidates the cache, and a missing or
unresolvable lookup denies access rather than allowing it.

### Logins and open connections
A login ends an hour after the last thing the person did (a page opened, a click,
a key or a scroll), and at once when they sign out. A browser reports activity at
most every five minutes, so the hour can be up to five minutes shorter. Polling and open connections do not keep it alive. Its chat and
notification connections close with it. There is no maximum age: a login in
constant use never expires by itself. Django's own admin pages do not report
activity.

### Agent budget caps
The agent loop and its sub-agents run under one **work-token budget** per turn
(what the model generates plus the input it newly reads), configurable with
`AGENT_TURN_TOKEN_BUDGET` and capped by `AGENT_TURN_TOKEN_BUDGET_MAX`. A former
install-level **"Enforce agent budget caps"** toggle still maps off to the
largest bound. Hard backstops — 10k iterations, 10k tool calls and a 30-minute
wall clock — sit far above the bound so a runaway loop always terminates.
Sub-agents get a share of the parent's remaining budget and can never pause for
confirmation. The model sees what is left and may ask for more, which the user
grants in chat.

### Uploaded files
Without cloud storage, `/uploads/…` is served by `chatbot/uploads.py`. A chat file opens
only for someone who is in its room now; everybody else gets the same 404 as for a
file that does not exist. Two kinds of picture are not chat files: a profile picture
opens for anyone signed in, a persona's picture for its owner and its room. Pictures, sound, PDFs and plain text open in the browser
with a fixed type and `nosniff`. Everything else is a download, so an uploaded page
or SVG cannot run as part of Kazi. Files are not encrypted on the disk.

Files from before 0.8 have no room in their address. Kazi finds it through the
file's date and the first message that named it, so **keep file dates when you
restore a backup** (`cp -a`, `rsync -t`). With lost dates the files stay closed for
their room, and someone who still has a file's link could claim it by posting it.
When a message from that time cannot be read any more, the file stays closed too.

With R2/S3 the browser reads the bucket directly and there is **no room check**:
anyone with a file's link can open it. Only spoken replies and Kazi's voice notes stay on the server's disk,
behind the check. Files sent in a chat get random names that
cannot be guessed; AI documents sent before 0.8 kept the name the person gave them.

### Encryption at rest
Message text is stored encrypted with AES-256-GCM, with one key per room, always.
The room keys are encrypted with `ENCRYPTION_KEY`. The server holds that key, so
this protects a copied database, not against someone who controls the server.
Other data is stored as it is: for example room notes, summaries, reminders,
contacts, uploaded files and voice notes. An install that is older than 0.8 may also
hold plain voice transcripts and pinned notes until you run
`manage.py fix_chat_text_encryption`.

### Action receipts
Sensitive actions leave a sanitized audit record: what ran, with which
parameters, and whether it's reversible. You can review what the agent did. Undo
works for reminders; an email or a payment that went out cannot be taken back,
which is why those ask first. Receipts are **append-only** — once written, an
undo cannot resurrect earlier state.

The database enforces this too. A trigger on `orchestration_actionreceipt`
refuses every `UPDATE`, whether it comes from `save()`, `.update()`,
`bulk_update()` or raw SQL. The one edit it allows is clearing `room_id` alone,
which happens when a room is deleted. Deleting rows stays allowed, so deleting an
account deletes its receipts. Because deletes are allowed, someone with raw SQL
access can still delete a receipt and insert a new one in its place; showing that
this happened is the job of the hash chain planned after 1.0. The trigger also does
not stop someone who controls the database: a table owner can drop or disable it.

On PostgreSQL the trigger compares whole rows, so a new column is covered at once.
SQLite can't do that, so its trigger compares each column by name
(`orchestration/migrations/0008_receipts_refuse_updates.py`). It compares values,
not the columns an `UPDATE` names, so `SET rowid = ...` is refused too. SQLite also
drops triggers without a warning when a migration rebuilds the table. If you add a
column to this table or alter one, create the SQLite trigger again in the same
migration, comparing the new column as well. `orchestration.test_receipt_trigger`
reads the trigger in the database and fails until you do.

### Output guardrails
Passwords, keys and logins are redacted from tool results before they re-enter the
model. Email addresses and phone numbers are not: the model reads them in what a
tool gives back and in its own earlier calls, so that "send that again" works.

**Which company gets them.** What people write, and what Kazi reads for them, goes
to the company that runs the model: the one you picked for the room, or with Auto the
install's standard one and, when that fails, another one that is set up (never OpenAI
by itself). With Auto a chat with a picture goes first to one that can see pictures, when
the standard one cannot. Summaries of a room are made by the install's standard model. Today these can be
Anthropic, DeepSeek, Hugging Face and OpenAI. The model menu in the chat says this.

**Who reads the record.** Kazi's record of its own calls is encrypted with the room's
key and is given back only in turns of the person who asked. The lines under a reply show
an address only when nobody else can read the room; the Activity page shows you your own
actions with their addresses, without secrets, and to nobody else. Nothing that holds an email address or
a phone number is added to the room's facts, and one that was saved there before is not read any
more. It is not deleted. A note in a room with other people asks first when it holds an address that nobody
there can read yet.

In what Kazi writes or says, the secrets that its rules know are always hidden. Addresses and numbers are
shown only when the person who asks is the only person in the room. In a room with
other people, or when Kazi cannot read who is there, they stay hidden and Kazi is
told to use names (`orchestration/reply_addresses.py`). The choice is made once per
turn. Someone who joins a room later can read its earlier replies. An approval card
shows the address that the call goes to, to everyone who sees the card.

A picture from another site in a reply is not loaded, so its address cannot carry
anything out. Tool errors
are clamped and flattened so raw upstream bodies never leak into the LLM's context.

Action receipts are cleaned of secrets before they are saved. They keep
addresses and phone numbers, so they still say who an action was for.

### Context budgets
Room context and conversation history are capped, and when they truncate, the
system emits an observable event instead of silently overflowing the window.

### Connector registry guardrails
Pip-installed (entry-point) connectors **cannot shadow** an action name owned by
a built-in connector — the conflicting registration is refused and logged. Any
catalog entry that violates the tool-schema contract is recorded and surfaced,
so a malformed connector can't silently redefine the tool surface.

### Governed shell sandbox
Shell reach (`run_command`) runs behind a deliberately dumb sidecar inside a
sandboxed container — non-root, read-only root filesystem, `--cap-drop=ALL`,
network off by default, memory/PID caps. The **sandbox is the boundary**; the
command classifier is UX and a tripwire: in a container, a command it misjudges is
still held by the sandbox. On the `open` profile there is no sandbox, so there a
misjudged command runs on the host. The exact rules for what the environment may touch are in the
[credential-scoping contract](contracts/credential-scoping.md).

What a command may see and write depends on the room's profile:

- **`standard`** runs in the container with a read-write `/workspace` and does
  not inherit the sidecar's environment.
- **`locked`** runs in the same container, but `/workspace` is mounted
  read-only: a command can read the room workspace and cannot create, change or
  delete anything in it.
- **`open`** runs directly on the sidecar host. It is given only a minimal
  allowlisted environment (`PATH`, a home and a temp directory, locale, and the
  variables `cmd.exe` needs). The sidecar's `.env` — provider keys, database and
  broker URLs, `DJANGO_SECRET_KEY`, `ENCRYPTION_KEY` and `SHELL_EXEC_TOKEN` — is
  never passed through the environment, and neither is any variable an
  operator added. `open` remains unsandboxed for the filesystem and network:
  a command runs as the sidecar's operating-system user and can read any file
  that user can read, including the `.env` file itself, and on Linux the
  environment the sidecar was started with (`/proc/<pid>/environ`). If you
  enable `open`, run the sidecar as a separate user that cannot read the Kazi
  checkout, start it without secrets in its environment, and use it on
  disposable boxes only.

## Where it lives

| Concern | File |
|---|---|
| Security policy | `Backend/orchestration/security_policy.py` |
| Risk gates & error handling | `Backend/orchestration/tool_executor.py` |
| Audit receipts | `Backend/orchestration/action_receipts.py` |
| Agent budget caps | `Backend/orchestration/agent_loop.py`, `user_preferences.py` |
| Connector guardrails | `Backend/orchestration/connector_registry.py` |
| Shell sandbox rules | `docs/contracts/credential-scoping.md` |

See the [contracts](contracts/README.md) for the exact shapes connectors must
respect.

## Being honest with you

Kazi is **early access**. Breaking changes are possible before v1.0. If you
find a vulnerability, don't file a public issue — follow the
[security policy](https://github.com/bedah-kym/kazi-core/blob/main/SECURITY.md)
so we can fix it quietly first.
