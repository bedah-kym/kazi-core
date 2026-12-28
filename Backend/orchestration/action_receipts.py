"""Action receipt helpers for audit, confirmation, and undo."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
import re

from asgiref.sync import sync_to_async
from django.db import transaction
from django.utils import timezone

from orchestration.action_catalog import requires_confirmation as catalog_requires_confirmation
from orchestration.models import ActionReceipt
from orchestration.secret_fields import is_secret_field
from orchestration.security_policy import redact_secrets
from orchestration.telemetry import record_event


_ACTION_ALIASES = {
    "send_whatsapp": "send_message",
}

_ACTION_POLICIES: Dict[str, Dict[str, Any]] = {
    "send_email": {
        "requires_confirmation": True,
        "include_in_response": True,
    },
    "send_message": {
        "requires_confirmation": True,
        "include_in_response": True,
    },
    "create_payment_link": {
        "requires_confirmation": True,
        "include_in_response": True,
    },
    "create_invoice": {
        "requires_confirmation": True,
        "include_in_response": True,
    },
    "withdraw": {
        "requires_confirmation": True,
        "include_in_response": True,
    },
    "remove_from_itinerary": {
        "requires_confirmation": True,
        "include_in_response": True,
    },
    "set_reminder": {
        "requires_confirmation": False,
        "include_in_response": True,
        "reversible": True,
        "undo_action": "cancel_reminder",
    },
}

_AUDITED_ACTIONS = {
    "send_email",
    "send_message",
    "send_whatsapp",
    "create_payment_link",
    "create_invoice",
    "withdraw",
    "set_reminder",
    "add_to_itinerary",
    "remove_from_itinerary",
    "create_itinerary",
    "schedule_meeting",
    "run_command",
}

_UNDO_RE = re.compile(r"\b(undo|revert|roll back|rollback|take that back)\b", re.IGNORECASE)
_RECEIPT_RE = re.compile(
    r"\b(receipt|action log|audit trail|what did you do|show (me )?(actions|activity))\b",
    re.IGNORECASE,
)


def normalize_action(action: Optional[str]) -> str:
    if not action:
        return ""
    action = str(action).strip().lower()
    return _ACTION_ALIASES.get(action, action)


def get_action_policy(action: Optional[str]) -> Dict[str, Any]:
    return _ACTION_POLICIES.get(normalize_action(action), {})


def requires_confirmation(action: Optional[str]) -> bool:
    policy = get_action_policy(action)
    if "requires_confirmation" in policy:
        return bool(policy.get("requires_confirmation"))
    return bool(catalog_requires_confirmation(action))


def should_record_receipt(action: Optional[str]) -> bool:
    return normalize_action(action) in _AUDITED_ACTIONS


def should_include_receipt(action: Optional[str]) -> bool:
    return bool(get_action_policy(action).get("include_in_response"))


def is_undo_request(message: str) -> bool:
    if not message:
        return False
    return bool(_UNDO_RE.search(message))


def is_receipt_request(message: str) -> bool:
    if not message:
        return False
    return bool(_RECEIPT_RE.search(message))


def _truncate(value: Any, limit: int = 160) -> Any:
    if not isinstance(value, str):
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        return _truncate(str(value), limit=limit)
    if len(value) <= limit:
        return value
    return value[:limit].rstrip() + "..."


def _hide_by_name(names: Tuple[str, ...], value: Any, levels: int = 50) -> Any:
    """``value`` with its secrets hidden by the ``names`` of the fields around them, from the outside in.

    What is nested deeper than ``levels`` is left out: a receipt must not fail on it.
    """
    if isinstance(value, (dict, list, tuple)) and not levels:
        return "..."
    if isinstance(value, dict):
        return {key: _hide_by_name((*names, str(key)), item, levels - 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_hide_by_name(names, item, levels - 1) for item in value]
    if value is None or isinstance(value, bool):
        return value
    return "[REDACTED SECRET]" if any(is_secret_field(name, value) for name in names) else value


def _clean(names: Tuple[str, ...], value: Any) -> Any:
    """Hide secrets, then shorten: a cut could leave half a secret that no rule knows.

    Addresses and phone numbers stay, because a receipt has to say who it was for.
    """
    value = _hide_by_name(names, value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _truncate(redact_secrets(str(value)))


def _sanitize_payload(payload: Optional[Dict[str, Any]], inside: Tuple[str, ...] = ()) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    sanitized: Dict[str, Any] = {}
    for key, value in payload.items():
        names = (*inside, str(key))
        if isinstance(value, dict):
            sanitized[key] = _sanitize_payload(value, names)
        elif isinstance(value, list):
            sanitized[key] = [_clean(names, item) for item in value[:10]]
        else:
            sanitized[key] = _clean(names, value)
    return sanitized


def summarize_action(action: str, params: Dict[str, Any]) -> str:
    action = normalize_action(action)
    params = params or {}
    if action == "send_email":
        to_addr = params.get("to") or "recipient"
        subject = params.get("subject") or "(no subject)"
        return f"Email to {to_addr} (subject: {subject})"
    if action == "send_message":
        phone = params.get("phone_number") or "recipient"
        message = _truncate(params.get("message") or "", 120)
        if message:
            return f"WhatsApp to {phone}: {message}"
        return f"WhatsApp to {phone}"
    if action == "set_reminder":
        content = _truncate(params.get("content") or "reminder", 120)
        time_text = params.get("time") or params.get("scheduled_time") or "scheduled time"
        return f"Reminder set: {content} at {time_text}"
    if action == "create_payment_link":
        amount = params.get("amount") or "amount"
        currency = params.get("currency") or ""
        description = _truncate(params.get("description") or "", 120)
        label = f"Payment link for {amount} {currency}".strip()
        if description:
            return f"{label} ({description})"
        return label
    if action == "create_invoice":
        amount = params.get("amount") or "amount"
        currency = params.get("currency") or ""
        payer = params.get("payer_email") or params.get("to") or "payer"
        description = _truncate(params.get("description") or "", 120)
        label = f"Invoice for {amount} {currency} to {payer}".strip()
        if description:
            return f"{label} ({description})"
        return label
    if action == "withdraw":
        amount = params.get("amount") or "amount"
        phone = params.get("phone_number") or "recipient"
        return f"Withdrawal {amount} to {phone}"
    if action == "add_to_itinerary":
        item_type = params.get("item_type") or "item"
        return f"Added {item_type} to itinerary"
    if action == "remove_from_itinerary":
        target = params.get("title") or params.get("item_id") or "item"
        return f"Removed {target} from itinerary"
    if action == "create_itinerary":
        destination = params.get("destination") or params.get("location") or "trip"
        return f"Created itinerary for {destination}"
    if action == "schedule_meeting":
        target = params.get("target_user")
        return f"Booking link for {target}" if target else "Booking link"
    return action.replace("_", " ")


def _undone_reminder_ids(user_id: int, since: datetime) -> Set[str]:
    """Reminders this user has cancelled by undo since ``since``."""
    rows = ActionReceipt.objects.filter(
        user_id=user_id, action="cancel_reminder", status="success", created_at__gte=since,
    ).values_list("params", flat=True)
    return {str((params or {}).get("reminder_id")) for params in rows}


def _was_undone(receipt: ActionReceipt, undone_ids: Set[str]) -> bool:
    if receipt.status == "cancelled":
        return True  # Undo edited the row itself before #437.
    reminder_id = (receipt.undo_params or {}).get("reminder_id")
    return receipt.status == "success" and bool(reminder_id) and str(reminder_id) in undone_ids


def mark_undone(user_id: int, receipts: Iterable[ActionReceipt]) -> List[ActionReceipt]:
    """Set ``undone`` on each of one user's receipts, in memory only."""
    receipt_list = list(receipts)
    if receipt_list:
        oldest = min(receipt.created_at for receipt in receipt_list)
        undone_ids = _undone_reminder_ids(user_id, oldest)
        for receipt in receipt_list:
            receipt.undone = _was_undone(receipt, undone_ids)
    return receipt_list


