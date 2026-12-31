from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Dict, NamedTuple, Optional
from urllib.parse import urlparse

from asgiref.sync import sync_to_async
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

ITEM_TYPES = ("flight", "hotel", "bus", "transfer", "event", "activity", "restaurant", "other")
MAX_TEXT = 255
MAX_LINK = 200
MAX_AMOUNT = Decimal("9999999999.99")
_is_web_link = URLValidator(schemes=["http", "https"])


class TripInputError(ValueError):
    """What the person has to supply before anything is saved."""


def _refused(message: str) -> Dict[str, Any]:
    """Something to put right in the call. The mark keeps it from counting as a failure of the trip service."""
    return {"status": "error", "message": message, "harness_refusal": True}


class When(NamedTuple):
    at: datetime
    date_only: bool


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _is_placeholder_url(url: Optional[str]) -> bool:
    """True when a booking URL is empty or a dead amadeus.com placeholder.

    Hostname-based rather than substring-based so a crafted URL (e.g.
    ``https://evil.com/?next=amadeus.com`` or ``amadeus.com.evil.com``)
    cannot spoof the check.
    """
    if not url:
        return True
    try:
        host = (urlparse(str(url)).hostname or "").lower()
    except Exception:
        return True
    return host == "amadeus.com" or host.endswith(".amadeus.com")


def _when(params: Dict[str, Any], key: str, example: str, required: bool = True) -> Optional[When]:
    """Read a date the person gave. A missing or unreadable one is never guessed."""
    value = params.get(key)
    text = value.isoformat() if isinstance(value, datetime) else str(value or "").strip()
    if not text:
        if required:
            raise TripInputError(f"{key} is needed, for example {example}. Nothing was saved.")
        return None
    try:
        day = parse_date(text)
        at = datetime.combine(day, datetime.min.time()) if day else parse_datetime(text)
        if at is not None:
            return When(timezone.make_aware(at) if timezone.is_naive(at) else at, bool(day))
    except (ValueError, OverflowError):
        pass
    raise TripInputError(f"{key} is not a date I can read. Use {example}. Nothing was saved.")


def _check_order(start: When, end: Optional[When], key: str) -> None:
    if end is None:
        return
    before = end.at.date() < start.at.date() if end.date_only or start.date_only else end.at < start.at
    if before:
        raise TripInputError(f"{key} is before the start. Nothing was saved.")


def _text(params: Dict[str, Any], key: str, required: bool = False) -> Optional[str]:
    text = str(params.get(key) or "").strip()
    if required and not text:
        raise TripInputError(f"{key} is needed. Nothing was saved.")
    if len(text) > MAX_TEXT:
        raise TripInputError(f"{key} is too long (at most {MAX_TEXT} characters). Nothing was saved.")
    return text or None


def _amount(params: Dict[str, Any], key: str) -> Optional[Decimal]:
    value = params.get(key)
    if value is None or value == "":
        return None
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if 0 <= amount <= MAX_AMOUNT:
            return amount
    except InvalidOperation:
        pass
    raise TripInputError(f"{key} must be an amount in shillings, digits only. Nothing was saved.")


def _link(params: Dict[str, Any], key: str) -> Optional[str]:
    link = str(params.get(key) or "").strip()
    if not link:
        return None
    try:
        _is_web_link(link)
    except ValidationError:
        raise TripInputError(f"{key} must be a full http or https address. Nothing was saved.") from None
    if len(link) > MAX_LINK:
        raise TripInputError(f"{key} is too long (at most {MAX_LINK} characters). Nothing was saved.")
    return link


def _trip(params: Dict[str, Any]) -> Dict[str, Any]:
    """The trip that the call asks for: what is saved, and what the check looks for."""
    title = _text(params, "title", required=True)
    start = _when(params, "start_date", "2026-12-24")
    end = _when(params, "end_date", "2026-12-27")
    _check_order(start, end, "end_date")
    return {"title": title, "start_date": start.at, "end_date": end.at, "budget_ksh": _amount(params, "budget_ksh")}


def _item(params: Dict[str, Any]) -> Dict[str, Any]:
    """The same for one item of a trip."""
    item_type = str(params.get("item_type") or "").strip().lower()
    if item_type not in ITEM_TYPES:
        raise TripInputError(f"item_type must be one of: {', '.join(ITEM_TYPES)}.")
    title = _text(params, "title", required=True)
    start = _when(params, "start_datetime", "2026-12-24T19:00")
    end = _when(params, "end_datetime", "2026-12-24T22:00", required=False)
    _check_order(start, end, "end_datetime")
    date_only = [key for key, when in (("start_datetime", start), ("end_datetime", end)) if when and when.date_only]
    return {
        "item_type": item_type,
        "title": title,
        "description": str(params.get("description") or "").strip() or None,
        "start_datetime": start.at,
        "end_datetime": end.at if end else None,
        "location_name": _text(params, "location"),
        "price_ksh": _amount(params, "price_ksh"),
        "booking_url": _link(params, "booking_url"),
        "metadata": {"date_only": date_only} if date_only else {},
    }


