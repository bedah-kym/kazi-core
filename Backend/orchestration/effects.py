"""What a save really did: the harness reads the record before anyone says "done" (#220).

An action says in its catalog entry how it can be checked (docs/contracts/tool-schema.md).
One that says nothing is left exactly as it was.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, Optional

from orchestration.action_catalog import get_action_definition, resolve_action_alias
from orchestration.security_policy import redact_sensitive_text, sanitize_parameters
from orchestration.tool_record import SHORTENED_MARK, stored_input
from orchestration.whole_cuts import end_before

logger = logging.getLogger(__name__)

CHECK_SECONDS = 2.0
READ_AT = (0, 0.3, 0.8, 1.5)
TARGET_LIMIT = 80
EFFECTS = frozenset({"verified", "accepted", "missing", "failed", "unknown"})
# The loop's own two tools that save something. They have no entry in the action catalog.
_LOOP_TOOLS = tuple({"action": action, "mutates_state": True, "reaches": "self", "postcondition": {"kind": "record", "target": [target]}}
                    for action, target in (("save_skill", "name"), ("handoff_to_workflow", "description")))


def entry_of(name: str) -> Dict[str, Any]:
    """What is declared of a tool, in whichever catalog it stands. Empty: nobody declared anything."""
    from orchestration.contact_tools import CONTACT_TOOL_CATALOG
    from orchestration.memory_tools import MEMORY_TOOL_CATALOG

    action = resolve_action_alias(name)
    own = (e for e in (*CONTACT_TOOL_CATALOG, *MEMORY_TOOL_CATALOG, *_LOOP_TOOLS) if e["action"] == action)
    return next(own, None) or get_action_definition(action) or {}


def _postcondition(name: str) -> Optional[Dict[str, Any]]:
    entry = entry_of(name)
    found = entry.get("postcondition")
    return found if entry.get("mutates_state") is True and isinstance(found, dict) else None


def check_for(name: str) -> Optional[Callable[..., Awaitable[Optional[bool]]]]:
    """The read-only look at the record for this action. None: it has none."""
    from orchestration import contact_tools, memory_tools, tool_executor
    from orchestration.base_connector import BaseConnector
    from workflows.creation import verify_handoff
    from workflows.promotion import verify_skill_draft

    action = resolve_action_alias(name)
    own = {**contact_tools.CHECKS, **memory_tools.CHECKS, "save_skill": verify_skill_draft, "handoff_to_workflow": verify_handoff}
    if action in own:
        return own[action]
    connector = tool_executor._get_connector_map().get(action)
    if getattr(type(connector), "verify", BaseConnector.verify) is BaseConnector.verify:
        return None

    async def verify(given, result, context):
        return await connector.verify({**sanitize_parameters(dict(given)), "action": action}, result, context)

    return verify


async def _look(check, given, result, context, wait: float) -> Optional[bool]:
    """True or False: what the record says. None: it could not be read, which is never a yes or a no."""
    async def read():
        begun = 0.0
        for at in READ_AT:
            if at > wait:
                break
            await asyncio.sleep(at - begun)
            begun = at
            found = await check(given, result, context)
            if found is not False:
                return True if found is True else None
        return False

    try:
        return await asyncio.wait_for(read(), timeout=CHECK_SECONDS)
    except Exception as exc:
        logger.warning("A save could not be checked: %s", type(exc).__name__)
        return None


async def settle(name: str, given: Dict[str, Any], result: Any, context: Dict[str, Any]) -> Any:
    """The tool's answer with ``effect``: what the record says. The record wins over the tool."""
    from orchestration.tool_calls import receipt_status

    rule = _postcondition(name)
    check = check_for(name) if rule and isinstance(result, dict) else None
    if check is None:
        return result
    said = receipt_status(result)
    if said != "success":
        return {**result, "effect": {"error": "failed", "pending": "unknown"}.get(said, "")}
    found = await _look(check, given, result, context, rule.get("wait_s", CHECK_SECONDS))
    told = str(result.get("message") or "").strip()
    if found:
        return {**result, "effect": "accepted" if rule["kind"] == "accepted" else "verified"}
    if found is None:
        return {**result, "effect": "unknown", "outcome_unknown": True, "message": (
            f"{told} But Kazi could not check that it happened. Look before you try it again.").strip()}
    return {**result, "status": "error", "effect": "missing", "message": (
        f"The tool answered: {told or 'success'} But the record does not show it, so it did not happen.")}


def effect_of(name: str, result: Any) -> str:
    """The word ``settle`` left. A tool cannot give itself one, and an earlier result shown again is no new save."""
    effect = result.get("effect") if isinstance(result, dict) and not result.get("repeated") else None
    return effect if isinstance(effect, str) and effect in EFFECTS and _postcondition(name) else ""


def target_of(name: str, given: Any, hide: Callable[[str], str] = redact_sensitive_text) -> str:
    """What the save was about, in one short line: the same from the call and from its stored record."""
    names = (_postcondition(name) or {}).get("target") or []
    given = stored_input(given)
    key = next((key for key in names if given.get(key) not in (None, "")), None)
    value = "" if key is None else f"#{given[key]}" if key.endswith("_id") else str(given[key])
    kept, cut, _ = value.partition(SHORTENED_MARK)
    line = " ".join(hide(kept).split())
    return line if len(line) <= TARGET_LIMIT and not cut else line[:end_before(line, TARGET_LIMIT - 1)] + "…"
