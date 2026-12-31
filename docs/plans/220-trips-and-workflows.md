# Plan: #220 Kazi looks before it says done: trips, workflows and schedules
Status: approved by Bedan: the plan on 2026-12-28 (step 2b), the protected patch on 2026-12-29 ("Apply")

## Goal
After Kazi saves a trip, adds or removes an item, or hands work to a workflow or a schedule, it reads the record, and the record decides what the model, the receipt and the chat say.

## Non-goals
- The settings page: its own PR, without a protected file.
- How a workflow run ends. This looks only at whether the workflow, and for a schedule its trigger, is there.
- Checks for Gmail, WhatsApp and Telegram: step 4.

## Touches
- Paths: `orchestration/effects.py`, `orchestration/connectors/itinerary_connector.py`, `workflows/creation.py`, `turn-view.js`, `orchestration/test_effects.py`, and one moved anchor in ledger 546.
- Protected paths? Yes: `action_catalog.py` (three names in the list of checked actions) and `agent_loop.py` (the workflow handoff goes through `settle`, as the skill draft already does).
- Contracts, migrations, approvals, payments, secrets? None.

## Risk class of any new action
None is added. Every check only reads. No `risk_level` changes.

## Approach
1. One function builds the trip or item from the call. The save and the check both use it, so they cannot drift apart.
2. The check wants the same person's trip with the same values. A removal wants the item gone.
3. A workflow must exist and belong to the person. A schedule also needs an active workflow and a registered, active trigger with the same time and, when one was given, the same timezone.
4. An answer that names no workflow or no item is "not sure", never "done". So is a time that was given without `trigger_type: schedule`: the tool runs that workflow now, as before.
5. Found by the reviews: an item is not removed when the name that was given is not its name, or fits another item of the trip better. The refusal does not repeat the saved name, because only the trip view returns saved text. Before, only the number counted.

## What grows, what must hold
- One read per save when the record is there; at most four in two seconds when it is not.
- A check that breaks is never a yes or a no.

## Verification (executable)
- `python Backend/manage.py test orchestration.test_effects travel workflows.test_creation workflows.test_handoff_step_details`
- `python scripts/gate.py` on this PR's ledger.
- A live check with a real model: a trip, an item, a removal and a schedule.
- Failure paths covered: someone else's trip or workflow, other values, an item still there, a trigger that was never registered, another time or timezone, an answer that names nothing.

## Rollback
Revert the PR. Nothing is stored that older code cannot read.

## Open questions for the human
None.