def _shown(at: Optional[datetime], date_only: bool = False) -> Optional[str]:
    if not at:
        return None
    local = timezone.localtime(at)
    return local.date().isoformat() if date_only else local.isoformat()


def _fit(name: Any, title: str) -> tuple:
    """How well a given name fits a saved one: the same is best, then the longer shared part. (False, 0): not at all."""
    name, title = (" ".join(str(text or "").lower().split()) for text in (name, title))
    return name == title, min(len(name), len(title)) if name in title or title in name else 0


def _removed_facts(item) -> Dict[str, Any]:
    """No saved text: only view_itinerary returns that."""
    shown = _shown_item(item)
    return {
        "item_id": shown["id"],
        "item_type": shown["type"] if shown["type"] in ITEM_TYPES else "other",
        "start_datetime": shown["start_datetime"],
    }


def _shown_item(item) -> Dict[str, Any]:
    metadata = item.metadata if isinstance(item.metadata, dict) else {}
    date_only = metadata.get("date_only") or []
    # The old search saved 0 when it had no price.
    price = None if not item.price_ksh and "raw_result" in metadata else item.price_ksh
    return {
        "id": item.id,
        "type": item.item_type,
        "title": item.title,
        "description": item.description,
        "start_datetime": _shown(item.start_datetime, "start_datetime" in date_only),
        "end_datetime": _shown(item.end_datetime, "end_datetime" in date_only),
        "location": item.location_name,
        "price_ksh": float(price) if price is not None else None,
        "status": item.status,
        "booking_url": None if _is_placeholder_url(item.booking_url) else item.booking_url,
    }


