# Turn Stream Contract

**Version:** 2.0 (draft) · **Status:** draft · **Tier:** documented only

The frames a chat WebSocket sends a client that opts in to protocol v2, and
the commands the client may send back. v1 stays as it is for clients that
don't opt in.

Planned consumers: the redesigned web client (#308) and the Telegram bridge
(`docs/design/telegram-bridge.md`). P3-7 adds the JSON Schema and a reference
reducer, and marks this contract stable. While it is a draft, a field may
still change without a deprecation cycle (see the README's draft rule).

## Choosing a protocol

A socket starts on v1. It moves to v2 in one of two ways:

- **`hello`, the default.** The client sends
  `{"type": "hello", "protocols": [2, 1]}`, in order of preference.
- **Subprotocol.** The client offers `["kazi.v2", "kazi.v1"]` in the WebSocket
  handshake, in order of preference. The server accepts with the first one it
  supports, because a browser fails a handshake that offered a subprotocol and
  got none back. It never answers with one the client did not offer. Offer
  both: if v2 is switched off and only `kazi.v2` was offered, no answer is
  valid, so the server refuses the handshake.

The server answers once per socket:

```json
{"v": 2, "type": "session.ready", "protocol": 2, "resumable": true}
```

- `protocol` is the one chosen: `2`, or `1` when v2 is switched off.
- `resumable` is `true` on v2: the server answers `turn.resume` (a replay,
  or `turn.resync`). A v1 socket gets `false` and does not send
  `turn.resume`.
- Frames sent before `hello` is handled are v1. A second `hello` is ignored.
- **Kill switch:** `KAZI_STREAM_V2=false` makes the server choose v1 for every
  new socket: `hello` gets `protocol: 1`, and a subprotocol offer that
  includes `kazi.v1` gets it. The setting is read on startup. Open v2 sockets stay on v2 until
  they reconnect.

## Envelope

Every v2 frame has `v: 2` and a `type`. Clients **must ignore** a `type` or a
field they don't know.

Frames about a turn (*turn frames*) also carry:

- **`turn_id`** (string UUID): the turn's durable id. A turn paused for
  approval keeps its id when the user answers "yes".
- **`seq`** (integer): the frame's place in the turn.

### `seq` rules

- While a turn runs, its frames are numbered `0, 1, 2, …` with no gaps and no
  repeats, and numbering carries on across a pause and resume.
- **A terminal frame is always applied, whatever its `seq`.** A turn can be
  ended by a writer outside the run that holds it (the reaper, a stop, a reset,
  a newer turn). That writer takes the next number the server has recorded,
  which can repeat or skip one the run already sent if the run died mid-turn.
  A client must never drop a terminal frame as a duplicate or hold it back for
  a gap.
- A turn that ends before it ever runs (for example, a queued turn that
  expires or is cancelled) may have only its terminal frame, at `seq` 0.
- `turn.queued` names a turn but is not numbered: it carries `turn_id` and
  no `seq`, and a client never orders or gap-checks it by `seq`.

Frames of different turns can interleave on one socket. A client keys its
state on `turn_id` and orders it by `seq`.

**A gap in `seq`** means a frame was lost (the server could not deliver it,
or the socket dropped). 2.0 has no replay, so the client still applies the
terminal frame when it arrives. If the terminal names a `final_message_id`,
show that saved message in place of the live text. If it has no
`final_message_id` but has `final_text`, show `final_text`. Otherwise mark
the live text incomplete. 217a-3 adds `turn.resume`.

**A lost terminal** (the socket dropped before it arrived) cannot be
replayed in 2.0 either. After reconnecting, the client reloads the room's
saved messages. It drops the live text of any turn it was still streaming
with no terminal, so no turn is left running. A reply that was saved is
among the reloaded messages. Each message in a v2 `messages` reply carries `turn_id`: the id of the turn that saved it (a user's request, the turn's reply, or a notice the turn saved), or `null` for a message that belongs to no turn (a reminder, a welcome message). A client can match a reloaded reply to the turn it was streaming. 217a-3 adds `turn.resume`.

A turn last seen as `turn.paused` may have expired or been answered while
the socket was down. The client **keeps** its pause state and approval card
across the disconnect, and after reconnecting sends `turn.resume` for that
turn. The answer settles them: an `approval.resolved`, `turn.resumed` or
terminal frame in a replay, or a `turn.resync` whose `state` is `paused`
(still waiting) or `ended` (the card closes). Answering a pause that has
already ended never runs the paused action: any action then needs a fresh
approval.

## Who receives turn frames

Every socket subscribed to the room gets the room's turn frames, in its own
negotiated protocol. A v1 socket in the same room keeps getting v1 frames.
Only the turn's owner can answer an approval or cancel the turn. The server
enforces this, whatever a client shows.

### Losing access

When a user stops being a member of a room (removed from it, or their account
deactivated), the server closes each of their sockets in that room with close
code **4003**, in v1 and v2 alike. It tries to do so when the change is
committed. That first close is best-effort: if it is not delivered, a re-check
on each presence beat closes any socket it missed.
Other people's sockets stay open; they see the user go offline.

- **4003 is final.** The client stops reconnecting and tells the user, once,
  that they no longer have access. Any other close but 4001 (such as 1006) keeps the
  usual reconnect.
- **The server denies when it can't check.** If the membership check errors,
  the socket is closed with 4003. If the check cannot run because the cache is
  down, the socket is closed with 1011 and the client may reconnect.
- A new connection without access is accepted and closed with 4003 at once.
  No other frame is sent, and none is read. Refusing it before the socket opens
  would reach a browser as 1006, and it would reconnect for ever.

### Losing the login

When the login behind a socket ends (signed out, expired, password changed, or
account deactivated), the server closes that socket with **4001**, on a presence
beat: the next one after a sign-out, and within a minute more for the others.
When one login is signed out or expires, the person's other logins stay open. A
deactivated account may see 4003 first; both are final.

- **4001 is final.** The client stops reconnecting and tells the user, once,
  that they are signed out, with a way to sign in.
- **A check that fails is not a sign-out.** If the login check errors or takes
  too long, the socket is closed with 1011. The client may reconnect, and the
  handshake decides.
- A new connection without a login is accepted and closed with 4001 at once.
  No other frame is sent, and none is read. Refusing it before the socket opens
  would reach a browser as 1006, and it would reconnect for ever.

## Turn frames

### `turn.started`

```json
{"v": 2, "type": "turn.started", "turn_id": "…", "seq": 0,
 "request_message_id": 812, "model": "claude-…",
 "user": "alice", "persona": {"name": "Ops"}}
```

The first frame of a turn that runs. `request_message_id` is the user's
message that started it. `model` is `""` when the model is not chosen
before the turn starts. `user` is the username of the turn's owner (the
same value as `message.member` on their message). `persona` is
`{"name": …}` for the owner's active persona in this room, or `null`.
It is sent when the turn starts running, before the model is first called,
so a client can show the turn as working while the model thinks.

### `turn.queued`

```json
{"v": 2, "type": "turn.queued", "turn_id": "…", "position": 2, "depth": 2,
 "request_message_id": 813, "user": "alice"}
```

The owner's message is waiting behind other turns of the same owner in
this room. Sent once, after the turn is recorded, to every v2 socket in the
room. It has no `seq`: it is not one of the turn's numbered frames, and a
turn that later starts still begins at `seq` 0. `position` is the turn's
1-based place among the owner's waiting turns; `depth` is how many of the
owner's turns in this room are ahead of it, the running one included.
`request_message_id` is the message that will start it, and `user` is the
owner's username. Use `turn_id` with `turn.cancel` to cancel the waiting
turn. A drainer already running for the owner may start (and even end) the
turn at once, so `turn.queued` can arrive after that turn's `turn.started`
or its terminal frame: a client ignores a `turn.queued` for a turn it has
already seen start or end. A message that starts at once gets no
`turn.queued`. v1 sockets still get the queued notice as an `ai_stream`
chunk, unchanged.

### `turn.resumed`

```json
{"v": 2, "type": "turn.resumed", "turn_id": "…", "seq": 9, "request_message_id": 815}
```

A paused turn is running again after its owner's answer. `request_message_id`,
when present, is the message that resumed it.

### Parts: `part.started`, `text.delta`, `part.ended`

```json
{"v": 2, "type": "part.started", "turn_id": "…", "seq": 1, "part_id": "p0", "channel": "narration"}
{"v": 2, "type": "text.delta",   "turn_id": "…", "seq": 2, "part_id": "p0", "text": "Let me check."}
{"v": 2, "type": "part.ended",   "turn_id": "…", "seq": 3, "part_id": "p0"}
```

A part whose channel is not known yet when its text starts:

```json
{"v": 2, "type": "part.started", "turn_id": "…", "seq": 4, "part_id": "p1", "channel": "pending"}
{"v": 2, "type": "text.delta",   "turn_id": "…", "seq": 5, "part_id": "p1", "text": "It is 24°C"}
{"v": 2, "type": "part.ended",   "turn_id": "…", "seq": 6, "part_id": "p1", "channel": "answer"}
```

- Model text arrives in parts. `channel` is `narration` (text before a tool
  call) or `answer` (text the turn ends with), or `pending` when the server
  streams the text before it knows which. The client shows a `pending`
  part's text as it arrives. Its `part.ended` then always carries `channel`,
  `narration` or `answer`, and the client moves the part's text to that
  channel. Narration is never left in the answer region. A part that started
  with a known channel may repeat it in `part.ended`, or leave it out.
- A new part starts whenever the channel changes or a tool call comes between
  two pieces of text. `part_id` is unique within the turn, including across a
  resume.
- `text` is appended as-is. v2 adds no separators; a client that shows parts
  together chooses its own spacing.
- A part normally ends with `part.ended` before `turn.paused` or the terminal
  frame. **A terminal frame closes any part still open**, because a writer
  outside the run cannot send the missing `part.ended`. A `pending` part
  closed this way counts as narration; the saved reply, if any, carries the
  answer.
- Only the answer is saved and replayed to the model. Narration is not shown
  again after a reload.

### `notice`

```json
{"v": 2, "type": "notice", "turn_id": "…", "seq": 7, "kind": "info", "text": "…"}
```

Text from Kazi itself, not the model: an approval prompt, a budget or quota
message, an error notice. In 2.0 `kind` is always `info`; later versions add
specific kinds, and clients must accept any. A notice that is saved into the
turn's reply also appears in that saved message.

### `tool.started`

```json
{"v": 2, "type": "tool.started", "turn_id": "…", "seq": 3,
 "call_id": "toolu_01A…", "name": "get_weather", "kind": "tool",
 "summary": "city: Paris"}
```

One line in the turn's ledger for a call the harness dispatched, sent before
the executor runs, or for a call the turn recorded as not run, sent with its
not-run result.

- `kind` is one of `tool`, `shell`, `delegate`, `handoff`, `provider`.
- `summary` is one line of the call's input, built from the stored record
  (restricted keys dropped). Every value is redacted before anything is cut,
  and the line is capped at 120 characters. A value too large to show is
  replaced whole by `…`, so the work per value is bounded and no unredacted
  prefix is ever shown. It is never the raw input; a newline becomes a space.
  Secrets are always hidden in `summary` and in `target`. Email addresses and
  phone numbers are hidden when other people can read the room.
- `parent_call_id`, when present, is the `call_id` of the call this one belongs
  to: a delegate's sub-call, or a provider search a delegate's sub-agent ran.
- A tool line between two pieces of text ends the open part, as in *Parts*.

### `tool.result`

```json
{"v": 2, "type": "tool.result", "turn_id": "…", "seq": 4,
 "call_id": "toolu_01A…", "status": "ok", "duration_ms": 812,
 "receipt_id": 41}
```

- `status` is the status of the turn's stored call record, so the live line
  and a reload agree.
- `duration_ms` is an integer, or `null` when no time was measured: a call that
  never ran, or a delegate's sub-call.
- `receipt_id` is present when a receipt was recorded for the call.
- `not_run_reason` is present, redacted, for every call that did not run: a
  dispatched call whose lease was lost, a call the turn recorded as not run
  (declined, stopped, expired, skipped for budget, an unknown outcome, a
  persona refusal), and any call that was never dispatched. One exception:
  when a stop beats an approved resume, the held calls are recorded as not run
  but get no live line, because that turn's ending is sent from outside the
  run. A reload shows them.
- `exit_code` is an integer, present when a shell command ran and its exit code
  is known. Any code but 0 means that the command failed.
- `stopped_early` is `true`, present when a delegate stopped at a limit before
  it was done. Its `status` is `error`, as for one that failed.
- `no_receipt` is `true`, present when `status` is `ok` for an action that
  should leave a receipt and left none: it only asked something back, showed an
  earlier result, or its receipt could not be saved. Do not show it as done.
- None of the three is sent for a delegate's sub-calls.
- `effect` is present when the call was a save that Kazi can check, also for a
  delegate's sub-calls: `verified` (the record holds it), `accepted` (a service
  took it), `missing` (the tool said yes, the record does not show it), `failed`
  or `unknown`. An earlier result shown again has none.
