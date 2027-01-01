"""Know two calls as the same one, or tell them apart, without keeping what they said (#221).

The record hides addresses and shortens long texts, so two different calls can look alike there. The fingerprint
is made from the full input with a key of the room. It stays in the database: nothing shows, sends or logs it.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any, Optional

from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from orchestration.action_catalog import resolve_action_alias
from orchestration.security_policy import sanitize_parameters
from users.encryption import TokenEncryption

LENGTH = 32
_LABEL = b"kazi/call-fingerprint/v1"
# Left out, the connector picks a value of its own. Empty, it does not: that is another message.
_FILLED_IN = frozenset({"parse_mode", "media_type"})


def room_key(room: Any) -> Optional[bytes]:
    """The room's own key, or None when it cannot be used."""
    key = getattr(room, "encryption_key", "") or ""
    if key.startswith("enc:"):
        key = TokenEncryption.safe_decrypt(key[4:], default=None)
    try:
        raw = base64.b64decode(key.encode("utf-8"))
    except Exception:
        return None
    return raw if len(raw) in (16, 24, 32) else None  # the lengths that encryption takes


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        fixed = {str(key): _plain(item) for key, item in value.items()}
        return {key: item for key, item in fixed.items() if item not in (None, "", [], {}) or key in _FILLED_IN}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, bool):
        return value
    if isinstance(value, int) or isinstance(value, float) and value.is_integer():
        return str(int(value))
    return value


def one_form(given: Any) -> str:
    """The input in one fixed form: chat 5 is chat "5", and what is empty is left out. Words stay as they are."""
    return json.dumps(_plain(sanitize_parameters(given)), sort_keys=True, default=str)


def fingerprint(room: Any, name: str, given: Any) -> str:
    """Empty when the room has no usable key. An empty one is never equal to anything."""
    key = room_key(room)
    if key is None:
        return ""
    own_key = HKDF(algorithm=SHA256(), length=32, salt=None, info=_LABEL).derive(key)
    return hmac.new(own_key, f"{resolve_action_alias(name)}\n{one_form(given)}".encode(), hashlib.sha256).hexdigest()[:LENGTH]