def shown_status(receipt: ActionReceipt) -> str:
    """The status to show: the stored one, or "cancelled" once undone."""
    if getattr(receipt, "undone", False):
        return "cancelled"
    return receipt.status or "success"


def format_receipt_summary(receipt: ActionReceipt) -> str:
    summary = summarize_action(receipt.action, receipt.params or {})
    status = shown_status(receipt)
    if status == "error":
        return f"Failed: {summary}"
    if status == "cancelled":
        return f"Cancelled: {summary}"
    if status == "pending":
        return f"Not sure it happened: {summary}"
    return summary


def format_receipt_list(receipts: Iterable[ActionReceipt]) -> str:
    receipt_list = list(receipts)
    if not receipt_list:
        return "No recent actions recorded yet."
    lines = ["Recent actions:"]
    for idx, receipt in enumerate(receipt_list, start=1):
        timestamp = timezone.localtime(receipt.created_at).strftime("%b %d %H:%M")
        summary = format_receipt_summary(receipt)
        lines.append(f"{idx}. {timestamp} - {summary}")
    return "\n".join(lines)


def build_confirmation_prompt(action: str, params: Dict[str, Any]) -> str:
    summary = summarize_action(action, params or {})
    return (
        f"Please confirm I should proceed: {summary}. "
        "Reply 'yes' to continue or 'cancel' to stop."
    )


def _create_receipt(
    *,
    user_id: int,
    room_id: Optional[int],
    action: str,
    service: str,
    params: Optional[Dict[str, Any]],
    result: Optional[Dict[str, Any]],
    status: str,
    reason: str = "",
) -> ActionReceipt:
    policy = get_action_policy(action)
    reversible = bool(policy.get("reversible"))
    undo_action = policy.get("undo_action") if reversible else ""
    undo_params: Dict[str, Any] = {}
    result = result or {}

    if reversible and action == "set_reminder":
        reminder_id = result.get("reminder_id") or (params or {}).get("reminder_id")
        if reminder_id:
            undo_params["reminder_id"] = reminder_id

    # Append-only: each execution gets its own receipt row so the audit
    # trail is never overwritten and undo state cannot be resurrected.
    return ActionReceipt.objects.create(
        user_id=user_id,
        room_id=room_id,
        action=normalize_action(action),
        service=service or "",
        params=_sanitize_payload(params or {}),
        result=_sanitize_payload(result or {}),
        status=status,
        reversible=reversible,
        undo_action=undo_action or "",
        undo_params=undo_params,
        reason=redact_secrets(str(reason or "")),
    )


