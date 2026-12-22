# Plan: #365 an open socket ends with the login that opened it
Status: build approved by Bedan on 2026-12-22 ("Build in new chat"); open question 1 not answered yet

## Goal
When a login ends (signed out, expired, password changed, account switched off), its open chat and notification sockets close, and the page says so once.

## Non-goals
- No change to who may enter a room (#362) or to close code 4003.
- No "sign out everywhere" button.

## Touches
- Paths: `chatbot/consumers.py`, `notifications/consumers.py`, a new `users/socket_login.py`, `chatbot/static/js/access-close.js`, `main.js`, `notifications.js`, tests, ledger, `docs/architecture/model.js`.
- Protected paths? Yes: `docs/contracts/turn-stream.md`, "Losing access" (text below).
- Contracts, migrations, approvals, payments, secrets? One contract addition. No migration. The session key is a secret: it is hashed before it is used as a cache key, and never logged.

## Risk class of any new action
Read-only: the server reads the session and closes a socket.

## Approach
1. `login_is_live(scope)` loads the session again by its key and verifies it with Channels' own `get_user` (expiry, password hash, active account).
2. The answer is cached for 60 s per login, so a normal beat still runs no query (ledger 357 L10 holds). Signing out writes "ended" to that cache at once.
3. The chat asks on its existing 30 s beat, before it does anything else. The notifications socket gets the same beat.
4. Ended: leave the groups, close with **4001**. Signing out is noticed within 30 s, expiry and a password change within 90 s.
5. The check itself fails: close with 1011. The socket is shut, so it fails closed, but the browser may reconnect, and the handshake checks the login again. A database hiccup must not tell everyone they are signed out.
6. The page stops reconnecting on 4001 and shows "You are signed out. Sign in to keep chatting.", with a link back to the same room.

## Contract text to add (protected, needs "Apply")
> When the login behind a socket ends (signed out, expired, password changed, or account deactivated), the server closes that socket with **4001**, on the next presence beat. 4001 is final like 4003: the client stops reconnecting and offers to sign in. If the login check errors, the socket is closed with 1011 and the client may reconnect.

"Any other close" in the 4003 bullet then means any code but these two.

## Verification (executable)
- `chatbot.test_socket_login`, with real sign-ins through the production auth stack. On main all three fail: both sockets stay open, and a signed-out chat socket still receives a room frame.
- Failure paths: the check raises; the cache is down; another login of the same person stays open; two tabs of one login both close.
- Browser: `rooms.js` signs out in one tab and reads the line in the other. Ledger with a mutation per rule.
- Injection corpus cases added: none, no model input changes.

## Rollback
Revert the PR. No data changes.

## Open questions for the human
1. A login lasts one hour from sign-in, however busy you are. Today the chat hides that by staying open. After this change people would be signed out in the middle of a conversation.
   Recommended: a second small PR, merged first, in which sending a message or opening a page renews the hour, and background traffic does not. An abandoned tab still ends after an hour.
