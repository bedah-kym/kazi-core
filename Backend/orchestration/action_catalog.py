"""Single source of truth for orchestration actions and policy metadata."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from typing import Any, Dict, Iterable, List, Optional, Tuple


ACTION_CATALOG: List[Dict[str, Any]] = [
    {
        "action": "send_email",
        "aliases": ["email", "send_mail", "mailgun_send_email"],
        "service": "gmail",
        "description": "Send an email to a recipient via the user's connected Gmail account. Use this when the user wants to email someone.",
        "params": {
            "to": {"type": "string", "required": True, "description": "Recipient email address"},
            "subject": {"type": "string", "required": True, "description": "Email subject line"},
            "text": {"type": "string", "required": True, "description": "Plain text body of the email"},
            "html": {"type": "string", "required": False, "description": "Optional HTML body for rich formatting"},
            "from": {"type": "string", "required": False, "description": "Sender email override (defaults to user's Gmail)"},
        },
        "return_description": "Returns status and email ID on success",
        "risk_level": "high",
        "confirmation_policy": "always",
        "capability_gate": "allow_email",
    },
    {
        "action": "send_message",
        "aliases": ["send_whatsapp", "whatsapp", "send_sms", "send_text"],
        "service": "whatsapp",
        "description": "Send a WhatsApp message to a phone number. Use this when the user wants to message someone on WhatsApp.",
        "params": {
            "phone_number": {"type": "string", "required": True, "description": "Recipient phone number in international format (e.g., +254712345678)"},
            "message": {"type": "string", "required": True, "description": "Text content of the message"},
            "media_url": {"type": "string", "required": False, "description": "URL of an image or document to attach"},
        },
        "return_description": "Returns status and message SID on success",
        "risk_level": "high",
        "confirmation_policy": "always",
        "capability_gate": "allow_whatsapp",
    },
    {
        "action": "check_balance",
        "aliases": [],
        "service": "payments",
        "description": "Check the user's wallet balance. Use this when the user asks about their balance or funds.",
        "params": {},
        "return_description": "Returns current wallet balance and currency",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_payments",
    },
    {
        "action": "list_transactions",
        "aliases": [],
        "service": "payments",
        "description": "List the user's recent wallet transactions. Use this when the user asks about their transaction history.",
        "params": {
            "limit": {"type": "integer", "required": False, "description": "Maximum number of transactions to return (default 10)"},
        },
        "return_description": "Returns a list of recent transactions with amount, type, description, and date",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_payments",
    },
    {
        "action": "check_invoice_status",
        "aliases": ["invoice_status"],
        "service": "payments",
        "description": "Check the status of a specific invoice by its ID. Use this when the user asks about a pending invoice.",
        "params": {
            "invoice_id": {"type": "string", "required": True, "description": "The invoice ID to look up"},
        },
        "return_description": "Returns invoice status, amount, and payment details",
        "risk_level": "medium",
        "confirmation_policy": "never",
        "capability_gate": "allow_payments",
    },
    {
        "action": "check_payments",
        "aliases": [],
        "service": "payments",
        "description": "Get an overview of the user's financial status including balance and recent transactions. Use this for a general payments summary.",
        "params": {},
        "return_description": "Returns balance and a summary of recent transactions",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_payments",
    },
    {
        "action": "create_invoice",
        "aliases": ["invoice"],
        "service": "payments",
        "description": "Create an invoice for a specified amount and optionally send it to the payer via email or WhatsApp.",
        "params": {
            "amount": {"type": "number", "required": True, "description": "Invoice amount in the specified currency"},
            "currency": {"type": "string", "required": False, "description": "Currency code (default KES). Examples: KES, USD, EUR"},
            "description": {"type": "string", "required": False, "description": "Description of what the invoice is for"},
            "payer_email": {"type": "string", "required": False, "description": "Email address of the payer to send the invoice to"},
            "phone_number": {"type": "string", "required": False, "description": "Phone number to send the invoice via WhatsApp"},
            "send_via": {"type": "string", "required": False, "description": "Notification channel: 'email', 'whatsapp', or 'both'"},
        },
        "return_description": "Returns invoice ID, payment link, and notification status",
        "risk_level": "high",
        "confirmation_policy": "always",
        "capability_gate": "allow_payments",
    },
    {
        "action": "create_payment_link",
        "aliases": ["payment_link"],
        "service": "payments",
        "description": "Create a shareable IntaSend payment link that anyone can use to pay. Supports M-Pesa and card payments.",
        "params": {
            "amount": {"type": "number", "required": True, "description": "Payment amount"},
            "currency": {"type": "string", "required": False, "description": "Currency code (default KES)"},
            "description": {"type": "string", "required": True, "description": "What the payment is for"},
            "phone_number": {"type": "string", "required": False, "description": "Payer's phone number for M-Pesa STK push"},
            "email": {"type": "string", "required": False, "description": "Payer's email address"},
        },
        "return_description": "Returns the payment link URL and reference ID",
        "risk_level": "high",
        "confirmation_policy": "always",
        "capability_gate": "allow_payments",
    },
    {
        "action": "withdraw",
        "aliases": [],
        "service": "payments",
        "description": "Withdraw funds from the user's wallet to an M-Pesa phone number. This is an irreversible financial action.",
        "params": {
            "amount": {"type": "number", "required": True, "description": "Amount to withdraw in KES"},
            "phone_number": {"type": "string", "required": True, "description": "M-Pesa phone number to send funds to (e.g., +254712345678)"},
        },
        "return_description": "Returns withdrawal status and transaction reference",
        "risk_level": "high",
        "confirmation_policy": "always",
        "capability_gate": "allow_payments",
    },
    {
        "action": "check_status",
        "aliases": ["payment_status"],
        "service": "payments",
        "description": "Check the status of an IntaSend payment by invoice ID.",
        "params": {
            "invoice_id": {"type": "string", "required": True, "description": "The IntaSend invoice/payment ID to check"},
        },
        "return_description": "Returns payment state, amount, and completion details",
        "risk_level": "medium",
        "confirmation_policy": "never",
        "capability_gate": "allow_payments",
    },
    {
        "action": "check_availability",
        "aliases": [],
        "service": "calendly",
        "description": "Fetch the user's upcoming Calendly events and schedule. Use this when the user asks about their calendar.",
        "params": {},
        "return_description": "Returns a list of upcoming events with names, times, and invitee details",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_calendar",
    },
    {
        "action": "schedule_meeting",
        "aliases": ["book_meeting"],
        "service": "calendly",
        "description": "Get the user's Calendly booking link so others can schedule a meeting with them.",
        "params": {
            "target_user": {"type": "string", "required": False, "description": "Name or email of the person to schedule with (optional)"},
        },
        "return_description": "Returns the Calendly booking URL",
        "risk_level": "medium",
        "confirmation_policy": "never",
        "capability_gate": "allow_calendar",
    },
    {
        "action": "create_itinerary",
        "aliases": [],
        "service": "travel",
        "description": "Save a new trip. It always makes a new one; other trips stay as they are. If the user gave no dates, ask for them.",
        "params": {
            "title": {"type": "string", "required": True, "description": "Name for the trip (e.g., 'Mombasa Weekend Trip')"},
            "start_date": {"type": "string", "required": True, "description": "First day, YYYY-MM-DD"},
            "end_date": {"type": "string", "required": True, "description": "Last day, YYYY-MM-DD"},
            "budget_ksh": {"type": "number", "required": False, "description": "Budget in Kenyan shillings, if the user gave one"},
        },
        "return_description": "Returns the new trip's ID, title and dates",
        "risk_level": "medium",
        "confirmation_policy": "never",
        "capability_gate": "allow_travel",
    },
    {
        "action": "view_itinerary",
        "aliases": [],
        "service": "travel",
        "description": "View the details of an itinerary including all added items (flights, hotels, events).",
        "params": {
            "itinerary_id": {"type": "string", "required": False, "description": "Itinerary ID to view. If not provided, shows the most recent active itinerary."},
        },
        "return_description": "Returns the trip's title, dates and budget, and its items with date, place, price and link",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_travel",
    },
    {
        "action": "add_to_itinerary",
        "aliases": [],
        "service": "travel",
        "description": "Save something to a trip. This only notes it down; it does not book or pay. Give only what the user or a source said; if the date is unknown, ask.",
        "params": {
            "item_type": {
                "type": "string", "required": True, "description": "What kind of item it is",
                "enum": ["flight", "hotel", "bus", "transfer", "event", "activity", "restaurant", "other"],
            },
            "title": {"type": "string", "required": True, "description": "Name of the item"},
            "start_datetime": {"type": "string", "required": True, "description": "YYYY-MM-DDTHH:MM, or YYYY-MM-DD if no time is known"},
            "end_datetime": {"type": "string", "required": False, "description": "Same format as start_datetime"},
            "location": {"type": "string", "required": False, "description": "Where it is"},
            "price_ksh": {"type": "number", "required": False, "description": "Price in Kenyan shillings"},
            "booking_url": {"type": "string", "required": False, "description": "Link to the item's page (http or https)"},
            "description": {"type": "string", "required": False, "description": "Short note"},
            "itinerary_id": {"type": "string", "required": False, "description": "Target trip ID. Uses the newest active trip if not specified."},
        },
        "return_description": "Returns the new item's ID and the trip it was saved to",
        "risk_level": "medium",
        "confirmation_policy": "never",
        "capability_gate": "allow_travel",
    },
    {
        "action": "remove_from_itinerary",
        "aliases": [],
        "service": "travel",
        "description": "Remove an item (flight, hotel, bus, transfer, event, or activity) from an itinerary. Use view_itinerary first to get the item's id.",
        "params": {
            "item_id": {"type": "string", "required": False, "description": "ID of the itinerary item to remove (get it from view_itinerary)"},
            "title": {"type": "string", "required": False, "description": "Item name to match if the id is unknown (matches within the active/target itinerary)"},
            "itinerary_id": {"type": "string", "required": False, "description": "Target itinerary ID. Uses the active itinerary if not specified."},
        },
        "return_description": "Confirms which item was removed",
        "risk_level": "medium",
        "confirmation_policy": "always",
        "capability_gate": "allow_travel",
    },
    {
        "action": "search_info",
        "aliases": ["search", "lookup", "research"],
        "service": "search",
        "description": "Look up information on a topic. Web search runs only when a backend is configured (Anthropic's native search, or a registered search backend); with none it reports that web search is unavailable.",
        "params": {
            "query": {"type": "string", "required": True, "description": "The search query to look up"},
        },
        "return_description": "Search results when a backend is configured, otherwise a notice that web search is unavailable",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_web_search",
    },
    {
        "action": "get_weather",
        "aliases": ["weather", "forecast"],
        "service": "weather",
        "description": "Get current weather conditions for a city including temperature, humidity, and description.",
        "params": {
            "city": {"type": "string", "required": True, "description": "City name to get weather for (e.g., Nairobi, London, Dubai)"},
        },
        "return_description": "Returns temperature (Celsius), feels_like, humidity, wind_speed, and weather description",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_web_search",
    },
    {
        "action": "search_gif",
        "aliases": ["gif"],
        "service": "gif",
        "description": "Search for a GIF on GIPHY matching a keyword or phrase.",
        "params": {
            "query": {"type": "string", "required": True, "description": "Search term for the GIF (e.g., 'happy dance', 'thumbs up')"},
        },
        "return_description": "Returns a GIF URL",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_web_search",
    },
    {
        "action": "convert_currency",
        "aliases": ["convert", "exchange"],
        "service": "currency",
        "description": "Convert an amount from one currency to another using live exchange rates.",
        "params": {
            "amount": {"type": "number", "required": True, "description": "Amount to convert"},
            "from_currency": {"type": "string", "required": True, "description": "Source currency ISO code (e.g., USD, KES, EUR)"},
            "to_currency": {"type": "string", "required": True, "description": "Target currency ISO code (e.g., KES, USD, GBP)"},
        },
        "return_description": "Returns converted amount and the exchange rate used",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_web_search",
    },
    {
        "action": "set_reminder",
        "aliases": ["remind"],
        "service": "reminder",
        "description": "Create a scheduled reminder that will notify the user at the specified time. The reminder's room is always used; Telegram is added when the user is away, and email/WhatsApp only when requested and set up on this install.",
        "params": {
            "content": {"type": "string", "required": True, "description": "What to remind the user about"},
            "time": {"type": "string", "required": True, "description": "When to send the reminder. Accepts ISO datetime (2026-03-15T10:00:00) or relative time (in 30 minutes, tomorrow at 9am)"},
            "priority": {"type": "string", "required": False, "description": "Priority level: 'low', 'medium', or 'high' (default medium)"},
            "delivery": {"type": "string", "required": False, "description": "Extra delivery channel; the reminder's room is always used: 'auto' (default, adds Telegram when the user is away), 'in_app' (room only), 'email', or 'whatsapp'"},
            "urgent": {"type": "boolean", "required": False, "description": "Set true when the user must not miss this (exam, meeting, flight, deadline). Adds email with retries when email is set up."},
        },
        "return_description": "Returns reminder ID and scheduled time confirmation",
        "risk_level": "medium",
        "confirmation_policy": "never",
        "capability_gate": "allow_reminders",
    },
    {
        "action": "list_reminders",
        "aliases": ["reminders", "upcoming_reminders", "show_reminders"],
        "service": "reminder",
        "description": "List the user's scheduled reminders (upcoming, past, failed) with their delivery channel and status. Always use this tool to check reminders — never search notes or memory.",
        "params": {},
        "return_description": "Returns reminders with id, content, scheduled time, delivery channel, priority, and status",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_reminders",
    },
    {
        "action": "list_notifications",
        "aliases": ["notifications", "inbox"],
        "service": "notification",
        "description": "List the user's recent in-app notifications with read state. Always use this tool to check notifications — never search notes or memory.",
        "params": {},
        "return_description": "Returns notifications with id, event type, title, body, severity, and read state",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": None,
    },
    {
        "action": "check_quotas",
        "aliases": ["quotas", "usage"],
        "service": "quota",
        "description": "Check the user's current usage quotas for searches, LLM tokens, and API calls.",
        "params": {},
        "return_description": "Returns current usage vs limits for each quota category",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": None,
    },
    {
        "action": "send_telegram_message",
        "aliases": ["telegram_send", "tg_message"],
        "service": "telegram",
        "description": "Send a text message via Telegram Bot API to a chat.",
        "params": {
            "chat_id": {"type": "string", "required": True, "description": "Telegram chat ID"},
            "message": {"type": "string", "required": True, "description": "Text content of the message"},
        },
        "return_description": "Returns message_id, chat_id, and sent status",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_telegram",
    },
    {
        "action": "send_telegram_media",
        "aliases": ["tg_media"],
        "service": "telegram",
        "description": "Send a photo, video, document, or audio via Telegram.",
        "params": {
            "chat_id": {"type": "string", "required": True, "description": "Telegram chat ID"},
            "media_url": {"type": "string", "required": True, "description": "Public URL of the media file"},
            "media_type": {"type": "string", "required": False, "description": "photo, video, document, or audio"},
        },
        "return_description": "Returns message_id, chat_id, and media_type",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_telegram",
    },
    {
        "action": "send_telegram_keyboard",
        "aliases": ["tg_keyboard"],
        "service": "telegram",
        "description": "Send a message with inline keyboard buttons via Telegram.",
        "params": {
            "chat_id": {"type": "string", "required": True, "description": "Telegram chat ID"},
            "text": {"type": "string", "required": True, "description": "Message text"},
            "buttons": {"type": "array", "required": True, "description": "Array of button rows"},
        },
        "return_description": "Returns message_id, chat_id, and button count",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_telegram",
    },
    {
        "action": "edit_telegram_message",
        "aliases": ["tg_edit"],
        "service": "telegram",
        "description": "Edit a previously sent Telegram bot message.",
        "params": {
            "chat_id": {"type": "string", "required": True, "description": "Telegram chat ID"},
            "message_id": {"type": "integer", "required": True, "description": "ID of the message to edit"},
            "text": {"type": "string", "required": True, "description": "New text for the message"},
        },
        "return_description": "Returns message_id and edited status",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_telegram",
    },
    {
        "action": "delete_telegram_message",
        "aliases": ["tg_delete"],
        "service": "telegram",
        "description": "Delete a Telegram bot message.",
        "params": {
            "chat_id": {"type": "string", "required": True, "description": "Telegram chat ID"},
            "message_id": {"type": "integer", "required": True, "description": "ID of the message to delete"},
        },
        "return_description": "Returns deleted status",
        "risk_level": "medium",
        "confirmation_policy": "high_risk",
        "capability_gate": "allow_telegram",
    },
    {
        "action": "telegram_health",
        "aliases": ["tg_health"],
        "service": "telegram",
        "description": "Check whether the Telegram bot is configured and reachable.",
        "params": {},
        "return_description": "Returns bot username, ID, and status",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_telegram",
    },
    {
        "action": "run_command",
        "aliases": ["run_shell", "shell_command"],
        "service": "shell",
        "description": (
            "Run a shell command in this room's workspace. The system prompt states "
            "the operating system, shell and sandbox profile in use."
        ),
        "params": {
            "command": {"type": "string", "required": True, "description": "The command line to run."},
            "cwd": {"type": "string", "required": False, "description": "Working directory, relative to the workspace root."},
            "timeout_s": {"type": "integer", "required": False, "description": "Timeout in seconds (capped by the sidecar)."},
            "network": {"type": "string", "required": False, "description": "Set to 'bridge' when the command or a script it runs needs the network (ping, DNS, fetch)."},
        },
        "return_description": "Returns stdout, stderr, and exit_code.",
        "risk_level": "high",
        "confirmation_policy": "always",
        "capability_gate": None,
        "router_required": False,
    },
    {
        "action": "generate_speech",
        "aliases": ["speak", "text_to_speech", "tts", "sing"],
        "service": "voice",
        "description": (
            "Put a voice note in this chat: the text read aloud, with its words shown under the "
            "player. Prefer this when the user asks you to sing, speak, or play something aloud."
        ),
        "params": {
            "text": {"type": "string", "required": True, "description": "The words to speak or sing."},
            "voice": {"type": "string", "required": False, "description": "Voice name (defaults to the configured voice)."},
            "format": {"type": "string", "required": False, "description": "Audio format: mp3 (default), opus or wav."},
        },
        "return_description": "Says whether the voice note is in the chat, with its message id, format and size.",
        "risk_level": "low",
        "confirmation_policy": "never",
        "capability_gate": "allow_voice",
        "router_required": False,
    },
]


SERVICE_METADATA: Dict[str, Dict[str, Any]] = {
    "gmail": {"description": "Send emails from a connected Gmail account."},
    "mailgun": {"description": "Legacy alias for Gmail send-only.", "action_aliases": {"send_email": "send_email"}},
    "whatsapp": {"description": "Send WhatsApp messages using the system account."},
    "payments": {"description": "Payment actions for wallet, invoices, links, and status."},
    "calendly": {"description": "Calendly scheduling actions."},
    "travel": {"description": "Trips: create, view, add and remove items. No search or booking."},
    "search": {"description": "Web search actions."},
    "weather": {"description": "Weather lookup actions."},
    "gif": {"description": "GIF search actions."},
    "currency": {"description": "Currency conversion actions."},
    "reminder": {"description": "Reminder scheduling actions."},
    "quota": {"description": "Usage and quota checks."},
    "schedule": {"description": "Scheduled trigger service."},
    "telegram": {"description": "Telegram Bot API actions for messaging and interaction."},
    "shell": {"description": "Sandboxed shell execution on the shell-exec host."},
    "voice": {"description": "Text-to-speech generation for voice-note delivery."},
}


SERVICE_TRIGGERS: Dict[str, List[Dict[str, Any]]] = {
    "payments": [
        {
            "event": "payment.completed",
            "description": "When a payment is completed",
            "payload_fields": ["invoice_id", "amount", "email", "state"],
        },
        {
            "event": "payment.failed",
            "description": "When a payment fails",
            "payload_fields": ["invoice_id", "amount", "email", "state"],
        },
        {
            "event": "payment.updated",
            "description": "When a payment status updates",
            "payload_fields": ["invoice_id", "amount", "email", "state"],
        },
    ],
    "calendly": [
        {
            "event": "invitee.created",
            "description": "When a Calendly invitee is created",
            "payload_fields": ["uri", "email", "name"],
        },
        {
            "event": "invitee.canceled",
            "description": "When a Calendly invitee cancels",
            "payload_fields": ["uri", "email", "name"],
        },
    ],
    "schedule": [
        {
            "event": "cron",
            "description": "Cron schedule trigger",
            "payload_fields": ["cron", "timezone"],
        },
    ],
}


# Which actions save or send something, and who can see it (docs/contracts/tool-schema.md).
# run_command says neither: nobody can know what a command changes, so only its exit code counts.
_WRITES = {
    "self": {"create_itinerary", "add_to_itinerary", "remove_from_itinerary", "set_reminder"},
    "room": {"generate_speech"},
    "outside": {
        "send_email", "send_message", "create_invoice", "create_payment_link", "withdraw", "send_telegram_message",
        "send_telegram_media", "send_telegram_keyboard", "edit_telegram_message", "delete_telegram_message",
    },
}
_READS = {
    "check_balance", "list_transactions", "check_invoice_status", "check_payments", "check_status", "check_availability",
    "schedule_meeting", "view_itinerary", "search_info", "get_weather", "search_gif", "convert_currency",
    "list_reminders", "list_notifications", "check_quotas", "telegram_health",
}
_CHECKED = {
    "set_reminder": ["content"], "generate_speech": ["text"],
    "create_itinerary": ["title"], "add_to_itinerary": ["title"], "remove_from_itinerary": ["title", "item_id"],
}
# A service takes these and gives an id for them. Kazi cannot look them up afterwards.
_ACCEPTED = {
    "send_email": ["subject"], "send_telegram_message": ["message"], "send_telegram_media": ["media_url"],
    "send_telegram_keyboard": ["text"], "edit_telegram_message": ["text"], "delete_telegram_message": ["message_id"],
}

_ACTION_INDEX: Dict[str, Dict[str, Any]] = {item["action"]: item for item in ACTION_CATALOG}
_ALIAS_INDEX: Dict[str, str] = {}
for item in ACTION_CATALOG:
    canonical = item["action"]
    if canonical in _READS:
        item["mutates_state"] = False
    for reaches, writes in _WRITES.items():
        if canonical in writes:
            item.update(mutates_state=True, reaches=reaches)
    if canonical in _CHECKED:
        item["postcondition"] = {"kind": "record", "target": _CHECKED[canonical]}
    if canonical in _ACCEPTED:
        item["postcondition"] = {"kind": "accepted", "target": _ACCEPTED[canonical], "wait_s": 0}
    _ALIAS_INDEX[canonical] = canonical
    for alias in item.get("aliases") or []:
        _ALIAS_INDEX[str(alias).strip().lower()] = canonical


def register_actions(entries: List[Dict[str, Any]]) -> None:
    """
    Dynamically register action catalog entries (from connector plugins).

    This merges new entries into the catalog, updating indexes.
    Existing actions with the same name are overwritten.
    """
    for raw_entry in entries:
        entry = deepcopy(raw_entry)
        action_name = entry.get("action")
        if not action_name:
            continue
        existing_entry: Optional[Dict[str, Any]] = None
        # Remove any existing entry with the same action name
        for i, existing in enumerate(ACTION_CATALOG):
            if existing["action"] == action_name:
                existing_entry = existing
                ACTION_CATALOG[i] = entry
                break
        else:
            ACTION_CATALOG.append(entry)
        if "router_required" not in entry:
            if existing_entry is not None:
                entry["router_required"] = existing_entry.get("router_required", True)
            else:
                # Dynamic/plugin-only actions should not be required in MCPRouter.
                entry["router_required"] = False
        # Update indexes
        _ACTION_INDEX[action_name] = entry
        _ALIAS_INDEX[action_name] = action_name
        for alias in entry.get("aliases") or []:
            _ALIAS_INDEX[str(alias).strip().lower()] = action_name


def resolve_action_alias(action: Optional[str]) -> str:
    if not action:
        return ""
    return _ALIAS_INDEX.get(str(action).strip().lower(), str(action).strip().lower())


def get_action_definition(action: Optional[str]) -> Optional[Dict[str, Any]]:
    canonical = resolve_action_alias(action)
    definition = _ACTION_INDEX.get(canonical)
    if not definition:
        return None
    return deepcopy(definition)


def iter_action_definitions() -> List[Dict[str, Any]]:
    return deepcopy(ACTION_CATALOG)


def get_supported_actions(include_aliases: bool = False) -> List[str]:
    actions = [item["action"] for item in ACTION_CATALOG]
    if not include_aliases:
        return actions
    aliases: List[str] = []
    for item in ACTION_CATALOG:
        aliases.extend(item.get("aliases") or [])
    return actions + aliases


def get_required_params(action: Optional[str]) -> List[str]:
    definition = get_action_definition(action)
    if not definition:
        return []
    required: List[str] = []
    for param_name, spec in (definition.get("params") or {}).items():
        if spec.get("required"):
            required.append(param_name)
    return required


def is_high_risk_action(action: Optional[str]) -> bool:
    definition = get_action_definition(action)
    if not definition:
        return False
    return str(definition.get("risk_level") or "").lower() == "high"


def requires_confirmation(action: Optional[str]) -> bool:
    definition = get_action_definition(action)
    if not definition:
        return False
    return str(definition.get("confirmation_policy") or "").lower() == "always"


def get_capability_gate(action: Optional[str]) -> Optional[str]:
    definition = get_action_definition(action)
    if not definition:
        return None
    return definition.get("capability_gate")


def build_capabilities_catalog() -> Dict[str, Any]:
    by_service: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for item in ACTION_CATALOG:
        service = str(item.get("service") or "")
        if not service:
            continue
        by_service[service].append(
            {
                "name": item["action"],
                "description": item.get("description") or item["action"].replace("_", " "),
                "params": deepcopy(item.get("params") or {}),
            }
        )

    integrations: List[Dict[str, Any]] = []
    for service in sorted(by_service.keys()):
        meta = SERVICE_METADATA.get(service, {})
        integrations.append(
            {
                "service": service,
                "description": meta.get("description") or "",
                "actions": by_service.get(service) or [],
                "triggers": deepcopy(SERVICE_TRIGGERS.get(service) or []),
            }
        )

    # Keep legacy mailgun alias service for backward compatibility in workflow editor prompts.
    if "mailgun" not in by_service:
        mailgun_meta = SERVICE_METADATA.get("mailgun")
        if mailgun_meta:
            integrations.append(
                {
                    "service": "mailgun",
                    "description": mailgun_meta.get("description") or "",
                    "actions": [
                        {
                            "name": "send_email",
                            "description": "Send an email",
                            "params": deepcopy(_ACTION_INDEX["send_email"].get("params") or {}),
                        }
                    ],
                    "triggers": [],
                }
            )

    integrations.append(
        {
            "service": "schedule",
            "description": SERVICE_METADATA.get("schedule", {}).get("description", ""),
            "actions": [],
            "triggers": deepcopy(SERVICE_TRIGGERS.get("schedule") or []),
        }
    )
    return {"integrations": integrations}


def validate_router_mappings(
    mapped_actions: Iterable[str],
    *,
    allow_unmapped: Optional[Iterable[str]] = None,
) -> Tuple[List[str], List[str]]:
    allowed_unmapped = set(resolve_action_alias(action) for action in (allow_unmapped or []))
    mapped = {resolve_action_alias(action) for action in mapped_actions if action}
    required = {
        item["action"]
        for item in ACTION_CATALOG
        if item.get("router_required", True)
    } - allowed_unmapped
    missing = sorted(required - mapped)
    extra = sorted(mapped - required)
    return missing, extra
