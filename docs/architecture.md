# Kazi Architecture

## Overview

Kazi is an agent-first runtime. When a user sends a message, it flows through
the chat consumer into the agent loop, which selects tools, executes them
through a governed executor, and returns the reply. The agent loop is the only
path for a chat turn.

To explore this interactively, open the [architecture explorer](architecture/explorer.html).
It shows the processes, the inside of the web worker, the agent loop and the shell
sidecar. It also plays common flows step by step: a chat turn, a shell approval, a
quota stop and resume, and a reminder.

```
Client (WebSocket / HTTP)
  |
  v
ChatConsumer (Django Channels)
  |
  v
Inbound door (saves the message and queues a Turn)
  |
  v
TurnRunner (one Turn at a time per person and room)
  |
  v
OrchestrationCoordinator (post-@Kazi routing)
  |
  v
ContextManager (memory assembly)
  |
  v
Agent Loop (ReAct: think -> act -> observe)
  |
  v
Tool Executor (capability + safety gates)
  |
  +--> Connectors (plugins — your code goes here)
  +--> Governed shell (run_command -> sandbox sidecar)
  +--> Ad-hoc workflow handoff (execute_adhoc_workflow)
```

## Core Components

### Agent Loop (`orchestration/agent_loop.py`)

The brain. Implements a ReAct (Reasoning + Acting) loop:

1. **Think** — LLM receives the conversation, context, and available tools
2. **Act** — LLM decides to call a tool (or respond directly)
3. **Observe** — Tool result comes back, LLM sees it
4. **Repeat** — Until the task is done or limits are hit

Every chat turn runs this loop; there is no planner, intent parser or second
routing pipeline to plan and act on the same message twice. A multi-step request
the agent composes is handed to `execute_adhoc_workflow`, which starts and runs
the ad-hoc workflow.

One bound ends a normal turn — a **work-token budget** the model can see:

- The turn's budget counts what the model generates plus the input it newly
  reads (new messages and tool results). The system prompt, tool list and
  history resent on every call are not work, so the bound (default 100k,
  `AGENT_TURN_TOKEN_BUDGET`) does not shrink as a conversation grows. A reply
  counts once, when it is written, and not again when the next call reads it.
- One reply can be as long as the model allows, up to `AGENT_REPLY_TOKENS_MAX`
  (32k), and no longer than what is left of the turn or of the person's hour (at
  their very end it can still be 4,096 tokens). When
  one of those two cuts it off, the text stays, a cut tool call is dropped, and
  the turn pauses as it does at the bound.
- The model is shown what is left on every call after the first, and can end a
  turn with "I need more budget to finish" (the `request_more_budget` tool). The
  user can then grant more in chat and the work resumes where it stopped.
- A delegated run gets a share of what its parent has left, not a fixed table.
- Hard runaway backstops remain, far above the bound: 10k iterations, 10k tool
  calls, a 30-minute wall clock, and a `AGENT_TURN_TOKEN_BUDGET_MAX` ceiling.
- 30 seconds per tool, 2 retries per failed call with exponential backoff and a
  per-service circuit breaker.

### OrchestrationCoordinator (`orchestration/coordinator.py`)

The routing facade that owns everything after `@Kazi` routing: directives,
pending confirmations (durable agent-loop approvals), the agent loop, and
general chat. The turn runner (`chatbot/turn_runner.py`) calls it with injected
async callbacks, so it has no Channels dependency of its own.

### Turn Record (`orchestration/turns.py`)

