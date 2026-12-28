"""Reads the arguments a model wrote for a tool call."""
from __future__ import annotations

import json
from typing import Any, Dict

# The only key of an input whose text could not be read. The loop never runs such a call.
UNREADABLE_ARGUMENTS = "_unreadable_arguments"


def parse_tool_arguments(raw: Any) -> Dict[str, Any]:
    """The arguments as a dict. No text at all means a call without arguments."""
    if isinstance(raw, dict):
        return raw
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return {UNREADABLE_ARGUMENTS: True}
    if parsed is None:
        return {}
    return parsed if isinstance(parsed, dict) else {UNREADABLE_ARGUMENTS: True}