- `target` comes with `effect` when there is something to name: what the save
  was about, one redacted line of at most 80 characters, from the same input as
  `summary`. The page shows it only to the person whose turn it is.
- `settled`, when present, lists the `call_id`s of earlier calls of this turn
  that this one made up for, such as the same email that failed first and has
  now gone out. Show their `effect` no longer.
- Apart from `exit_code`, a call's output never appears in any frame, and a
  result's message is never used as the reason for a call that ran.

### Tool pairing

- Every `tool.result` follows exactly one `tool.started` with the same
  `call_id`, and every `tool.started` gets at most one `tool.result`.
- A call that ended without ever being dispatched (denied, skipped for budget,
  expired, unknown outcome after a restart, persona unavailable), and every
  call recorded as not run when a pause is declined or stopped, is sent as a
  `tool.started` followed at once by its `tool.result`, before the terminal.
- **A terminal frame closes any call still open**, as it closes an open part.
  No invented result is sent for it.
- A delegate's sub-calls arrive together with the delegate's own
  `tool.result`, just before it: each is a `tool.started` and `tool.result`
  pair under the sub-call's own `call_id`, and its `tool.started` has
  `parent_call_id` set to the delegate's `call_id`. Their `duration_ms` is
  `null`. A provider search the delegate ran arrives the same way. A sub-call
  the provider gave no id is stored under the id `turn-<turn id>-<seq>`, and
  its frames use that same id.