Every routed message gets one durable `orchestration.Turn` row with a stable
`turn_id`; an approval, budget or quota resume continues that same row
(`attempt` increments). A chat message is saved together with a `queued` Turn,
which the turn runner then claims as `running`. Several parts move a Turn (the
runner, the coordinator, the consumer and the reaper), always with one
compare-and-set: a writer that lost the race changes nothing. The process that
runs a Turn holds a lease on it and renews it. When a process dies, its lease
runs out and the reaper ends the Turn as `failed(lease_lost)`; paused rows are
untouched. States are coarse (`queued`,
`running`, `paused`, `committing`, plus the terminals `completed`, `failed`,
`cancelled`, `superseded`, `expired`). Every post-claim exception writes a
terminal state and re-raises, including `CancelledError`. `committing` becomes
`completed` only after the consumer saves the reply (otherwise
`failed(reply_not_saved)`). When a save or a send in it did not land and no
later call made up for it, it ends `failed(effect_missing)`,
`failed(effect_unknown)` or `failed(effect_failed)` instead, with its reply
kept (`orchestration/endings.py`). `pause_kind` says why a turn is paused, `end_reason`
and `partial` record how it ended, and `Message.turn` links the request and
replies to it. A response cut off at the model's output limit ends
`failed(length_limit)`; a tool call inside that response is never dispatched.
Transition telemetry carries ids, states, reasons and counts only — never tool
inputs or message text.

### Tool Executor (`orchestration/tool_executor.py`)

The gateway between the agent and connectors. Before executing any tool:

1. Resolves action aliases (e.g., "email" -> "send_email")
2. Checks the capability gate
3. Checks security policy (prompt injection, restricted params)
4. Sanitizes parameters
5. Routes to the correct connector
6. Turns a connector's exception into an error result

The agent loop checks the action's risk level before it calls the executor, and
gives each call 30 seconds.

### Governed Shell (`orchestration/shell_exec/`)

`run_command` reaches the host through a *deliberately dumb* sidecar
(`python Backend/manage.py run_shell_exec`, run as its own uvicorn process) that
holds no policy: it checks a shared token and runs the command in the room's
workspace. All policy lives in Kazi's orchestration layer. The orchestrator
fails closed: leaving `SHELL_EXEC_TOKEN` unset disables `run_command` entirely.

On the Docker profiles (`standard`, `locked`) the sidecar runs each command in a
container: non-root, read-only root filesystem, `--cap-drop=ALL`,
no-new-privileges, network off by default, with memory and PID caps. The `open`
profile uses a direct host subprocess instead.

Isolation profiles, resolved per room (override) else the global default:

| | `open` | `standard` (default) | `locked` |
|---|---|---|---|
| Backend | direct subprocess | Docker | Docker |
| Root filesystem | full | read-only | read-only |
| Network | full | off by default | none |

`open` is never the default and logs a loud boot warning — it runs unsandboxed
on the host, so only enable it on a disposable box. The per-room workspace
persists across commands, and a destructive command is snapshotted first so it
can be rolled back.

### Connector Registry (`orchestration/connector_registry.py`)

Auto-discovers connectors from:
1. Built-in connectors in `orchestration/connectors/`
2. Legacy hardcoded connectors (some defined in `orchestration/tool_router.py`)
3. Pip-installed packages with `kazi.connectors` entry points
4. Example connectors under `examples/connectors/` when demo mode is on

Entry-point connectors cannot shadow an action name owned by a built-in
connector — the conflicting registration is refused and logged.

### Security Policy (`orchestration/security_policy.py`)

Multi-layer protection:
- **Prompt injection detection** — regex patterns for common injection attempts
- **Parameter sanitization** — strips restricted keys (user_id, token, api_key, etc.)
- **Action blocking** — prevents high-risk actions when conditions aren't met
- **Room access validation** — ensures users can only act in their chatrooms

### Action Catalog (`orchestration/action_catalog.py`)

Single source of truth for all available actions. Each entry defines:
- Action name and aliases
- Parameter schema (types, required/optional)
- Risk level and confirmation policy
- Capability gate (permission required)

Connectors can dynamically register additional entries via `register_actions()`.

### Memory System

Three tiers:
1. **Hot context** (`chatbot/context_manager.py`) — the room's summary, topics, notes and facts. Recent messages are loaded separately, by `chatbot/history.py`
2. **Entity tracking** (`orchestration/memory_state.py`) — extracted entities, facts
3. **Persistent summaries** — long-term memory stored in the database

