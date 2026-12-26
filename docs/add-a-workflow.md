# Add a Workflow

The third developer flow. A workflow is a JSON document that
sequences connector actions, marks which ones need human approval,
and declares which ones are safe to replay.

## What a workflow is

A `UserWorkflow` row whose `definition` field is a JSON object with
this shape (see also
[`examples/workflows/follow_up_email/workflow.json`](https://github.com/bedah-kym/kazi-core/blob/main/examples/workflows/follow_up_email/workflow.json)):

```json
{
  "name": "Follow-up email demo",
  "description": "Send Alex a follow-up about tomorrow's meeting.",
  "version": "1.0.0",
  "steps": [
    {
      "id": "draft_follow_up",
      "service": "echo",
      "action": "echo",
      "params": {"message": "Drafting..."},
      "safe_to_replay": true
    },
    {
      "id": "send_follow_up",
      "service": "echo",
      "action": "echo",
      "params": {"message": "Sending..."},
      "requires_approval": true,
      "safe_to_replay": false,
      "depends_on": ["draft_follow_up"]
    }
  ],
  "triggers": [{"type": "manual"}]
}
```

## Step fields

| Field | Required | Notes |
|---|---|---|
| `id` | yes | Unique within the workflow. The trace, approvals, and rerun all reference steps by id. |
| `service` | yes | The connector service name. Usually matches the connector's `name`. |
| `action` | yes | The action this step calls. Must exist in the action catalog (declared by some connector's `get_action_catalog_entries()`). |
| `params` | yes | Parameters passed to the connector. Templating with `{{ previous_step.field }}` is supported. |
| `requires_approval` | no | If `true`, the step pauses for human approval before running. Defaults to `false`; high-risk actions always pause regardless. |
| `safe_to_replay` | no | If `true`, the rerun control allows starting from this step without `force=True`. Defaults follow the action's `replay_safe` declaration. See [replay safety](contracts/replay-safety.md). |
| `approval_timeout_minutes` | no | How long to wait for approval. Defaults to 60. |
| `on_timeout` | no | What to do if approval expires: `cancel`, `continue`, `fail`. Defaults to `cancel`. |
| `timeout_seconds` | no | Per-step execution timeout. Defaults to 300. |
| `max_attempts` | no | Retry count on transient errors. Defaults to 3. |
| `on_error` | no | What to do when the step fails, whether it raises or returns an error: `stop` (the default) ends the run as `failed`; `continue` goes on to the next step. A returned error is not tried again. |
| `depends_on` | no | List of step ids whose results this step needs. Steps run in the order written; a step stops with an error when a listed step has not run or returned an error. A dependency cycle is rejected when the definition is validated. |
| `condition` | no | A comparison of earlier results, for example `weather.status == 'success'`. The step is skipped when it is not true. It cannot call functions. |

## How to add one

### Option 1 — Seed from a JSON file (the demo path)

Drop a file under `examples/workflows/<name>/workflow.json`. Then
seed it into the database with a one-shot management command:

```bash
python Backend/manage.py seed_demo_workflow --user <username>
```

The command lives at
`Backend/workflows/management/commands/seed_demo_workflow.py` and is
the model to copy for your own seeders. It is idempotent
(`get_or_create(user, name)`), and when the JSON definition has changed
it appends a new definition version rather than editing the live one
in place.

### Option 2 — Construct directly

```python
from django.contrib.auth import get_user_model
from workflows.models import UserWorkflow

User = get_user_model()
user = User.objects.get(username="alex")

UserWorkflow.objects.create(
    user=user,
    name="Send follow-up email",
    description="What it does in one sentence.",
    definition={
        "name": "Send follow-up email",
        "version": "1.0.0",
        "steps": [...],
        "triggers": [{"type": "manual"}],
    },
)
```

### Option 3 — Let the agent compose one

When a user asks the agent to do something multi-step, the agent loop
builds a workflow definition and hands it to
[`execute_adhoc_workflow`](https://github.com/bedah-kym/kazi-core/blob/main/Backend/orchestration/workflow_planner.py),
which creates the workflow row and runs it. You don't need to write the
JSON by hand for ad-hoc requests — this is the path most chat-driven
workflows take.

## Triggering a run

Once the workflow exists in the DB:

```bash
curl -X POST http://localhost:8000/api/workflows/<workflow_id>/run/ \
  -H "Content-Type: application/json" \
  -d '{"trigger_data": {}}'
```

Returns `{"status": "started", "execution_id": <id>}`. From there,
[operate-a-workflow.md](operate-a-workflow.md) takes over.

## Templating params from previous steps

A param value can reference a prior step's output:

```json
"params": {
  "to": "{{ lookup_contact.email }}",
  "subject": "Following up on tomorrow"
}
```

The runtime resolves the template just before this step runs. Nothing
reorders steps for you: a reference to a step that was skipped, or to
something a failed step did not give back, resolves to nothing (to empty
text inside a longer text). List the step in `depends_on` so the run
stops with an error instead.

## What is refused before a workflow is saved

A workflow made in the chat or with the builder is not saved, and the
reason is given, when a step:

- is not an object, or has a `condition` that cannot be read;
- uses the name of a later step, of itself, or of no step at all, in its
  `params`, `condition`, `depends_on` or `idempotency_key_source`. What
  the run itself knows can always be used: `trigger`, `workflow`,
  `user_id`, `room_id`, `execution_id` and `preferences`.

A scheduled workflow, and any workflow made with the builder, is also
refused when a step's action cannot be a workflow step (notes, skills,
delegation and Telegram actions cannot), does not belong to the named
`service`, is not set up on this install, or misses a detail the tool
marks as required. A workflow that runs at once is not checked for these:
the step reports what goes wrong when it runs.

Rows created directly or with a seed command skip these checks.

## Scheduled and event workflows are routines

A workflow with a `schedule` or `webhook` trigger must answer the
routine questions before it can be enabled. The answers ride in
`definition.routine`:

```json
"routine": {
  "owner": "ops room",
  "inputs": ["backup host"],
  "output": "Friday backup summary email",
  "approval_boundary": ["send", "purchase", "delete", "publish", "production_change"],
  "no_data_policy": "Refuse and report when the backup log is missing or stale.",
  "partial_completion": "Report partial results in the ops room.",
  "idempotency": "execution"
}
```

Rules:

- A schedule/webhook draft missing `no_data_policy` (or any other
  required answer) is refused at enable time: `validate_routine_contract`
  in `Backend/workflows/routine.py`.
- A routine cannot run under a standing grant until a **test run**
  passes for the current definition version. Run one with
  `workflows.test_run.run_test_run(workflow)`: replay-safe steps execute
  for real, side-effect steps are stubbed, and the run records inputs,
  output preview, audit trail, approval stop point and failure states on
  `WorkflowTestRun`.
- After a long absence Kazi asks once whether routines should keep
  running. No answer inside the prompt window pauses them
  (`ROUTINE_ABSENCE_IDLE_DAYS`, `ROUTINE_ABSENCE_PROMPT_WINDOW_DAYS`).
- The last `ROUTINE_HISTORY_LIMIT` runs (default 20) are visible on the
  workflow's run history page.

## Definition versioning

A live `UserWorkflow.definition` is never edited in place. Every change
goes through `workflows.versioning.create_workflow_version`, which
appends a `WorkflowVersion` row and moves the workflow's
`definition_version` pointer. Executions record the version they
started with, so a new version never reshapes a running run, and the
ops UI can diff two versions.

## Common mistakes

- **Step `id`s that aren't unique.** Approval and rerun fall over
  silently — both target the first matching step.
- **`requires_approval: true` on a low-risk step.** Annoying, not
  dangerous. The runtime pauses but the operator should reject it as
  unnecessary friction; consider marking the step low-risk instead.
- **`safe_to_replay: true` on a step without an idempotency key.**
  Rerun produces double side effects. The
  [replay-safety contract](contracts/replay-safety.md) covers how to
  pair this with `resolve_step_idempotency_key`.
- **Forgetting `depends_on`.** Steps run in the order written and
  nothing infers dependencies from parameter references. Without
  `depends_on`, a step runs even when the step it reads from was skipped,
  or failed with `on_error: continue`.

## Next

- [`operate-a-workflow.md`](operate-a-workflow.md) — drive a run
  through the human-gated loop and the trace CLI.
- [`contracts/`](contracts/README.md) — the runtime contracts every
  workflow author works against.
- [`examples/workflows/follow_up_email/`](https://github.com/bedah-kym/kazi-core/tree/main/examples/workflows/follow_up_email/) — the canonical demo.