### `approval.requested`

```json
{"v": 2, "type": "approval.requested", "turn_id": "…", "seq": 7,
 "approval_id": "2926a107", "owner": "alice",
 "prompt_text": "I'd like to `run command` with the following details: …",
 "calls": [{"call_id": "call_…", "name": "run_command",
            "input": {"command": "rm -f notes.txt"}, "effects": null}],
 "effects": null, "tier": "bounded", "expires_at": "2026-11-28T07:40:00Z"}
```

The turn is held for its owner's approval. One card is sent per approval
pause, directly before `turn.paused`: the prompt `notice` is frame `n`, the
card `n+1`, `turn.paused` `n+2`. No card is sent for a pause that did not take
effect (a stop at the pause, a pause that could not be stored, or a pause
another writer won).

- `approval_id`: the pause's short id, the same id the prompt shows and
  `turn.paused` carries. The owner may answer with it: a reply that is
  itself a whole approval or decline, followed by the id as its last word
  (`yes <id>`, `no <id>`; any case; an `@kazi` mention may come first and a
  trailing "please" or "thanks" may follow). An id is eight hex digits
  (`0-9`, `a-f`, in any case); a reply whose last word is anything else is
  not an id reply and is handled like any other reply. A matching id answers that pause
  exactly as the bare reply does. If an approval pause is waiting and the id
  doesn't match, or a budget or quota pause is waiting, nothing changes and
  the reply says that approval is no longer waiting. If the sender has no
  pause waiting, the message is an ordinary message: it approves, declines and
  resumes nothing, and the agent handles it as it would any other message.