def _record_receipt_event(user_id: int, room_id: Optional[int], action: str, status: str) -> None:
    try:
        record_event("action_receipt", {
            "user_id": user_id,
            "room_id": room_id,
            "action": action,
            "status": status,
        })
    except Exception:
        pass


async def record_action_receipt(
    *,
    user_id: int,
    room_id: Optional[int],
    action: str,
    service: str,
    params: Optional[Dict[str, Any]],
    result: Optional[Dict[str, Any]],
    status: str,
    reason: str = "",
) -> Optional[ActionReceipt]:
    if not user_id or not action:
        return None
    receipt = await sync_to_async(_create_receipt)(
        user_id=user_id, room_id=room_id, action=action, service=service,
        params=params, result=result, status=status, reason=reason,
    )
    # A command that ran and failed is no fault of the shell, so the error-rate watch leaves it out.
    failed_by_itself = status == "error" and action == "run_command" and (result or {}).get("exit_code")
    _record_receipt_event(user_id, room_id, action, "command_failed" if failed_by_itself else status)
    return receipt


def attach_receipt_to_result(result: Dict[str, Any], receipt: Optional[ActionReceipt]) -> Dict[str, Any]:
    if not isinstance(result, dict) or not receipt:
        return result
    if not should_include_receipt(receipt.action):
        return result
    undo_hint = "Say 'undo' to cancel it." if receipt.reversible else ""
    result["receipt"] = {
        "id": receipt.id,
        "summary": format_receipt_summary(receipt),
        "reversible": receipt.reversible,
        "undo_hint": undo_hint,
    }
    return result


async def fetch_recent_receipts(
    *,
    user_id: int,
    room_id: Optional[int] = None,
    limit: int = 3,
    reversible_only: bool = False,
    since_minutes: int = 1440,
) -> List[ActionReceipt]:
    if not user_id:
        return []
    since = timezone.now() - timedelta(minutes=since_minutes)

    def _query():
        qs = ActionReceipt.objects.filter(user_id=user_id, created_at__gte=since)
        if room_id:
            qs = qs.filter(room_id=room_id)
        qs = qs.order_by("-created_at", "-id")
        if reversible_only:
            receipts = mark_undone(user_id, qs.filter(reversible=True, status="success"))
            return [receipt for receipt in receipts if not receipt.undone][:limit]
        return mark_undone(user_id, qs[:limit])

    return await sync_to_async(_query)()


async def undo_last_action(
    *,
    user_id: int,
    room_id: Optional[int] = None,
) -> Dict[str, Any]:
    receipts = await fetch_recent_receipts(
        user_id=user_id,
        room_id=room_id,
        limit=1,
        reversible_only=True,
        since_minutes=1440,
    )
    if not receipts:
        return {"status": "noop", "message": "I could not find a reversible action to undo."}

    receipt = receipts[0]
    if receipt.undo_action == "cancel_reminder":
        return await _undo_reminder(receipt)

    return {"status": "noop", "message": "I cannot undo that action, but I can help adjust it."}


async def _undo_reminder(receipt: ActionReceipt) -> Dict[str, Any]:
    from chatbot.models import Reminder

    reminder_id = (receipt.undo_params or {}).get("reminder_id")
    if not reminder_id:
        return {"status": "error", "message": "I could not find the reminder to cancel."}

    def _cancel():
        mine = Reminder.objects.filter(id=reminder_id, user_id=receipt.user_id)
        with transaction.atomic():
            # A queryset update: Reminder.save() refuses a time that is due or past.
            cancelled = mine.filter(status="pending").update(status="cancelled")
            if cancelled:
                _create_receipt(
                    user_id=receipt.user_id,
                    room_id=receipt.room_id,
                    action="cancel_reminder",
                    service="reminder",
                    params={"reminder_id": reminder_id},
                    result={"status": "cancelled"},
                    status="success",
                )
            return bool(cancelled), mine.first()

    cancelled, reminder = await sync_to_async(_cancel)()
    if not reminder:
        return {"status": "error", "message": "I could not find that reminder."}
    if not cancelled:
        return {"status": "noop", "message": f"That reminder is already {reminder.status}."}
    _record_receipt_event(receipt.user_id, receipt.room_id, "cancel_reminder", "success")

    when_text = timezone.localtime(reminder.scheduled_time).strftime("%b %d %H:%M")
    return {"status": "success", "message": f"Cancelled the reminder (was scheduled for {when_text})."}
