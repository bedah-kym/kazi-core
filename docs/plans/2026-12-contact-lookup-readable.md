# Plan: Kazi can use the contact it looked up

Part of #227, for PR 604. Protected file: `Backend/orchestration/agent_loop.py`.

## Problem

`lookup_contact` finds the asker's contact, but `_sanitize_tool_result` blanks every email and phone in a
tool's answer before the model reads it. The model gets
`{"name": "Mary", "email": "[REDACTED EMAIL]", "phone": "[REDACTED PHONE]"}`, so "email Mary" cannot work
from a lookup, although the prompt tells Kazi to use that email directly. In a chat with others,
the lookup is the only way to a contact saved for all rooms.

## Change

```diff
-def _sanitize_tool_result(result_json: str) -> str:
+def _sanitize_tool_result(result_json: str, redact=redact_sensitive_text) -> str:
...
-    result_json = redact_sensitive_text(result_json)
+    result_json = redact(result_json)
...
 def _serialize_tool_result(tool_name: str, result: Dict[str, Any]) -> str:
     """Serialise a tool result, with the delegated stop fields preserved."""
     if tool_name == "delegate_task":
         return _serialize_delegated_result(result)
+    if tool_name == "lookup_contact":  # the asker's own contact, asked for by name
+        return _sanitize_tool_result(json.dumps(result, default=str), redact=redact_secrets)
     return _sanitize_tool_result(json.dumps(result, default=str))
```

plus `redact_secrets` in the import from `security_policy`.

## What stays as it is

- Secrets, the size cap and the injection filter still apply to this tool's answer.
- Every other tool's answer still has emails and phones blanked.
- What the model writes in the chat still has them blanked. The approval card still names the recipient, as before.
- The lookup returns only the asker's own contacts. If none match, it gives the name of someone in the same chat;
  that answer no longer holds their sign-in email (`contact_tools.py`, added after review).

## What to check while building

- Where the address is now stored: only in the encrypted record of the call, replayed to the asker alone, and
  blanked in the Activity panel.
- What grows: nothing. What must hold: the four points above. Timing: none.

## Tests, each failing first

1. The model's next request holds the contact's email and phone after `lookup_contact`.
2. A secret, and an injection line, in a contact's name are still removed.
3. Another tool's answer still has its email and phone blanked.
4. The saved chat text and the frames still have the email blanked when the model repeats it.

Each gets an entry in `scripts/ledgers/604-room-context.json` with its mutation. Then a live check
in a team chat: the owner's Kazi can use the address, the chat shows it blanked, another member's lookup finds nothing.

## Rollback

Revert the commit. No data change. A lookup saved before the revert stays in its encrypted record, and the model
can still read it in the asker's own later turns while it is in the recent history.
