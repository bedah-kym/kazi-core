# Plan: the checks for chat parts run in CI

Status: draft, waiting for the maintainer's OK. Part of #603. None of this is applied yet.

## Goal

The code check for chat parts runs on every PR, the list of old uses cannot be raised by an agent, and the
turn-stream contract says what the server already does with a reply to a message outside the room.

## Non-goals

No change to a frame, a code or the server's behaviour. No new package for users: ESLint is installed in one CI
job only, next to Playwright.

## Touches

Protected: `.github/workflows/main.yml`, `.claude/protected_paths.txt` (with its mirror `.github/CODEOWNERS`),
`docs/contracts/turn-stream.md`. No migration, approval, payment or secret.

## Change

`.github/workflows/main.yml`, job `ui-harness`:

```diff
-      - name: Install Playwright and Chromium (pinned)
+      - name: Install Playwright, Chromium and ESLint (pinned)
         run: |
-          npm install --no-save --prefix e2e playwright@1.63.0
+          npm install --no-save --prefix e2e playwright@1.63.0 eslint@10.17.0
           npx --prefix e2e playwright install --with-deps chromium

+      - name: Chat parts keep to their own room (code check)
+        run: node e2e/harness/lint-rooms.js
+
       - name: Harness self-test
```

`.claude/protected_paths.txt` and `.github/CODEOWNERS`:

```diff
 scripts/boundary_baseline.json
+scripts/room_globals_baseline.json
```

```diff
 /scripts/boundary_baseline.json               @bedah-kym
+/scripts/room_globals_baseline.json           @bedah-kym
```

`docs/contracts/turn-stream.md`:

```diff
-| `server_error` | An unexpected error while handling a command. | Something went wrong on our side. Please try again. |
+| `server_error` | An unexpected error while handling a command, or a `reply_to` that is not a message of this room. | Something went wrong on our side. Please try again. |
```

## Verification

- `node e2e/harness/lint-rooms.js` passes, and fails when a bad example is put in `static/js/rooms/`.
- Already in CI without this change, because Django's tests run them: the test of every part in two rooms
  (`chatbot.test_room_modules`) and the ratchet (`tests.test_room_globals`).
- The contract sentence is what `chatbot.test_inbound_door` checks for text, files and voice notes.

## Rollback

Revert the commit. Nothing at run time depends on it.

## Known limit

Once the list is protected, a PR that lowers a count needs the maintainer's OK for that line, as with
`boundary_baseline.json`.