class ItineraryConnector:
    """Create, view and update the person's own trips. It never books."""

    @staticmethod
    def _match_itinerary(qs, itinerary_id):
        """Resolve an itinerary from a qs given a possibly-fuzzy reference.

        The LLM sometimes passes a title ("Mombasa Getaway") instead of a numeric
        id, which used to crash the id lookup. Accept an int id, fall back to a
        title match, then to the active / most-recent itinerary.
        """
        iid = _as_int(itinerary_id)
        if iid is not None:
            return qs.filter(id=iid).first()
        if isinstance(itinerary_id, str) and itinerary_id.strip():
            match = qs.filter(title__icontains=itinerary_id.strip()).first()
            if match:
                return match
        newest = qs.order_by('-created_at', '-id')
        return newest.filter(status='active').first() or newest.first()

    @staticmethod
    def _names_no_trip(trips, reference) -> bool:
        """True when a trip is named and there is none like it. Another trip is never changed instead."""
        named = str(reference or "").strip()
        return bool(named) and _as_int(named) is None and not trips.filter(title__icontains=named).exists()

    async def execute(self, parameters: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        action = parameters.get("action")

        if action == "create_itinerary":
            return await self.create_itinerary(parameters, context)
        if action == "view_itinerary":
            return await self.view_itinerary(parameters, context)
        if action == "add_to_itinerary":
            return await self.add_to_itinerary(parameters, context)
        if action == "remove_from_itinerary":
            return await self.remove_from_itinerary(parameters, context)

        return {"status": "error", "message": f"Unknown itinerary action: {action}"}

    async def verify(self, parameters: Dict[str, Any], result: Dict[str, Any], context: Dict[str, Any]) -> Optional[bool]:
        """Is the trip or item there as asked, or the removed item gone? None: the answer does not say which one."""
        from travel.models import Itinerary, ItineraryItem

        action, user_id = parameters.get("action"), context.get("user_id")
        saved = result.get("itinerary_id" if action == "create_itinerary" else "item_id")
        if not saved:
            return None
        if action == "create_itinerary":
            found = Itinerary.objects.filter(id=saved, user_id=user_id, **_trip(parameters))
        elif action == "add_to_itinerary":
            found = ItineraryItem.objects.filter(id=saved, itinerary__user_id=user_id, **_item(parameters))
        elif action == "remove_from_itinerary":
            return not await sync_to_async(ItineraryItem.objects.filter(id=saved).exists)()
        else:
            return None
        return await sync_to_async(found.exists)()

    async def create_itinerary(self, parameters: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        user_id = context.get("user_id")
        if not user_id:
            return {"status": "error", "message": "User context missing"}

        from travel.models import Itinerary

        try:
            trip = _trip(parameters)
        except TripInputError as exc:
            return _refused(str(exc))

        itin = await sync_to_async(Itinerary.objects.create)(
            user_id=user_id, region="worldwide", status="active", **trip,
        )

        return {
            "status": "success",
            "itinerary_id": itin.id,
            "message": "Itinerary created",
            "title": itin.title,
            "start_date": _shown(itin.start_date, date_only=True),
            "end_date": _shown(itin.end_date, date_only=True),
        }

    async def view_itinerary(self, parameters: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        user_id = context.get("user_id")
        if not user_id:
            return {"status": "error", "message": "User context missing"}

        from travel.models import Itinerary

        itinerary_id = parameters.get("itinerary_id")

        def _get_itin():
            qs = Itinerary.objects.filter(user_id=user_id)
            return self._match_itinerary(qs, itinerary_id)

        itin = await sync_to_async(_get_itin)()
        if not itin:
            return _refused("No itinerary found")

        items = await sync_to_async(lambda: list(itin.items.order_by('start_datetime')[:20]))()

        return {
            "status": "success",
            "itinerary": {
                "id": itin.id,
                "title": itin.title,
                "status": itin.status,
                "start_date": _shown(itin.start_date, date_only=True),
                "end_date": _shown(itin.end_date, date_only=True),
                "budget_ksh": float(itin.budget_ksh) if itin.budget_ksh is not None else None,
                "items": [_shown_item(item) for item in items],
            }
        }

    async def add_to_itinerary(self, parameters: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        user_id = context.get("user_id")
        if not user_id:
            return {"status": "error", "message": "User context missing"}

        from travel.models import Itinerary, ItineraryItem

        try:
            wanted = _item(parameters)
        except TripInputError as exc:
            return _refused(str(exc))

        reference = parameters.get("itinerary_id")

        def _create_item():
            trips = Itinerary.objects.filter(user_id=user_id)
            if self._names_no_trip(trips, reference):
                return None
            itin = self._match_itinerary(trips, reference)
            if not itin:
                return None
            return ItineraryItem.objects.create(itinerary=itin, status="planned", **wanted)

        item = await sync_to_async(_create_item)()
        if not item:
            return _refused("No itinerary found. Nothing was saved.")

        return {
            "status": "success",
            "message": "Item added to itinerary",
            "item_id": item.id,
            "itinerary_id": item.itinerary_id,
            "trip_start_date": _shown(item.itinerary.start_date, date_only=True),
            "trip_end_date": _shown(item.itinerary.end_date, date_only=True),
        }

    async def remove_from_itinerary(self, parameters: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        user_id = context.get("user_id")
        if not user_id:
            return {"status": "error", "message": "User context missing"}

        from travel.models import Itinerary, ItineraryItem
        import re

        # Resolve the item id (LLM may pass it as an int, or a string like "item 3").
        raw_item_id = parameters.get("item_id") or parameters.get("id")
        item_id = None
        if isinstance(raw_item_id, int):
            item_id = raw_item_id
        elif isinstance(raw_item_id, str):
            match = re.search(r"\d+", raw_item_id)
            if match:
                item_id = int(match.group())

        itinerary_id = parameters.get("itinerary_id")
        title = parameters.get("title") or parameters.get("name")

        def _resolve_itin():
            qs = Itinerary.objects.filter(user_id=user_id)
            return None if self._names_no_trip(qs, itinerary_id) else self._match_itinerary(qs, itinerary_id)

        def _delete():
            # Prefer an exact id match scoped to the user's own itineraries.
            if item_id:
                item = ItineraryItem.objects.filter(
                    id=item_id, itinerary__user_id=user_id
                ).first()
                if item:
                    fit = _fit(title, item.title)
                    best = max(_fit(title, other.title) for other in item.itinerary.items.all())
                    if str(title or "").strip() and (not any(fit) or best > fit):
                        # Without the item's own name: only view_itinerary returns saved text.
                        return None, (f"The name you gave is not the name of item {item.id}. Nothing was removed. "
                                      "View the itinerary and pass the id of the item you mean.")
                    facts = _removed_facts(item)
                    item.delete()
                    return facts, None

            # Fall back to a title match within the target/active itinerary.
            itin = _resolve_itin()
            if not itin:
                return None, "No itinerary found"
            if title:
                item = max(itin.items.filter(title__icontains=title), key=lambda item: _fit(title, item.title), default=None)
                if item:
                    facts = _removed_facts(item)
                    item.delete()
                    return facts, None

            return None, "Couldn't find that item — view the itinerary and pass the item's id."

        facts, error = await sync_to_async(_delete)()
        if error:
            return _refused(error)

        return {"status": "success", "message": "Item removed from the itinerary", **facts}
