# Plan: #551 a workflow started from the chat keeps the details of its steps
Status: approved in principle by Bedan on 2026-12-23 ("yes, go ahead with #551"); the protected patch was applied after "Apply"

## Goal
A step the model writes in `handoff_to_workflow` runs, and is approved, with the details the model wrote.

## Non-goals
- Workflows already saved without readable details are not changed (definitions are never edited in place).
- A wrong service is still refused, not corrected.
- The workflow builder keeps its stricter rules: it still asks for `params` and a service.

## Touches
- Paths: `Backend/workflows/runtime.py`, `utils.py`, `creation.py`, `capabilities.py`,
  `activity_executors.py`, `test_handoff_step_details.py`
- Protected paths? yes: `Backend/orchestration/agent_loop.py`, the description of the tool's `steps` field only
- Contracts, migrations, approvals, payments, secrets? No format changes. Approvals show details that were missing.

## Risk class of any new action
None. No new action, no risk level or approval rule changes.

## Approach
1. `own_step_names`, which every new workflow passes before it is saved, moves `parameters` to `params` and fills
   in a missing service from the action catalog. The run, its approval and its grants all read that saved step.
2. It refuses what would lose a detail: both keys with different content, details that are not an object, and a
   step that uses the result of itself or of a later step.
3. The tool's text names `params`, says to leave the service out, and says how a step uses an earlier result.

## Verification (executable)
- `python Backend/manage.py test workflows.test_handoff_step_details`, shown failing without the change
- Failure paths covered: both keys, text instead of an object, a later result, a wrong service
- Live: the request from the issue, with a real model, in the full app
- Injection corpus cases added: none, no new input reaches the model

## Rollback
Revert the PR. Workflows saved meanwhile use `params` and stay valid.

## Open questions for the human
None.