- `owner`: the username `turn.started` sent as `user`. Every v2 socket in the
  room gets the card; only the owner can answer it.
- `prompt_text`: the exact approval prompt. The `notice` may add a line after
  it (for example the autopilot hint); `prompt_text` does not include it.
- `calls`: one entry per held call, in order. `input` is exactly what the
  prompt shows: values are never shortened, and a restricted value is shown as
  `[secret value, not sent]`. `effects` is that call's redacted preview, or
  `null` when it has none. A call's `call_id` is the one its `tool.started`
  carries once the pause is approved (both keep at most the first 128
  characters of the provider's id).
- `effects`: the first held call's redacted preview, or `null`.
- `tier`: the first held call's shell tier (`bounded`, `destructive`), or
  `null` for a call that is not a shell command.
- `expires_at`: the same value as on `turn.paused`.

A reloaded page gets no card for a pause that is still waiting, and a prompt
shown again for a pending action is a `notice` only.

### `approval.resolved`

```json
{"v": 2, "type": "approval.resolved", "turn_id": "…", "seq": 9,
 "approval_id": "2926a107", "decision": "approved", "by": "alice"}
```

The approval card with this `approval_id` is settled; a client closes it.
Exactly one is sent per card, directly before the frame that ends the wait:
`turn.resumed` when the pause was approved, otherwise the turn's terminal
frame. It arrives in the same delivery as that frame, and their `seq` values
are consecutive.

- `approval_id`: the id the card and `turn.paused` carried.
- `decision`:
  - `approved`: the owner said yes, or autopilot approved it.
  - `declined`: the owner said no.
  - `cancelled`: the turn was stopped or reset while it waited. That covers a
    typed stop, `turn.cancel`, a stop that beat the resume, and a pause that
    could not be kept.
  - `superseded`: a newer pause replaced it.
  - `expired`: it waited past `expires_at`.

  Clients must accept values they don't know.
- `by`: the username of whoever settled it, or `null` when nobody did (an
  expiry).

An approved pause whose turn then ends before `turn.resumed` can be sent (a
server shutdown) still gets `approved`, directly before its terminal frame.
No `approval.resolved` is sent when no card was: a stop at the moment of the
pause, or a `budget` or `quota` pause. A client ignores an `approval_id` it
never saw as a card, for example after a reload, and treats a second
`approval.resolved` for a card it already closed as a no-op: the server sends
one per card, and closing a card twice must still be harmless.

### `turn.paused`

```json
{"v": 2, "type": "turn.paused", "turn_id": "…", "seq": 8,
 "pause_kind": "approval", "expires_at": "2026-11-28T07:40:00Z",
 "approval_id": "2926a107"}
```

The turn is waiting for its owner. `pause_kind` is `approval`, `budget` or
`quota`. `expires_at` (ISO 8601, UTC) is when the pause lapses; it may be
`null`. The prompt arrives as a `notice` before this frame. An approval pause
also carries `approval_id`, and its `approval.requested` card comes between
the `notice` and this frame; a `budget` or `quota` pause has neither. A paused
turn later gets `turn.resumed` and more frames, or a terminal frame. For an
approval pause, one `approval.resolved` comes directly before either.

### Terminal frames

A turn gets **exactly one** terminal frame, whoever ends it. Nothing for that
turn follows it. Two exceptions get no terminal:

- A turn whose room was deleted has nobody left to tell.
- The owner's answer to a pause ("yes", "no", or the same with the approval
  id) that the paused turn takes over is never announced: it gets no frames
  of its own, no `turn.started` and no terminal. The paused turn carries on,
  with `turn.resumed` or its own terminal frame.

