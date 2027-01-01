# Plan: #632 people see emails and phone numbers
Status: 2027-01-01. Comes after #613 and before "Partly done" (#221). The maintainer has answered on shared rooms.

## Goal
When Kazi writes "sent to ann@example.com", the person reads exactly that, and not `[REDACTED EMAIL]`. Passwords, keys and codes stay hidden everywhere.

## Why
The maintainer, 2027-01-01: "most people would hate to see sent to [redacted] if the models already sees it who are we hiding it from? exclude passwords,keys and such but emails and such infor naah we can let users see".
In the live checks of #613, the model often wrote the real address and Kazi hid it on the way out. The approval card shows the address in its fields and hides it in its summary line (#632).

## Non-goals
- What the model sees (tool results, the record) does not change. That is a later step with its own plan.
- **The Activity page, the steps' one-line summaries and the line under a save.** All three read the saved record, and the record is hidden when it is saved. They can only show addresses when the record keeps them, so they move to that later step.
- No new question to the person. No labels on contacts (v0.9).

## What the person still sees until the later step
The model writes the mark itself when it only saw the mark: an address from a web page, or one from an earlier call in the record. This step shows what the model knows. It cannot show what the model never saw.

## Approach
1. **Kazi's replies.** One choice per turn, made in the loop: in a room with only the asker and Kazi, hide secrets only (`hide_secrets`: `redact_secrets` plus logins such as `name:password@host`, which only the rule for email addresses hid until now). Otherwise hide addresses too, as today.
   - The same choice goes to the live stream (`StreamRedactor` takes the function it hides with), to the saved reply and to the words of a voice note, so what is read live, saved and spoken agree.
   - Who is in the room is read as the note question does it (`ask_first`). If it cannot be read, addresses stay hidden.
   - It is read once, when the turn starts, and holds for the whole turn. So the live pieces always add up to the saved reply. Someone who joins during a turn can read all earlier messages anyway.
   - **Who the asker is when nobody asked just now.** A reply after a "yes" or after a pause has the asker of that turn. No reply of the agent loop starts by itself today. A workflow that runs on a schedule can post a voice note: there the asker is the workflow's owner, and the room is the chat that it was made in. If there is no asker or no room, addresses stay hidden.
   - Reminders post the person's own words as they are, today and after this.
   - **In a room with other people, Kazi names the person.** The model is told there, and only there: others read this; say who by name, never by address or number; if there is no name, say "to the address you gave". The hiding stays behind it as the wall: if the model writes an address anyway, it is hidden as today. Showing addresses to the model is not decided by this answer: it gets its own plan and question.
2. **The card's summary line (#632).** The card hides secrets only, in every room: its fields already show who it goes to, to everyone who sees the card.
   - The approval row stays as it is: plain text, with addresses hidden. Only the card gets its own text. This is in `stream_protocol.py`, which already gets the line before anything is hidden, so the protected file is not needed for it.

## Decided by the maintainer, 2027-01-01
Asked: "In a room with other people, may Kazi write emails and phone numbers in its replies?" The question also named the two promises below.
Answer: "keep them hidden the model can come up with a placeholder like their name eg email sent to ann not email sent to ann@example.com in team rooms that is. reason im deciding to unredact stuff is when we get to building a recall and a search tool redacted stuff will mean gaps in context for the model"
- In a room with other people: no address in a reply, and **the reply names the person: "Email sent to Ann"**, not a mark.
- The reason given is also about what the model sees: recall and search must not have gaps. That is the later step, which this answer now supports.

## For the release note
Someone who is added to a room later can read its earlier replies, also with the addresses in them. The dialog for adding someone already says it: "… will be able to read all earlier messages here."

## Promises that change
- Ledger 604, R24: "What the model writes in the chat keeps emails and phones blanked after a lookup." No longer true in a private room. The maintainer's answer covers it and is quoted in the PR; the line is then marked as retired and a new one says the same for shared rooms.
- Ledger 604, R26 (Activity panel) stays.
- Ledger 355, L07: no secret in the card's lines. That must hold. Its text also says that the card's lines are the row's. For addresses they now differ, and the same answer covers this too.
- `docs/security.md`, "Output guardrails": says that emails and phones are removed from replies. Follows in the same PR.
- `docs/contracts/turn-stream.md` says "redacted preview". Secrets are still removed, so it stays true. No patch.

## Touches
- Protected: `orchestration/agent_loop.py` (which function hides the reply; a few lines). Needs its own patch and "Apply".
- Not protected: `orchestration/reply_addresses.py` (new), `orchestration/stream_redaction.py`, `orchestration/token_stream.py`, `chatbot/stream_protocol.py`, `chatbot/kazi_voice.py`, `chatbot/turn_runner.py`, `orchestration/coordinator.py`, `orchestration/ask_first.py`, `orchestration/connectors/tts_connector.py`, `docs/security.md`.
- No migration, no new dependency.

## What changes for safety
- Looser, on purpose: in a private room, a reply shows addresses and numbers.
- Saved replies are encrypted like every message. They now hold the address, as the person's own messages do.
- The model reads its own earlier replies, so it now sees an address there that it wrote before. That helps with "email Ann again".
- **A web page tells the model to put an address into a picture or a link in its reply.** Today the address is removed from there too; in a private room it no longer is. Accepted: hiding was never a real wall here, because a model can write an address in another form.
  - A picture from another site does not load. The page replaces it with the text "[image from … not loaded]" (`kazi-render.js`), and the browser refuses it too (`img-src`, `tests/test_csp.py`). The first has no test of its own yet; this step adds one.
  - A link only sends something when the person clicks on it.
- Telemetry and logs keep no text of a reply, only counts. Saved replies are read only inside their room.

## Bounds and invariants
- Grows: nothing. A chat turn reads the room's people when it starts already and passes the answer on, so it costs no extra trip or query.
- Must hold: no secret in any reply, card, voice note or stream piece, in any room. No address in Kazi's reply in a shared room.
- Must hold: the live pieces add up to the saved reply, as today.
- Timing: none. The choice is made once per turn.

## Verification
- Through the real coordinator: a private room shows the address live, saved and after a reload. A shared room hides it in all three. A failed lookup of the people hides it.
- The line about names is in the prompt of a shared room and not in that of a private one.
- Every secret sample of today, run through the new path in a private room: nothing gets out, also when it is split over pieces at every place, and next to an address.
- The card: real address in the summary line, secrets gone, the row in the database unchanged.
- A voice note says what the reply shows. One from a scheduled workflow follows its owner and the chat it was made in; with no owner or no chat, it hides.
- A reply with a picture from another site, with an address in its link: the page shows the text and loads nothing.
- Each new test fails first. A ledger with one broken line per rule.
- Live on laptop and phone with DeepSeek: "email Ann" alone with Kazi, the same in a room with a second person (the reply says "Ann" and shows no mark), a reply with a password in it. Pictures of each.

## Rollback
Revert the PR. Replies that were saved with an address keep it.
