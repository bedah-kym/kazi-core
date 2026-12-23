# Plan: #365 an open socket ends with the login that opened it
Status: build approved by Bedan on 2026-12-22 ("Build in new chat")

## Goal
When a login ends (signed out, expired, password changed, account switched off), its open chat and notification sockets close, and the page says so once.

## Non-goals
- No change to who may enter a room (#362) or to close code 4003.
- No "sign out everywhere" button.

## Touches
- Paths: `chatbot/consumers.py`, `notifications/consumers.py`, a new `users/socket_login.py`, `chatbot/static/js/access-close.js`, `notifications.js`, `activity.js`, `users/views.py`, tests, ledger, `docs/architecture/model.js`.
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
7. Added while building: a socket opened without a login is accepted, then closed 4001. Refused before accept, a browser sees 1006,
   so a tab that was asleep when its login ended would reconnect for ever and never say why.
8. A scope with no session counts as live: nothing signed in there. Channels' `AuthMiddleware` raises for such a scope, so no
   production socket has one; the existing tests that set only a user do.

## Contract text added (protected, applied on Bedan's OK)
A new section, "Losing the login": 4001 closes on a presence beat and is final like 4003, a failed check closes 1011, and a connection
without a login is accepted and closed 4001. In the 4003 bullet, "any other close" becomes "any other close but 4001".

## Verification (executable)
- `chatbot.test_socket_login`, with real sign-ins through the production auth stack. On main all three fail: both sockets stay open, and a signed-out chat socket still receives a room frame.
- Failure paths: the check raises; the cache is down; another login of the same person stays open; two tabs of one login both close.
- Browser: `rooms.js` signs out in one tab and reads the line in the other. Ledger with a mutation per rule.
- Injection corpus cases added: none, no model input changes.

## Rollback
Revert the PR. No data changes.

## Answered by Bedan on 2026-12-22
1. A login lasted one hour from sign-in, however busy the person was. The chat hid that by staying open.
   "If one is active sending messages refreshing etc don't log them out", and in this PR, not a second one.
   So a login lasts one hour from the last thing the person did. `activity.js` reports a page opened, a click, a key or a scroll, at most every five
   minutes, to `POST /accounts/active/`, which moves the session's expiry and nothing else. Polling, live replies and reconnects never renew it,
   so an abandoned tab still ends after an hour. There is no maximum age, and Django's own admin pages do not report activity.
2. The contract text: "Apply the patch".
