# Plan: #362, #523, #528 — three decisions
Status: approved by Bedan on 2026-12-23 ("Go with recommendations")

## Goal
A dead cache denies room access without ending chats for good, a failed step stops its workflow, and Kazi never runs on a key it cannot keep.

## Non-goals
The refusal text in `tool_router.py`, a step that answers `needs_clarification`, and moving old installs' keys.

## Touches
- Protected: `security_policy.py` (room-access functions only), `workflow_planner.py` (inline run, failed-run message), `docker-compose.yml` (`user:` on the four Kazi services), `docs/contracts/turn-stream.md` (two sentences).
- Contracts: the two approved sentences. No migration, payment or approval change.

## Approach
1. A second cache alias, `access`: same Redis and keys, but it raises and gives up after 2 seconds. A raised error denies; a socket closes with 1011 instead of 4003. A cached answer lives 60 seconds.
2. A returned error raises inside the step, so it takes the path an exception already takes, including `on_error: continue`. `workflow.patched` keeps runs under way on their old path.
3. The first process creates a key file and the others read it. No saved key: a system check stops the start.

## Added on 2026-12-23, approved by Bedan ("make all five fixes")
- Protected: `.env.example` and `docker-compose.oci.yml` (`KAZI_RUN_AS`), `docker-compose.yml` (a network of its own for `voice`), `connectors/base_travel_connector.py` (#531), `agent_loop.py` (`_create_workflow_handoff` only).
- The voice network has no way out and is joined by the three services that can speak: `web`, `celery_worker`, `temporal_worker`.
- A travel search with `metadata.error` and no results is an error. A search that ran and found nothing now says so in `metadata.notice`, so it stays a success.
- The handoff asks for room access before it starts or schedules anything, and the queue asks again before a late start. The room is not passed to the steps: that would give a workflow's shell commands the room's approved websites.

## Verification (executable)
- `python scripts/gate.py scripts/ledgers/<pr>-approved-decisions.json`, the full suite in CI.
- A first start on a Linux folder owned by a normal user, with and without `KAZI_RUN_AS`.

## Rollback
Revert the PR. Nothing stored changes shape.
