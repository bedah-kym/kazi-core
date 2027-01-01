"""JSON Schema (plain Python data) and a small validator for v2 stream frames.

The contract is ``docs/contracts/turn-stream.md``. Schemas stay open to
unknown fields because clients must ignore fields they do not know. The
validator covers ``type``, ``required``, ``properties``, ``items``, ``enum``,
``const``, ``if``/``then``/``else`` and ``not`` with no third-party dependency.
"""
from __future__ import annotations

V2 = {"const": 2}
_STR = {"type": "string"}
_NSTR = {"type": ["string", "null"]}
_BOOL = {"type": "boolean"}
_INT = {"type": "integer"}
_SEQ = {"type": "integer", "minimum": 0}
_NINT = {"type": ["integer", "null"]}
_EFFECTS = {"type": ["array", "null"], "items": _STR}
_ACTIVE_PART = {
    "type": ["object", "null"],
    "required": ["part_id", "channel"],
    "properties": {
        "part_id": _STR,
        "channel": {
            "type": "string", "enum": ["narration", "answer", "pending"],
        },
    },
}
_MSG_PROPS = {
    "id": _INT, "member": _STR, "content": _STR, "timestamp": _STR,
    "parent_id": _NINT, "spoken_url": _STR, "about": {"enum": ["people", "links"]},
}
_MSG_REQ = ["id", "member", "content", "timestamp", "parent_id"]


def _frame(name, required=(), props=None, header=("turn_id", "seq")):
    properties = {"v": V2, "type": {"const": name}}
    base = ["v", "type"]
    for key in header:
        properties[key] = (
            _STR if key == "turn_id" else (_SEQ if key == "seq" else _INT)
        )
        base.append(key)
    properties.update(props or {})
    base.extend(required)
    return {
        "type": "object", "required": list(dict.fromkeys(base)),
        "properties": properties,
    }


def _items(required, properties):
    return {
        "type": "array",
        "items": {
            "type": "object", "required": list(required),
            "properties": properties,
        },
    }


_MSG_TURN = _items(
    _MSG_REQ + ["turn_id"], {**_MSG_PROPS, "turn_id": _NSTR},
)
_MED = _items(_MSG_REQ, {**_MSG_PROPS, "turn_continues": _BOOL})