| `type` | Fields | When |
|---|---|---|
| `turn.completed` | `final_message_id`, `final_text?`, `end_reason` | The turn finished and its reply is saved, or it saved none on purpose (`final_message_id` is then `null`). |
| `turn.failed` | `reason_code`, `partial`, `final_message_id?`, `final_text?` | The turn could not finish, including when the server shut down mid-turn (`shutdown`), or it finished and a save or a send in it did not land (`effect_missing`, `effect_unknown`, `effect_failed`). |
| `turn.cancelled` | `reason`, `partial` | The owner stopped or declined it, or a reset ended it. |
| `turn.superseded` | `by_turn_id` | A newer pause replaced this one; `by_turn_id` is the turn that carries on. |
| `turn.expired` | `reason` | It waited too long while paused (`pause_expired`), or it was still queued when the server restarted (`restart`). |

- `final_message_id` is the saved reply's message id. On `turn.completed` it
  is `null` when the turn finished without saving a reply on purpose (a
  `reset` is one); there is nothing to reload, and `final_text`, when present,
  is what was shown. A reply that should have been saved and was not ends as
  `turn.failed` with `reply_not_saved`, never as a `turn.completed`.
- **Partly done.** With `effect_missing`, `effect_unknown` or `effect_failed`
  the reply is saved and whole: `final_message_id` names it and `partial` is
  `true`. A turn that had no reply to save has no `final_message_id`, and its
  `final_text` is empty. Do not mark the reply as cut off, and do not offer to
  run the turn again: a send in it may have gone out. The code is the worst `effect` among the turn's
  calls that no later call made up for (`missing`, then `unknown`, then
  `failed`). The record decides it, never the words of the reply.
- `final_text`, when present, is that message's text: the answer plus any
  saved notices, never narration. A writer outside the run may leave it out;
  the client then shows the saved message `final_message_id` names.
- `partial` is the flag the server recorded: `true` means it knows some of the
  turn's work ran or some text was shown before the end. `false` means none was
  recorded, not proof that nothing ran.
