# Plan: #597 A refused message comes back to the person who wrote it
Status: approved by the maintainer on 2026-12-28

## Goal
When the server refuses a message, or the connection is lost before it was saved, its words come back to the text box of the room they were written in, with the reason. A message that was saved is not offered again.

## Non-goals
- No automatic second try. The person decides.
- v1 sockets stay as they are.
- Voice notes keep their own path.

## Touches
- Paths: `docs/contracts/turn-stream.md` (this patch), `Backend/chatbot/consumers.py`, `Backend/chatbot/stream_schema.py`, `Backend/chatbot/static/js/main.js` and their tests (in the same PR)
- Protected paths? yes (`docs/contracts/*`)
- Contracts, migrations, approvals, payments, secrets? contract only: three optional fields are added, none is changed or removed

## Risk class of any new action
None. No new tool or action.

## Approach
- The page gives each message it sends a `client_id`. The server never stores it.
- The sender's own `message.created` has the same `client_id`. No other socket gets it.
- An `error` that answers the message has `client_id` and `saved`. `false`: the page gives the words back. `true`: the page reloads the room instead.
- If the socket closes before an answer, the page compares what it sent with the newest messages after the reconnect.
- A `client_id` that is not 1 to 64 letters, digits, `-` or `_` is ignored, so nothing a client makes up is echoed in another form.

## Verification (executable)
- `python Backend/manage.py test chatbot.test_inbound_door chatbot.test_room_switch chatbot.test_stream_contract`
- Failure paths covered: refused text, failure before and after saving, malformed id, lost connection, another room open, a refused picture and file.
- Injection corpus cases added: none.

## Known limit
A message that is saved only after the reconnect has read the newest messages can be offered once more. The person sees both and decides.

## Rollback
Revert the commits. Nothing is stored.