SCHEMAS = {
    "session.ready": _frame(
        "session.ready", ["protocol", "resumable"],
        {"protocol": {"type": "integer", "enum": [1, 2]}, "resumable": _BOOL},
        header=(),
    ),
    "turn.started": _frame("turn.started", [
        "request_message_id", "model", "user", "persona",
    ], {
        "request_message_id": _INT, "model": _STR, "user": _STR,
        "persona": {"type": ["object", "null"]},
    }),
    "turn.queued": {
        **_frame("turn.queued", [
            "position", "depth", "request_message_id", "user",
        ], {
            "position": _INT, "depth": _INT,
            "request_message_id": _INT, "user": _STR,
        }, header=("turn_id",)),
        "not": {"required": ["seq"]},
    },
    "turn.resumed": _frame("turn.resumed", [], {"request_message_id": _NINT}),
    "part.started": _frame("part.started", ["part_id", "channel"], {
        "part_id": _STR,
        "channel": {"type": "string", "enum": ["narration", "answer", "pending"]},
    }),
    "text.delta": _frame("text.delta", ["part_id", "text"], {"part_id": _STR, "text": _STR}),
    "part.ended": _frame("part.ended", ["part_id"], {
        "part_id": _STR,
        "channel": {"type": "string", "enum": ["narration", "answer"]},
    }),
    "notice": _frame("notice", ["kind", "text"], {"kind": _STR, "text": _STR}),
    "tool.started": _frame("tool.started", ["call_id", "name", "kind", "summary"], {
        "call_id": _STR, "name": _STR, "summary": _STR, "parent_call_id": _STR,
        "kind": {"type": "string",
                 "enum": ["tool", "shell", "delegate", "handoff", "provider"]},
    }),
    "tool.result": _frame("tool.result", ["call_id", "status", "duration_ms"], {
        "call_id": _STR, "status": _STR, "duration_ms": _NINT,
        "receipt_id": _INT, "not_run_reason": _STR,
        "exit_code": _INT, "stopped_early": {"type": "boolean"}, "no_receipt": {"type": "boolean"},
        "effect": {"type": "string", "enum": ["verified", "accepted", "missing", "failed", "unknown"]}, "target": _STR,
        "settled": {"type": "array", "items": _STR},
    }),
    "approval.requested": _frame("approval.requested", [
        "approval_id", "owner", "prompt_text", "calls", "effects", "tier",
        "expires_at",
    ], {
        "approval_id": _STR, "owner": _STR, "prompt_text": _STR,
        "calls": _items(["call_id", "name", "input", "effects"], {
            "call_id": _STR, "name": _STR, "input": {"type": "object"},
            "effects": _EFFECTS,
        }),
        "effects": _EFFECTS, "tier": {"enum": ["bounded", "destructive", None]},
        "expires_at": _NSTR,
    }),
    "approval.resolved": _frame("approval.resolved", [
        "approval_id", "decision", "by",
    ], {"approval_id": _STR, "decision": _STR, "by": _NSTR}),
    "turn.paused": {
        **_frame("turn.paused", ["pause_kind", "expires_at"], {
            "pause_kind": {"type": "string", "enum": ["approval", "budget", "quota"]},
            "expires_at": _NSTR, "approval_id": _STR,
        }),
        "if": {
            "required": ["pause_kind"],
            "properties": {"pause_kind": {"const": "approval"}},
        },
        "then": {"required": ["approval_id"]},
        "else": {"not": {"required": ["approval_id"]}},
    },
    "turn.completed": _frame("turn.completed", [
        "final_message_id", "end_reason",
    ], {"final_message_id": _NINT, "final_text": _STR, "end_reason": _STR}),
    "turn.failed": _frame("turn.failed", ["reason_code", "partial"], {
        "reason_code": _STR, "partial": _BOOL, "final_message_id": _INT, "final_text": _STR,
    }),
    "turn.cancelled": _frame("turn.cancelled", ["reason", "partial"], {
        "reason": _STR, "partial": _BOOL,
    }),
    "turn.superseded": _frame("turn.superseded", ["by_turn_id"], {"by_turn_id": _STR}),
    "turn.expired": _frame("turn.expired", ["reason"], {"reason": _STR}),
    "error": {
        **_frame("error", ["code", "message"], {
            "code": _STR, "message": _STR, "turn_id": _STR, "client_id": _STR, "saved": _BOOL,
        }, header=()),
        "not": {
            "required": ["seq"],
        },
    },
    "turn.resync": {
        **_frame("turn.resync", [
            "state", "final_message_id", "active_part",
        ], {
            "state": {"type": "string", "enum": ["running", "paused", "ended"]},
            "final_message_id": _NINT,
            "active_part": _ACTIVE_PART,
        }, header=("turn_id",)),
        "not": {
            "required": ["seq"],
        },
    },
    "presence_snapshot": _frame("presence_snapshot", ["presence"], {
        "presence": _items(["user", "status", "kind"], {
            "user": _STR, "status": _STR, "kind": _STR, "last_seen": _NSTR,
        }),
    }, header=()),
    "presence": _frame("presence", ["user", "status", "kind"], {
        "user": _STR, "status": _STR, "kind": _STR, "last_seen": _NSTR,
    }, header=()),
    "typing": _frame("typing", ["from"], {"from": _STR}, header=()),
    "user_quotas": _frame("user_quotas", ["quotas"], {
        "quotas": {"type": "object"},
    }, header=()),
    "messages": _frame("messages", ["messages", "has_more", "oldest_id"], {
        "messages": _MSG_TURN, "has_more": _BOOL, "oldest_id": _NINT,
    }, header=()),
    "ai_voice_ready": _frame("ai_voice_ready", ["message_id", "audio_url"], {
        "message_id": _INT, "audio_url": _STR,
    }, header=()),
    "voice_transcription_ready": _frame(
        "voice_transcription_ready", ["message_id", "transcript"],
        {"message_id": _INT, "transcript": _STR}, header=(),
    ),
    "ai_message_saved": _frame("ai_message_saved", ["command", "message"], {
        "command": {"const": "ai_message_saved"}, "message": _MED["items"],
    }, header=()),
    "message.created": _frame("message.created", ["message"], {
        "message": _MSG_TURN["items"], "client_id": _STR,
    }, header=()),
}


def _type_ok(value, name):
    checks = {
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
        "null": lambda v: v is None,
    }
    check = checks.get(name)
    return bool(check and check(value))


def _validate(value, schema, path, errors):
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: expected {schema['const']!r}, got {value!r}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in {schema['enum']!r}")
    expected = schema.get("type")
    if expected is not None:
        names = expected if isinstance(expected, list) else [expected]
        if not any(_type_ok(value, name) for name in names):
            errors.append(f"{path}: expected {'/'.join(names)}, got {type(value).__name__}")
            return
    if "minimum" in schema and value < schema["minimum"]:
        errors.append(
            f"{path}: {value!r} is less than minimum {schema['minimum']!r}",
        )
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing required field {key!r}")
        properties = schema.get("properties", {})
        for key, item in value.items():
            if key in properties:
                _validate(item, properties[key], f"{path}.{key}", errors)
    elif isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            _validate(item, schema["items"], f"{path}[{index}]", errors)
    if "if" in schema:
        branch = []
        _validate(value, schema["if"], path, branch)
        if not branch and "then" in schema:
            _validate(value, schema["then"], path, errors)
        elif branch and "else" in schema:
            _validate(value, schema["else"], path, errors)
    if "not" in schema:
        branch = []
        _validate(value, schema["not"], path, branch)
        if not branch:
            errors.append(f"{path}: must not match {schema['not']!r}")


def validate_frame(frame, schema_name=None):
    """Return a list of validation errors for one frame (empty when valid)."""
    name = schema_name or (frame.get("type") if isinstance(frame, dict) else None)
    if not isinstance(name, str):
        return [f"$: unknown frame type {name!r}"]
    schema = SCHEMAS.get(name)
    if schema is None:
        return [f"$: unknown frame type {name!r}"]
    errors = []
    _validate(frame, schema, "$", errors)
    return errors


def assert_valid_frame(frame, schema_name=None):
    """Raise AssertionError when a frame does not match its contract schema."""
    errors = validate_frame(frame, schema_name)
    if errors:
        raise AssertionError(f"frame failed schema: {'; '.join(errors)}: {frame!r}")
    return frame