- `end_reason`, `reason_code` and `reason` are short snake_case codes, such as
  `finished`, `error`, `shutdown`, `user_cancel`, `reset`, `continued_pause`
  or `pause_expired`. Clients must accept codes they don't know.
- **A failed delivery never hangs a turn.** If the server cannot send a frame,
  the turn still ends, and its terminal frame is still attempted.

## Other frames

### `error`

```json
{"v": 2, "type": "error", "code": "cancel_denied", "message": "…", "turn_id": "…"}
```

Something the client sent was refused, or the server has a problem it can
report. It has no `seq`. `turn_id` is present when the error is about a turn.
When it answers a `new_message` that had a `client_id`, it has that `client_id`
and `saved`: `false` means the message was not saved, so the client can offer it
again; `true` means it was saved and something after that failed.
`message` is fixed server text for its `code`. It never repeats client input or an exception's text. In 2.0 it replaces v1's command-less system frame for every refusal and server error in this table. A code a client does not know is still an error; clients must accept new codes.

| `code` | When | `message` |
|---|---|---|
| `cancel_denied` | `turn.cancel` was refused (not yours, unknown, malformed). `turn_id` present when it parsed. | That turn cannot be cancelled. |
| `turn_ended` | `turn.cancel` named a turn that already ended. `turn_id` present. | That turn has already ended. |
| `server_error` | An unexpected error while handling a command, or a `reply_to` that is not a message of this room. | Something went wrong on our side. Please try again. |
| `unknown_command` | The `command` is not one the server knows. | That command is not supported. |
| `fetch_failed` | `fetch_messages` could not load messages. | Messages could not be loaded. |
| `invalid_sender` | `from` is not the socket's user. | The sender does not match this connection. |
| `user_not_found` | The sender's account no longer exists. | Your account could not be found. |
| `invalid_room` | `chatid` is not this socket's room. | That room does not match this connection. |
| `room_not_found` | The room no longer exists. | This room could not be found. |
| `muted` | The user is muted in this room. | You are muted in this room. |
| `rate_limited` | Too many messages, files or voice notes. | Too many requests. Please wait a moment. |
| `not_member` | The user has no member record. | You are not a member of this room. |
| `not_authorized` | The user is not a participant of this room. | You are not authorized for this chat. |
| `invalid_content` | The message is empty or over 5000 characters. | The message is empty or too long. |
| `encryption_failed` | The message could not be encrypted, so it was not saved. | The message could not be secured, so it was not sent. |
| `invalid_file` | The file is missing, unnamed or not valid base64. | The file could not be read. |
| `unsupported_file_type` | The extension is not allowed. | That file type is not supported. |
| `file_too_large` | The file is over 5 MB. | That file is too large. The limit is 5 MB. |
| `invalid_audio` | The audio extension is not allowed or it is not valid base64. | The audio could not be read. |
| `audio_too_large` | The audio is over 10 MB. | That audio is too large. The limit is 10 MB. |
| `resume_denied` | `turn.resume` was refused (unknown turn, another room's turn, malformed). | That turn cannot be resumed. |
| `resume_unavailable` | The turn can't be replayed in full and its state can't be read now, so no `turn.resync` either. `turn_id` present. | That turn can't be replayed. Reload the messages. |
| `resume_limited` | Too many resumes on this socket in a minute, or a second resume of the same turn within a minute. `turn_id` present: the turn the refused `turn.resume` named. | Too many resume requests. |

A v1 socket gets the v1 system frame it always got, with its v1 text.

### `turn.resync`

```json
{"v": 2, "type": "turn.resync", "turn_id": "…", "state": "running", "final_message_id": null,
 "active_part": {"part_id": "p2", "channel": "answer"}}
```

The answer to a `turn.resume` that can't be replayed in full, sent to that
socket only. It has no `seq`.

- `state` is the turn's state now: `running`, `paused` or `ended`. A turn
  that is queued or saving its reply counts as `running`.
- `final_message_id` is the last message Kazi saved for the turn: its reply,
  or for a failed turn the notice that says it failed. It is `null` while
  `running` or `paused`, when a turn ended as `turn.cancelled`,
  `turn.superseded` or `turn.expired`, and when it saved none.
- `active_part` is the part that was open when the server answered:
  `{"part_id", "channel"}`, as in its `part.started`; `channel` may be
  `pending`, and that part's `part.ended` then gives the channel. It is `null` when no
  part is open, and always `null` for `paused` and `ended`. The client may
  have missed that part's `part.started`; it shows the part's later
  `text.delta` frames in this `channel`. The text the part had before the
  resync is not sent again; the saved reply carries it.
- **The client drops what it shows for that turn and reloads the
  messages.** If the turn is `running` or `paused`, its live frames keep
  coming and the client shows them from the next one it gets, whatever its
  `seq`; from then on the usual `seq` rules apply. For a paused turn the next
  frame is its `approval.resolved`, `turn.resumed` or terminal frame. If the
  turn has ended, nothing more comes for it.

### Pass-through frames

Every frame a v2 socket receives has `v: 2` and a `type`. A frame that v1 sends with a `command` arrives as `{"v": 2, "type": <command>, ...the same fields}`, with no `command`. These keep their v1 fields:

| `type` | Fields | When |
|---|---|---|
| `presence_snapshot` | `presence[]` | On connect, and when the room's online set changes. |
| `presence` | `user`, `status`, `kind`, `last_seen?` | A member went online or offline. |
| `typing` | `from` | A room member is typing. |
| `user_quotas` | `quotas` | The answer to `get_quotas`. |
| `messages` | `messages[]`, `has_more`, `oldest_id` | The answer to `fetch_messages`. Each message has `turn_id` (see "A lost terminal" under *Envelope*). A reply that ran tools also has `steps[]`: `call_id`, `name`, `kind` and `status`, and `parent_call_id`, `exit_code`, `stopped_early`, `no_receipt` and `effect` as in `tool.started` and `tool.result`, and `settled: true` when a later call of the turn made up for this one. For a save, the person whose turn it was also gets its `target` and `receipt_id`; nobody else does. `stopped_early` is `null` when a delegate failed or stopped early and the record cannot say which. They come in the live order, without times, and every member who can read the message gets them. |
| `ai_voice_ready` | `message_id`, `audio_url` | A spoken reply is ready. `audio_url` is an address the page can open. The message's text stays. |
| `voice_transcription_ready` | `message_id`, `transcript` | A voice note's transcript is ready. |

A socket that negotiates v2 with `hello` (not the subprotocol) may get its first `presence_snapshot` in the v1 shape, sent before the hello.

A turn's own saved reply still arrives in this shape: `ai_message_saved` (`{"v": 2, "type": "ai_message_saved", "command": "ai_message_saved", "message": {...}}`, which still carries `command`), and the turn's terminal names it. A v2 socket never gets `new_message`: the echo of a saved human message is a `message.created` (below). `ai_stream` and `orchestration_step` are never sent to a v2 socket.

### `message.created`

```json
{"v": 2, "type": "message.created", "message": {"id": 123, "member": "amina", "content": "…", "timestamp": "…", "parent_id": null, "turn_id": null}}
```

A message was saved in the room and no turn's terminal names it. `message` has the fields v1 sends for the same message (a file or voice message keeps its file or audio fields), plus `turn_id`. A message that Kazi says aloud also has `spoken_url`, the address of its sound; its `content` is the words. A line about who is in the room also has `about: "people"`, here and in `messages`. A client that shows the people reads them again when it gets one. A line about a link to another room has `about: "links"` in the same places, and a client that shows the links reads them again when it gets one. It has no `seq`, and it never breaks a running turn's `seq`: a reminder that lands mid-turn arrives between that turn's frames.

- **Human messages.** Every saved text, file or voice message reaches every v2 socket in the room, the sender's included, exactly once. `turn_id` is null, also for a message that starts a turn: the `turn.started` that follows carries the turn.
- **Kazi messages outside a turn:** reminders, idle nudges, `@admin` acknowledgements, out-of-turn notices, and a voice note Kazi made, which can arrive while its turn runs. `turn_id` is null.
- **Never:** a turn's own reply, and a message the server refused (see `error`).

When a `new_message` had a `client_id`, the frame that its own socket gets has the same `client_id` beside `message`. No other socket gets it.

If the room's channel is unavailable, the sender still gets its own `message.created`; other sockets may miss it until they reload. v1 is unchanged: a v1 sender gets its own `new_message` echo, other v1 sockets get none, and Kazi messages arrive as `ai_message_saved`.

## Client commands

### `hello`

See *Choosing a protocol*.

### `new_message`

```json
{"command": "new_message", "from": "amina", "chatid": "12", "message": "…", "reply_to": null, "client_id": "m7"}
```

Sends a text message, in the shape v1 has. `client_id` is optional: 1 to 64
letters, digits, `-` or `_`, made by the client and used once in a page. A value
of any other form is ignored. The first answer on this socket is a
`message.created` or an `error` with the same `client_id`. An `error` with
`saved: true` can also follow the `message.created`. If the socket closes before
the answer, the client reads the newest messages to learn whether it was saved.

### `turn.cancel`

```json
{"type": "turn.cancel", "turn_id": "…"}
```

- **Checks, in this order:** the turn must be in this socket's room, and the
  sender must own it. If either fails, or the check itself errors, the server
  answers `error {code: "cancel_denied", turn_id}` and changes nothing. So a
  refusal never reveals whether a turn exists.
- **A turn that has already ended** gets `error {code: "turn_ended", turn_id}`.
- **A running turn** is stopped exactly as if the owner typed `stop`. Like
  `stop`, this also cancels the owner's queued turns in this room.
- **A paused turn** is cancelled, as if the owner declined it.
- **A queued turn** is cancelled on its own.
- On success there is no separate reply. Each affected turn's terminal frame
  (`turn.cancelled`, or whatever ending won the race) follows.

### `turn.resume`

```json
{"type": "turn.resume", "turn_id": "…", "last_seq": 41}
```

A client that lost frames (a dropped socket, a gap in `seq`) asks for the
frames after `last_seq`, the highest `seq` it has for that turn. Only offered
when `session.ready` says `resumable: true`.

- **Checks, in this order:**
  1. The command must be well formed: `turn_id` a turn id, `last_seq` a
     whole number, 0 or more. If not: `error {code: "resume_denied"}`.
  2. The socket must be under its per-minute limit (see *Limits*), whatever
     the turn. If not: `error {code: "resume_limited", turn_id}`. The
     `turn_id` is the one the command named, so this reveals nothing about
     the turn.
  3. The turn must be in this socket's room. If not, or the turn does not
     exist: `error {code: "resume_denied"}`. A refusal never reveals whether
     a turn exists.
  4. The user must still be a member of the room. If not, or if the check
     errors, the socket is closed with 4003.
  5. The socket must not have resumed this turn in the last minute. If it
     has: `error {code: "resume_limited", turn_id}`.
- **The answer is exactly one of:**
  - **a replay:** the turn's frames from `last_seq + 1` on, in order, with no
    gaps, sent to this socket only. If the turn has ended, its terminal frame
    is the last one. If the client already has every frame and the turn has
    not ended, the replay is empty: nothing is sent;
  - `turn.resync`: the server can't replay the whole range (it was too long
    ago, too much to keep, or a frame was lost). It says where the turn
    stands now instead; see `turn.resync`;
  - `error {code: "resume_unavailable", turn_id}`: only when the replay is
    not possible and the turn's state can't be read either. The client
    reloads the messages.
  - Never part of a range.
