# Plan: #220 Kazi looks before it says done
Status: approved by Bedan: the plan on 2026-12-28, the protected patch on 2026-12-29 ("Apply")

## Goal
After a note, contact, reminder, voice note or skill draft is saved, Kazi reads the record, and the record decides what the model, the receipt and the chat say.

## Non-goals
- Checks for the itinerary and for workflows and schedules: step 2b, with the phone number field in the settings and the save of one settings section at a time.
- Checks for Gmail, WhatsApp and Telegram, and the guard against sending twice: step 4.
- Anything about what a shell command changed. Only its exit code counts.
- Repairing a save that is not there. Kazi says so, and the model or the person decides.

## Touches
- Paths: new `Backend/orchestration/effects.py`; `memory_tools.py`, `contact_tools.py`, `tool_calls.py`, `models.py`, `coordinator.py`, the voice and Telegram connectors, `workflows/promotion.py`, `workflows/activity_executors.py`; `chatbot/message_steps.py`, `kazi_voice.py`, `stream_protocol.py`, `stream_schema.py`, `stream_reducer.py`, `consumers.py`; `turn-store.js`, `turn-view.js`, `main.js`, `chat.css`.
- Protected paths? Yes: `action_catalog.py`, `agent_loop.py`, `base_connector.py`, `contracts.py`, `tool_router.py`. `tool_executor.py` does not change.
- Contracts: tool schema 1.1, connector execution 1.3, turn stream (two fields on `tool.result`, three on a saved step). All additive.
- Migration: `orchestration/0010`, one short text column with a default in the database, so a worker on the old code can still write rows.

## Risk class of any new action
None is added. Every check only reads. No `risk_level` changes.

## Approach
1. A catalog entry may say `mutates_state`, `reaches` and `postcondition`. The contract refuses a combination that cannot work.
2. A connector may answer `verify()`: yes, no, or cannot tell. Without one, its actions run exactly as before.
3. `effects.settle()` asks after a success, at most four looks in two seconds, and adds `effect` to the result: `verified`, `accepted`, `missing`, `failed` or `unknown`.
4. `missing` turns the result into an error that says it did not happen, so the row, the receipt and a second try all agree. `unknown` keeps the answer, says to look first, and an identical call is not run again, also when the tool gave no answer in time.
5. The word is written once with the call's row, goes out with `tool.result`, and comes back with the history.
6. The chat shows one line per save under the answer: what went wrong first and always open, then up to three in all. A failed try is replaced by a later one only where the target says the whole save, so two reminders with the same words are both shown. In a shared chat the page shows what it was about only to the person who asked; the live frame carries it to the room, as the steps' own summary already does.
7. Four small ones from the reviews of step 1: a reminder without a time asks, its `timestamp` is the person's own time, a demo send is no success, and a helper's call that was refused did not run. The note about a waiting approval names its id once.
8. A workflow step that only asked something back has failed, because nobody is there to answer. Before, it counted as done.
9. Two tools now say what they did not do: `save_contact` names the details that differ from a contact that is there already, and `update_note` refuses a priority that does not exist before it writes.

## What grows, what must hold
- One read per save when the record is there. None for anything else. The history still takes one query for a page.
- A check that breaks is never a yes or a no.
- A tool cannot give itself an effect.

## Verification (executable)
- `python Backend/manage.py test orchestration.test_effects chatbot.test_activity chatbot.test_stream_v2_tool_ledger chatbot.test_turn_store_js chatbot.test_today_page_v2`
- `python scripts/gate.py scripts/ledgers/<pr>-kazi-looks-first.json`
- A live check with a real model: a note, a reminder and a contact, a reload, and a second person in the room.
- Failure paths covered: the record is not there, holds other words, is in another room; the check breaks, is slow, or cannot tell; the tool itself says no or gives no answer in time.
- Injection corpus cases added: none; no text is read that was not read before.

## Rollback
Revert the PR. The column may stay: nothing else reads it.

## Open questions for the human
None.
