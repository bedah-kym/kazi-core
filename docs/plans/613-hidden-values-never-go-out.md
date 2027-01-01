# Plan: #613 a hidden value never goes out
Status: built. The maintainer called this fix urgent and approved the change to `agent_loop.py` on 2027-01-01.

## Goal
When Kazi emails or messages someone again, it uses the real address. It never sends or saves the text `[REDACTED EMAIL]` in its place.

## Why
Kazi's record of its earlier calls hides addresses, phone numbers and secrets, and shortens long texts. The model reads that record as its own earlier call and copies from it. In the live check of #631 (DeepSeek Flash), 3 of 4 repeats of an email had `[REDACTED EMAIL]` as the recipient. The person said yes, the stand-in mail service took it, and Kazi said that it was sent.

Only `save_contact` refuses such a value today (#612).

## Non-goals
- What the record hides stays hidden here. See "Later".
- No new question to the person.
- The shown text of a reply (`sent to [REDACTED EMAIL]`) does not change here.

## Approach
1. **Refuse the call before the person is asked.** In `_bucket_tool_calls`, next to the check for unreadable arguments. One place, so it also covers helpers.
   - It looks for the three marks for hidden values and for the marks of a shortened text (a long input, a long result, a long chat message), anywhere in the input.
   - It holds for every call that is not known to only read: sends, saves, notes, reminders, commands.
   - The model is told: "Not run: a value in this call is only the mark for something hidden or shortened in what you were shown. The person's own messages show the real value: use it from there, or look the contact up. Get a shortened text again from where it came. If that does not work, ask for it or leave it out."
   - The check comes before the approval card, so the person never sees a card with a mark as the recipient.
   - A shortened text belongs here: copied from the record, it would go out with "characters; omitted" in the middle. It is the same mistake and the same check.
   - The step shows as skipped, as an unreadable call does. The model can try again in the same turn.
2. **Say so in the record.** When a replayed call holds a mark, its result ends with one line: "[A hidden or shortened part of this call's input is only a mark in the record. Never copy it into a call.]" Records without a mark do not change, so they cost nothing.
3. **Exception:** the person wrote the mark in the current message, for example to ask about it. Then the call goes the normal way. This holds for a mark inside a text only. As an address (`to`, `phone_number` and so on), or as a whole value, a mark is refused also then. The steps of a workflow come as JSON text and are read as steps, so an address in them is an address: "You sent that to [REDACTED EMAIL], send it again" must not send it there again.

`save_contact` keeps its own check, for a run outside the loop.

## Later, not here
Decided by the maintainer on 2027-01-01, after this plan was written: emails and phone numbers show normally to the person (#632). The maintainer leans towards showing them to the model too; that is not decided. Each is a step of its own.
This plan does not block it. The marks are listed in one place. If the record stops hiding addresses, that mark no longer appears in it, and the check and the line in the record have nothing to do for it. They stay useful for secrets and shortened texts.

## Touches
- Protected: `orchestration/agent_loop.py` (one check, about 10 lines).
- Not protected: `orchestration/hidden_values.py` (new: the marks and the check), `chatbot/transcript.py` (the line in the record), `orchestration/effects.py` (looking up what a tool declares gets a name of its own), `orchestration/eval/loop_runner.py` (hands every argument on).
- No migration, no contract change, no new dependency.

## What changes for safety
- Stricter: a call that ran before with a mark in it is now refused.
- This also holds for a mark from a fresh tool result. Kazi hides addresses, numbers and secrets in every result (a web page, a command's output), except in a contact lookup. So "save that page as a note" is refused when the model copies the mark along. That is right: such a note would be damaged. The model is told that it may leave the value out.
- After a "yes" or a pause, the person's earlier message no longer counts as "the current message". A mark that they wrote there is refused in the steps that follow. They can write it again.
- A command that really searches for such a mark, in code or a log, is refused too, unless the person wrote it. Nobody can know what a command does, so this stays.
- A tool that does not say what it changes counts as one that can save. A connector's reading action should say `mutates_state: false`.
- Nothing asks less. `look_back` still runs first. Its answer for a copied input (#626, #631) stays as the second line.
- A call that was already waiting for a yes during the update is resumed without this check, as it was asked.
- `save_contact` used to answer with its own error. In the loop it is now skipped like the others, so one older test and its ledger line (#612, E46) follow. The rule is the same: nothing is saved.

## Bounds and invariants
- Grows: nothing. The check reads the input once.
- Must hold: no send or save leaves the loop with a mark that the person did not write.
- Timing: none.

## Verification
- Through the real loop, for each mark: a send, a note and a command with the mark do not run, nobody is asked, and the model gets the reason.
- The model then sends the real address in the same turn: it goes out once, after the usual question if one is due.
- A helper's call with a mark is refused too.
- A read with a mark runs. A person who wrote the mark gets a normal call.
- A tool result has an address in it: the note with the mark is refused, the note without it is saved.
- A record without a mark is replayed exactly as today.
- The eval runner stands between the loop and its gate. It now hands on every argument, with a test and the blocking eval run.
- Each new test is shown failing first. A ledger with one broken line per rule.
- Live check on laptop and phone with DeepSeek: an unclear email, then "send that again". The mail stand-in refuses a bad address, as a real service would. Four repeats, to compare with 3 of 4 wrong before: each time the address on the card and at the stand-in is Ann's, or Kazi asks for it. Once more with a long text that the record shortens.

### Live result, 2027-01-01 (DeepSeek Flash, stand-in mail service)
- Four repeats to Ann: 4 of 4 reached her real address. Before: 1 of 4.
- The check was needed three times, in two of the four repeats. Each time the model then sent to the real address in the same turn.
- The long text went out whole, all 505 characters, again to the same person and to a new one. The model did not copy the shortened text in this try, so that refusal is proven by the tests only.
- Second run, after the first review of the patch: three of four repeats went to the real address. Once Kazi asked for an address that was in the same message. The refusal now points to the person's messages first. After that, in four new rooms, no one was asked for the address again, and every mail that left went to the right one.
- A page with an address and a number, read with a command and saved as a note: the model left both out and said so. It did not copy the mark, so that refusal is proven by the loop test only.
- Still open, older and separate (#632): the small summary line at the bottom of the approval card hides the address (`_display_effects`). The card's own fields show it.

## Rollback
Revert the PR. Nothing is stored differently.