- **Live frames keep coming during a replay**, so a client can get a frame
  twice. It drops any frame whose `seq` it already has for that turn.
- **Limits:** per socket, one resume per turn a minute, and a few resumes a
  minute in all. Past either, `error {code: "resume_limited", turn_id}`; the
  socket stays open. The client waits before resuming that turn again.

## Changes since v1

v1 is the chat stream used before this contract: `ai_stream` chunks with
`is_final`, step events and `ai_message_saved`. It has no turn id and no
order. This contract does not change v1, which stays the default.

In v2, a waiting turn is announced as `turn.queued` with its `turn_id`, and
`turn.started` names the owner and persona.

v2 also has a ledger of tool calls (`tool.started`, `tool.result`) that v1
does not have. `turn.started` is sent before the model is first called. In
v1 the first sign of a turn is the model's first text.

An approval pause in v2 also sends a structured card (`approval.requested`)
with the held calls, the owner and the approval id. In v1 the prompt text is
the only form.

When that card is settled, v2 sends `approval.resolved` with the decision
and who made it. v1 has no such frame: the reply that follows is the only sign.

A v2 client that lost frames asks for them with `turn.resume` and gets a
replay, or `turn.resync` with the turn's state now. v1 has neither: it
reloads the messages.

Both protocols close a socket with 4003 when its user loses access to the
room mid-session (removed, or deactivated). Before this, a removed member's
open socket kept receiving the room's frames until it reconnected.

## Breaking changes

None. This is the first v2 version.