### LLM Client (`orchestration/llm_client.py`)

Provider-agnostic LLM interface with four providers:
- Anthropic Claude (primary; native Messages API with tool-calling)
- DeepSeek (OpenAI-compatible, full tool-calling via an Anthropic↔OpenAI adapter)
- Hugging Face Inference API (text-only fallback)
- OpenAI (Responses API, full tool-calling). It answers only when a room's model or `LLM_DEFAULT_PROVIDER` names it; it is never a silent fallback

Features: token budgeting, response caching, and automatic fallback between
providers. `create_message` / `stream_message` accept an explicit `provider` +
`model`; when neither is given, the operator's `LLM_DEFAULT_PROVIDER` answers
(first configured provider when unset) and the other configured providers, except
OpenAI, are fallbacks only if it errors. One shared `httpx.AsyncClient` per event loop is
reused across calls, with the per-call timeout passed on each request.

### Model Catalog & Selection (`orchestration/model_catalog.py`)

A frozen catalog of the models the chatroom picker offers, keyed `provider/model`
with a `fast` / `high` / `vision` tier. The agent loop applies a per-room override
(see the model selector dropdown) when one is set; otherwise the default
provider's own default model answers. The choice is stored on the room
(`Chatroom.model_pref`), so it survives a restart or a cache flush; the old
`model_pref:{room_id}` cache key is read once and carried over. There is no
keyword router — the harness does not guess a model from the message shape.

## Untrusted Text and Taint (`orchestration/agent_loop.py`)

Output from the shell (`run_command`), a web search, or a delegated run is
untrusted, and so is a picture that a model saw. When it enters a room the room is marked **tainted** for
`AGENT_TAINT_TTL_SECONDS` (default 900; `0` turns this clock off). While tainted, external-write and credential-scoped actions move up one
approval tier, so no stored rule can skip the ask, and a shell command that
needs egress asks again even for an approved host. A cache read failure counts
as tainted. Whatever the clock says, a turn starts tainted while an answer that
read untrusted text is among the messages the model gets, for everybody in the
room. The answer keeps that sign itself. Later answers that repeat its words do
not get it. Sub-agents inherit their parent's taint and acquire their own.
One exception (`orchestration/approved_before.py`): where emails already go out without asking,
a plain one (only `to`, `subject` and `text`, no link) still does when the same person said yes to
an email to each of its addresses in that room in the last 30 days.
The Telegram actions that send, edit or delete always ask in a tainted run. In an
untainted one they run without asking, unless something else holds them, such as a
stored "always" rule or the persona's limits.

A second rule does not depend on taint (`orchestration/ask_first.py`): once a
contact was looked up, in this turn or in the history the model was given, a call
that writes words into a note asks first when someone else can read the room. If
the people of the room cannot be read, it asks. A sub-agent cannot ask, so its
call is refused and the main conversation has to make it. The approval prompt
says which rule held the call.

Tool results reach the model as delimited `tool_result` data blocks, sanitized
of injection patterns and secrets before they enter context.

## Approvals and Receipts

A high-risk action (or an explicitly gated workflow step) pauses for a human
decision. Inside the agent loop the paused call is written to a room-scoped
`WorkflowApprovalRecord` (`kind=agent_loop`) that survives Redis eviction; a
durable workflow run writes the same record with `kind=workflow` and links it to
the execution. An approval reply must be the whole message — a reply that starts
with an approval word and then says something else cancels the pending action
instead of running it.

Sensitive actions write an append-only `ActionReceipt`: the action, its
sanitized parameters, the result, the status, and whether it is reversible, plus
the `approval_basis` that let a shell command run.

## Supporting Systems

### Real-Time Transport (`chatbot/consumers.py`)
Django Channels WebSocket consumer. Handles connection auth, encryption and
presence. `chatbot/inbound.py` saves each message, and the turn runner takes it
from there. A reply is shown while the model writes it, over the
[turn stream](contracts/turn-stream.md), which lets a client that lost its
connection pick the reply up again. With `KAZI_TOKEN_STREAMING=0` each step's text
arrives whole.

