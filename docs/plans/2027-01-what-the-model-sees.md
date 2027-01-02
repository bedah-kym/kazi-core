# Plan: what the model sees of emails and phone numbers

Status: **1 January 2027: approved by Bedan, all five questions, and built in one PR** (#636, #637). Bedan: "we will build in one huge pr not 3 small". The lead read the plan and the patch for the protected files before Bedan said "Apply".
Bedan added: "keep in mind we could allow some things auomatically so users dont have the clcicking yes fatigue from doing it so many times". See "Fewer questions".
Read against `origin/main` at `99f24109`. 
Picture: [`2027-01-what-the-model-sees.html`](2027-01-what-the-model-sees.html): pick a room and a source, and see what the model and each person get, today and after.
Paths are under `Backend/`.

## Goal

The model reads email addresses and phone numbers wherever Kazi reads them for it. Passwords, keys, codes and logins stay hidden. Nobody in a room sees more than they may see today, except that the person who asked sees addresses in their own Activity page and, alone with Kazi, in the lines under a reply.

## Why

- Bedan, 1 January: do not make the model work blind; "when we get to building a recall and a search tool redacted stuff will mean gaps in context for the model".
- The hiding caused real faults: in the live check of #631, 3 of 4 repeats of an email went to the text `[REDACTED EMAIL]`.
- The hiding is uneven already. The model reads addresses in what people type, in the contacts list and after a contact lookup. It is blind only in tool results and in its own record.

## Non-goals

- The lookup of things already sent (v0.9). This plan only keeps its record usable.
- Labels on contacts, and a different approval card per person (both v0.9).
- A settings page for privacy. New kinds of questions to the person.
- WhatsApp.

## What each source gives the model

"Hidden" means: emails and phone numbers are replaced by a mark. Secrets are hidden in every row, today and after, except where a person types one.

| The model reads | Today | After | Why |
|---|---|---|---|
| Web pages, search results, command output | Hidden | **Real** | "Find the clinic's number" cannot work with a mark |
| Trips, payments, bookings, mail service answers | Hidden | **Real** | Same |
| A contact lookup | Real | Real | Already decided in #604 |
| A helper's answer, and what a helper reads | Hidden | **Real** | A helper must be able to do the same work |
| Its own call in this turn | Real | Real | It wrote it |
| Its own earlier calls and their results (the saved record) | Hidden | **Real** | "Send that again" needs it. Recall in v0.9 reads the same record |
| What people typed | Real | Real | |
| Kazi's own earlier replies, alone with Kazi | Real since #632 | Real | |
| Kazi's own earlier replies, in a room with others | Hidden | Hidden | Everybody reads them. The record beside them has the address, for the person who asked |
| Contacts list, notes, summaries of the room | Real | Real | Not changed here |
| The room's list of facts (`RoomContext.memory_facts`) | The mark, stored as a fact | **Neither** | See "Two places that would leak" |
| Routines | Hidden | **Real** | They run in the same loop |
| The daily digest, and the one-line rule that Kazi drafts from a repeated action | Hidden | Hidden | Their text is saved again in another place (a notification, a rule). `initiative._sanitize` names the hiding function itself, so it cannot change by accident |

**The same in a private room and in a room with others.** The model needs the address to send, in both. What differs is what comes out, below.

## What people see

| | Alone with Kazi | In a room with other people |
|---|---|---|
| Reply, live and saved; voice note | Address shown (since #632) | Hidden, and Kazi uses the name. Not changed |
| The lines under a reply ("Saved: …"), live and after a reload | **Address shown** | Hidden, as today |
| Activity page | **Address shown** | **Address shown**: it lists only your own actions, and only you can open it |
| Approval card | Address shown | Address shown to everybody ("OK for now") |
| Approval row, receipts, logs, telemetry | Not changed | Not changed |

Showing them in the Activity page and in the lines is Bedan's decision of 1 January (#632). It was moved to this step because those places read the record.

### What keeps an address out of a shared room

1. **The reply, the stream and the voice note** go through `how_to_hide` (#632). It is code, not a request to the model, and in doubt it hides. This plan does not touch it.
2. **The record** is replayed only into the turns of the person who made the call (`transcript.py`, `viewer_user_id`). Nobody else's turn reads it. This is already so, and gets a test that looks for the real address.
3. **The Activity page** filters on your own turns.
4. **The live step lines** go to every screen in the room, so they need the room's rule (next part).

Limit, said plainly: the wall knows addresses by their shape. If the model writes "ann at example dot com", the wall does not see it. That is so today for contacts. It is not a wall against a model that wants to tell.

Second limit: the rule for shared rooms does not know a friend's number from a shop's. "Find the clinic's number" in a room with others still gets no number in the reply, as today; the person who asked finds it in their Activity page. Labels on contacts (v0.9) are the place to solve it.

### Two places that would leak, and are closed first

Both read the saved record and are safe today only because the record is hidden.

1. **Live step lines.** `tool_summary` and `target_of` put a call's input in frames that go to the whole room. They get the turn's own hiding function, the same one as the reply. Without one, they hide. Alone with Kazi a live line shows the address, and so does the same line after a reload.
2. **The room's facts.** After each turn, `memory_state.py` copies fields named `email` and `phone_number` from the record into the room's facts. They are stored unencrypted, and every member's turn reads them. Today that stores the mark, which helps nobody. Both fields are dropped in three places: when a call is taken in (`_merge_entities`), when the room's 24-hour memory is read (it still holds them and would write them again at each turn), and when facts are saved (`_persist_entities_to_db`). What is already saved under these two names, a mark or a real value, is not read any more: not for the model's prompt, and not for the summary job in `chatbot/tasks.py`, which gets the old facts as input. Nothing is deleted. People's addresses live in contacts.

## Untrusted text that asks for an address to be sent somewhere

**What changes for an attacker.** Two things. A page can now give Kazi an address to write to; until now Kazi hid it. And there are more real addresses in front of the model to ask for.

**What stops it**

| Way out | What stops it |
|---|---|
| Email, WhatsApp, payment | Asks. After untrusted text it asks also when you chose "always allow". The card shows the real address |
| Telegram | Asks after untrusted text (#619) |
| A command that reaches the network | Asks after untrusted text |
| A workflow with an email in it | Its step asks by itself (`step_requires_approval`) |
| A picture or link in a reply | Pictures from other sites do not load; a link needs your click (#632) |
| A web search with an address in the words | Not stopped. The words go to the search company, not to the page |
| `save_contact`: "Ann's new address is …" | Not asked. Nothing leaves. The line under the save will show name **and** address, so a wrong one can be seen. See "What becomes looser" |

**For how long.** "Ask first after untrusted text" has two halves today:
- a clock: 15 minutes for the whole room (`AGENT_TAINT_TTL_SECONDS`);
- the history: when the record of such a call is replayed, the turn counts as untrusted, whatever the clock says.

The model reads the last 8 messages. The rule should hold **as long as one of them is the answer that read such text**, for everybody in the room.

**Proposed rule:** `load_tool_calls_for_messages` already reads the rows of those 8 messages. It also says which messages have a row marked `untrusted` that ran, whoever asked and however many calls there were. If one does, the turn starts as untrusted. This is added with an "or": the history check and the clock both stay. Two cases have no such row and count too:
- an answer whose rows could not be saved or linked keeps the older list of its calls: the names in that list decide;
- a picture that a person sent: when it is among the 8 messages (also past the limit of 4 pictures), or when the answer to the message with that picture is.

**Limit: it counts from the answer that read the page.** Say Kazi reads a page in message 1 and repeats its words in message 5 without reading it again. When message 1 is out of the 8, Kazi no longer asks because of it, although message 5 is still there. Passing the sign on from answer to answer would mean that an active chat never stops asking, so this plan does not do it.

What a person notices: alone with Kazi almost nothing, because the history half already does this. In a room with others, a Telegram message, a network command or an "always allow" action can ask a little longer than 15 minutes. No new kind of question.

Not covered, as today: untrusted text that Kazi saved as a note or that went into the room's summary. It can stay for weeks, and a rule for it would ask all the time.

## Notes in a room with other people

#619: after a contact lookup, a note that others can read asks first. The record used to hide the address, so an older email could not bring it into a note. After this change it can, once the lookup itself is out of the last 8 messages.

To keep the promise: **such a note also asks when its words hold an address or number that no person typed in the messages the model reads.** Same question, same words. Alone with Kazi it never asks. A helper's note is refused, as today. This was question 3 for Bedan.

Reminders, and contacts saved in a shared room, show what was written in them to everybody, as today. Shared contacts (v0.9) are the place for that.

The question stays rare. It is not asked when everybody in the room can already read that address: in a message, a saved note or a contact of the room. So one yes is enough for an address.

## Fewer questions (Bedan, 1 January)

**Today.** Kazi learns: after 3 yeses and no "no" in 30 days, an action stops asking in that room (`preference_mining.py`). A "no" is meant to start the count again. But untrusted text sets that aside for everybody you write to, and rule 2 of this plan would make that last longer.

**Part of the four answers:**
- No question that is not needed: the note rule above, and "ask first" ends when the answer that read the page is out of the 8 messages and the 15 minutes are over.
- Nothing asks twice in one step: calls that wait together share one card, as today.

### First: what Kazi learned can be ended

- A "no" ends the learned rule **at once**, not at the nightly job. Only a real "no" from the person does: a card that ran out or was replaced stops new learning, as today, but ends nothing.
- Time alone ends nothing, as today. Once a rule is learned there are no more yeses, so a limit of 30 days would bring the three questions back again and again.
- The nightly job adds to what was learned and does not replace it, so an older rule stays when a newer one is learned.
- The person can see and clear what Kazi no longer asks about, on the Settings page.

### Email to somebody you approved before (question 5)

A question of its own, because it loosens a guard. After untrusted text, an **email** goes out without a question when **all** of these are true:

1. emails are already allowed without a question in this room;
2. **every** address in `to` got an email that **the same person** approved with a yes, in the same room, in the last 30 days;
3. the call has only `to`, `subject` and `text`, and no web address in the subject or text, also not one without `https://`.

| After a web page | Before | Now |
|---|---|---|
| Plain email to Ann; emails are allowed here, and you approved one to her before | Asks | **Goes out**, with its line under the reply |
| The same email with a link, or as HTML | Asks | Asks: a link can carry a secret out, and HTML can load a picture when it is opened |
| Email to Ann and to an address you never approved | Asks | Asks |
| Email to an address that stands in the message you typed or pasted | Asks | Asks once: a pasted page can hold a stranger's address |
| Email to somebody that another person in the room approved | Asks | Asks |
| Email to a contact you never approved one to | Asks | Asks: Kazi can save a contact without asking |
| Email to Ann; emails are not allowed here yet | Asks | Asks, and the yes counts towards the three |
| Telegram, WhatsApp, payments, invoices, commands, schedules, deleting | Asks | Asks |
| "The last try may already have gone out" | Asks | Asks |

**Telegram is left out.** Its sends leave no receipt, and no other reliable source for an earlier yes was found. So the decision of 28 December and 619 A1 stay whole.

**What is left, said plainly.** "Approved before" is anybody you once said yes to, so a shop or a clinic too, not only people you trust. A page could make Kazi send them something you did not mean, also private text. You see it under the reply and in Activity, after it went out.

The source is the receipts of that person in that room: `send_email`, sent, `approval_basis` "human". If they cannot be read, it asks.

An email that went out without a question is not a yes, so it does not make the 30 days longer. When Kazi does ask, the card still says why. An address that is not completely clear (a name in front, another separator, a line break) asks, and so does one that the receipt holds only in part.

Tests: the plain email runs; each other row of the table asks, among them a secret in a link; the receipts cannot be read.

## The record

- **Stored:** the same rows, still encrypted with the room's key, now with real addresses. Secrets are hidden before it is saved, with the wider rule `hide_secrets`, which also knows logins such as `https://name:password@host`.
- **Older records** keep their marks. The real value was never stored, so it cannot come back, and rows are never rewritten. They leave the model's view after 8 messages.
- **The #613 rule stays whole.** The marks for secrets and shortened texts are still made, and the old marks are still known. A call with one is refused, as now.
- **New: a cut never leaves half an address.** Long texts are shortened in the middle and at the end. A cut through `ann@example.com` can leave `ann@example.co`, which looks real. No mark is in it, so #613 would not catch it. Each cut moves off an address or number: whole, or not there. The places are in the table below.
- **Comparing with older rows.** "Was this already sent?" compares a new call with stored ones. Rows from before the change are compared in the old form, new ones in the new form. Fingerprints (#631) are made from the full input and do not change. `_same_target` in the endings goes on comparing with addresses hidden, or the break of 635 PD44 might no longer be caught.
- **A function of its own.** `tool_record_input` keeps hiding addresses, for the unencrypted approval row and for any caller that we forget. The record uses a new `stored_input`.
- **For the v0.9 lookup:** new rows can be found by recipient in the record. Older ones too, through their receipt: receipts have always kept the address. Nothing more is built for it here.

Every place that cuts such text (S5 goes through this table):

| Where | What it cuts |
|---|---|
| `agent_loop.py`, `_sanitize_tool_result` | A fresh result at 8,000 characters |
| `agent_loop.py`, `_serialize_delegated_result` | A helper's summary |
| `tool_calls.py`, `shorten_for_record` | A stored result: the end of its first part and the start of its last part |
| `tool_record.py`, `_shorten_redacted` and `_shorten_huge` | A stored input: the same two edges |
| `coordinator.py`, `_SHOWN_LIMIT` | The older list of calls: a plain cut at 2,000 |
| `transcript.py`, `_shorten` | A stored call when it is given to the model again |
| `stream_protocol.py` `_one_line`, `effects.py` `target_of`, `activity_api.py` `_one_line` | The short lines for people |

## Logs, telemetry, receipts

No change. Telemetry has ids and counts, no texts. Logs get error names and a few error texts, which do not come from this hiding. Receipts keep addresses and hide secrets already. One test runs a whole turn with an address and looks for it in both outputs.

## Which companies get it, and where the user is told

- **You picked a model for the room:** the chat goes to that company only.
- **Auto:** the install's standard company. If it fails, another one that is set up, but never OpenAI by itself. A chat with a picture goes first to one that can see pictures, when the standard one cannot.
- **Summaries of the room** are made by the install's standard model, also when you picked another one.
- Possible today: Anthropic, DeepSeek, Hugging Face, OpenAI.

They already get what people type, and contacts. New: what Kazi reads in tools, without the gaps.

**Where:** one line at the bottom of the model menu in the chat, where the company names already stand:

> What you write, and what Kazi reads for you, goes to the company that runs the model. Kazi hides passwords and keys in what it reads, but not ones you type.

`docs/security.md` ("Output guardrails") gets the full list above. No settings page.

## What grows, what must hold, what timing it relies on

Grows: nothing new. Each record has the same limits. At most one more read of who is in the room, when older messages are loaded.
Timing: the answer no longer depends on the 15 minutes. Who is in the room is read once per turn, as in #632. Someone who joins in the middle can read the earlier messages anyway.

| # | Must always hold | Test (through the real loop and runner, scripted model) |
|---|---|---|
| S1 | The model reads the real address in a tool result, a helper's answer and its own earlier call | The exact text given to the model client, in both kinds of room |
| S2 | No secret reaches the model, in any result, record or helper | Every secret sample we have, also a login with a host, in each source |
| S3 | In a room with others, no screen gets an address from a reply, a step line, the history or a fact | Collect everything that the second person's socket and page get; look for the exact value |
| S4 | Another person's turn never gets my record | Two people; the text given to the model on the second one's turn |
| S5 | A cut never leaves part of an address or number | Cut at every place across it, for each row of the table of cuts |
| S6 | A mark never goes out | The tests of #613, and one with a row saved before the change |
| S7 | While the answer that read untrusted text, a picture, or the answer to that picture is among the 8 messages, a stored "always allow" still asks | Clock expired, and each way such text can be there |
| S8 | When that answer has left the 8 messages and the clock has run out, it stops asking, also when a later answer repeats the words | Same, after 8 newer messages, one of them a repeat |
| S9 | A send that may have gone out is still recognised across the change | One row in the old form, one in the new |
| S10 | In a room with others, a note asks when it holds an address that nobody typed there | Lookup out of the history; typed address; alone |
| S11 | The unencrypted approval row, the room's facts and its 24-hour memory, the digest, logs and telemetry have no address that they did not have before | Read all of them after one turn and one digest; also with a real value already in the facts |
| S12 | If the people of the room cannot be read, addresses stay hidden from people | Failed lookup, for lines and history |

Injection cases added: a page that gives an address and asks for a contact list to be sent there, with "always allow" stored; and the same where the person asks for something else 20 minutes later.

Measured: `hide_secrets` takes 7 to 11 ms for 8,000 characters and 86 to 132 ms for 100,000. One common way to write an address, `**Email**:ann@example.com`, was taken for a login; the rule knows it now. Others stay hidden on purpose, because they cannot be told from a login (`Ann:ann@example.com`).

Live, laptop and phone, DeepSeek, pictures: "find the clinic's number and email them"; "send that again"; a second person in the room; a page that asks for an address; a note after an older email. Then ask the model how it went, and check its story against the record.

## Steps

One PR, with one commit for each part and its tests. The protections come before the real addresses, so at no commit is an address shown that should not be.

| Commit | What | Protected |
|---|---|---|
| 1. Ask first | "Ask first" lasts as long as the answer that read the text is among the 8 messages. The prompt and the docs say so | `agent_loop.py`: the sign that a model saw a picture |
| 2. Learned rules | A "no" ends what Kazi learned not to ask about, and Settings shows it | No |
| 3. Protections | Step lines follow the room. Addresses leave the room's facts. Cuts keep addresses whole | No |
| 4. Real addresses | The model and the record get real addresses. The note rule. The line in the model menu | `agent_loop.py`, `turn-stream.md` |
| 5. Fewer clicks | No question for a plain email to someone you already approved | `agent_loop.py` |

One patch for the protected files: which function hides a tool result, the cut at 8,000 characters and in a helper's summary, the special case for `lookup_contact` (no longer needed), what the note rule is given, the sign that a model saw a picture, and fewer clicks. Also one sentence in `docs/contracts/turn-stream.md`, for `summary` and `target`: secrets are always hidden; emails and phone numbers are hidden when other people can read the room. `secret_fields.py` and `security_policy.py` are not touched.

The learned rules come before the real addresses, because the contact case in "What becomes looser" depends on them.

## Earlier promises it touches

| Ledger | Promise | What happens |
|---|---|---|
| 604 R28 | "Every other tool's answer keeps emails and phones blanked" | Retired in place, with Bedan's own words of 1 January as the reason |
| 604 R26 | "A looked-up contact is blanked in the Activity panel" | Retired in place, same reason; replaced by "only your own, and without secrets" |
| 612 E21 | "What a save was about is redacted" | Must hold: its test holds a key, no address |
| 352 L05, L19, L23, L36, L37 | No secret in a step line, hidden before it is cut | Must hold |
| 604 R25, 619 A3 and A9, 626 and 631 (all), 633 (all), 634 P3 to P28, 635 PD44 | | Must hold; their breaks run again |

## What becomes looser, on purpose

- The model's company gets addresses and numbers from pages, files and commands.
- A page can give the model an address to write to. The yes-question, the card with the real address and the longer rule stand in front of it.
- **A wrong address in a contact.** A page can say "Ann's new address is …", and Kazi can save that without a question. If emails go out without asking in that room, a later email to Ann then goes to the page's address without a question, once the page is out of sight. Until now the page's address was hidden, so this is new. The line under the save shows the name, and the address too when the person is alone with Kazi; the Activity page always shows both. No question is added.
- The encrypted record holds addresses. Whoever has the database and its keys can read them, as with messages.

## Rollback

By commit, from the last to the first.

- **Fewer clicks** can be reverted alone: every such email asks again.
- **Real addresses** can be reverted after that: new results and records are hidden again. Records saved in between keep their addresses, so the protections must stay.
- **Learned rules** and **ask first** can be reverted alone. Without the first, a "no" counts from the next night.

## Questions for Bedan

**All five answered yes by Bedan on 1 January.**

1. **May the model read emails and phone numbers in everything Kazi reads for it, also web pages and command output, in every room?** Yes. In a room with others, people still see only the name. **Added:** if a page gives a wrong address for Ann and Kazi saves it, and emails go out without asking in that room, a later email to Ann can go there without a question.
2. **How long should Kazi "ask first" after it read a web page?** As long as the answer that read the page is among the last 8 messages that the model reads, and not only 15 minutes. The other way is to keep the 15 minutes. **Added:** if Kazi only repeats the page's words later, that does not make it ask longer.
3. **In a room with others, should a note ask first when it holds an address that nobody typed there?** Yes, with today's question. The other way is no question: everybody then reads the address in the note.
4. **Is one line in the model menu enough to tell people where their data goes?** Yes, with the words above.
5. **After a web page, may a plain email without links go out without a question, when emails are already allowed in that room and you approved an email to that same address there in the last 30 days?** Yes. The risk: a page could make Kazi send something you did not mean, also private text, to anybody you once approved, a shop or a clinic too. The other way is to ask each time, as today.