### Notifications (`notifications/`)
Unified notification system with in-app, email, and WhatsApp channels.
WebSocket push for real-time delivery.

### Payments (`payments/`)
Wallet, invoices, transaction history and a double-entry ledger. Off unless
`PAYMENTS_ENABLED` is set, because the IntaSend link for M-Pesa and cards does
not work yet (#535). While off, `payments/urls.py` answers 404 for every page but
the IntaSend callback, and the three payment connectors say they cannot serve, so
the registry drops their tools.

### Travel (`travel/`)
Trips the person saved, and the items in them: dates, places, prices and links.
Kazi does not search for travel or book it.

### Workflows (`workflows/`)
Durable multi-step workflow execution via Temporal. A workflow is a versioned
JSON definition; every change appends a `WorkflowVersion` and moves the version
pointer, and an execution records the version it started with, so a live
definition is never edited in place. Triggers are webhook, schedule or manual,
and a schedule is registered with the Temporal scheduler.

Runtime additions in the current cycle:
- Durable approval checkpoints for high-risk or explicitly gated steps
- Durable agent-loop approvals: high-risk tool pauses inside the ReAct loop write a room-scoped `WorkflowApprovalRecord` (kind=`agent_loop`) so they survive Redis eviction and are auditable
- Execution detail records with current step, waiting reason, receipts, and replay hints
- Operator controls for approve, reject, cancel, rerun, and schedule pause/resume
- Deferred-run watchdog state with backoff and dead-letter reasons

Typical operator flow:
1. Start a workflow through the workflow API
2. Inspect `WorkflowExecution` for `status`, `current_step`, and `pending_approval`
3. Approve or reject a waiting step
4. Review receipts and `result_summary`
5. Rerun from the failed step only when the remaining steps are replay-safe

### Skills, Routines and Standing Grants
A skill is a `SKILL.md` folder in a `staging` / `review` / `active` lifecycle;
only `active` skills are exposed, and the agent discovers and loads them with the
`list_skills` / `load_skill` meta-tools. A routine binds one to a schedule or
event and must answer the routine contract before it can be enabled. A standing
grant is scoped to a workflow version, a trigger and a capability, and lapses on
drift, failure spikes or expiry. Internal specialist handoffs run on the
`delegate_task` sub-agent machinery with one owner per stage and a budget cap.

## Data Flow Example

User sends: "What's the weather in Nairobi?"

```
1. ChatConsumer receives WebSocket message
2. OrchestrationCoordinator routes it (post-@Kazi) into the agent loop
3. ContextManager assembles conversation history + memory
4. Agent Loop starts:
   a. LLM sees: system prompt + context + tools + user message
   b. LLM responds: tool_use(get_weather, {"city": "Nairobi"})
   c. Tool Executor:
      - Resolves "get_weather" in action catalog
      - Capability + security checks pass (low risk, no injection)
      - Routes to WeatherConnector
   d. WeatherConnector calls OpenWeather API
   e. Result: {"status": "success", "data": {"temp": 22, ...}}
   f. LLM sees result, generates natural language response
   g. Agent Loop yields "done" event
5. ChatConsumer sends the reply to the client over the WebSocket
```

A request that touches the host — "check the disk usage" — takes the same loop
and calls `run_command` instead: the Tool Executor classifies the command, the
sidecar runs it in the sandbox, and the result returns into the loop as data.

## Key Design Principles

1. **Connectors are the extension point** — everything external goes through a connector, or the governed shell
2. **The sandbox is the boundary** — not the prompt; the classifier only reduces prompts
3. **One agent loop, one path** — a chat turn cannot be planned and acted on twice
4. **Security by default** — injection detection, param sanitization, confirmation gates
5. **Model agnostic** — swap LLM providers without changing application code
6. **Fail gracefully** — tool errors become conversation, not crashes
