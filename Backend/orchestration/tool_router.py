"""
Tool Router (formerly mcp_router.py — renamed in v0.5).

Routes parsed intents to appropriate connectors/tools.

The "MCP" name predates Anthropic's now-standard Model Context Protocol
and was a source of confusion for OSS readers. `mcp_router.py` remains as
a re-export shim for one cycle for external importers; new code imports
from `orchestration.tool_router`.

The inline connectors defined below (CalendarConnector, SearchConnector,
WeatherConnector, GiphyConnector, CurrencyConnector, ReminderConnector)
are still slated to move into per-file modules under
`Backend/orchestration/connectors/` — see the v0.4 M2-3 note.
"""
import json
import logging
import threading
from typing import Dict, Optional, Any
from datetime import datetime, timedelta, timezone as dt_tz
from django.core.cache import cache
from django_redis import get_redis_connection
from asgiref.sync import sync_to_async
import httpx
from users.encryption import TokenEncryption
from django.contrib.auth import get_user_model
from orchestration.action_catalog import (
    get_action_definition,
    get_capability_gate,
    get_required_params,
    is_high_risk_action,
    requires_confirmation as catalog_requires_confirmation,
    resolve_action_alias,
    validate_router_mappings,
)
from orchestration.contracts import build_orchestration_result
from orchestration.user_preferences import enforce_agent_caps
from .base_connector import BaseConnector
from .security_policy import (
    conservative_capability_prefs,
    sanitize_parameters,
    should_block_action,
    user_has_room_access,
)

logger = logging.getLogger(__name__)


class MCPRouter:
    """
    Central orchestration router that:
    1. Validates intents
    2. Routes to connectors
    3. Manages context and auth
    4. Returns structured data
    """

    # Dialog state helps fill missing parameters when users send follow-ups like
    # "same dates" or provide only the destination after a previous travel query.
    DIALOG_STATE_TTL_SECONDS = 60 * 60 * 6  # 6 hours
    TRAVEL_ACTIONS = {
        "create_itinerary", "add_to_itinerary", "view_itinerary",
    }
    DEFAULT_CAPABILITY_PREFS = {
        "capability_mode": "custom",
        "allow_web_search": True,
        "allow_travel": True,
        "allow_payments": True,
        "allow_reminders": True,
        "allow_whatsapp": True,
        "allow_email": True,
        "allow_calendar": True,
    }
    RATE_LIMIT_PER_HOUR = 100
    _local_rate_lock = threading.Lock()
    _local_rate_counters: Dict[str, int] = {}

    def __init__(self):
        # Single source of truth for action -> connector resolution lives in
        # `connector_registry`. It composes built-in connectors, directory-scanned
        # new-style BaseConnector subclasses, and pip-installed entry points.
        from .connector_registry import discover_connectors

        self.connectors = dict(discover_connectors())
        self._validate_action_connector_integrity()

    def _validate_action_connector_integrity(self) -> None:
        missing, extra = validate_router_mappings(self.connectors.keys())
        if missing:
            logger.warning(
                "Action catalog has entries with no registered connector: %s. "
                "These actions will not be available. Check env vars (e.g. TELEGRAM_BOT_TOKEN).",
                ", ".join(missing),
            )
        if extra:
            logger.warning(
                "Router has connector mappings not present in action catalog: %s",
                ", ".join(extra),
            )

    async def route(self, intent: Dict, user_context: Dict) -> Dict:
        """
        Route an intent to the appropriate connector

        Args:
            intent: Parsed intent from intent_parser
            user_context: User ID, room, preferences, etc.

        Returns:
            Dict with status, data, and metadata
        """
        try:
            raw_action = intent.get("action")
            action = resolve_action_alias(raw_action)
            risk_level = (get_action_definition(action) or {}).get("risk_level", "low")
            requires_confirmation = catalog_requires_confirmation(action)

            # Validate
            validation = await self._validate_request(intent, user_context)
            if not validation["valid"]:
                return build_orchestration_result(
                    status="error",
                    action=action,
                    risk_level=risk_level,
                    requires_confirmation=requires_confirmation,
                    clarification_prompt=validation["reason"] or "",
                    data={},
                    reason=validation["reason"] or "",
                    next_step="clarify",
                )

            required_params = get_required_params(action)
            params = intent.get("parameters") if isinstance(intent.get("parameters"), dict) else {}
            missing_slots = intent.get("missing_slots") or []
            if not isinstance(missing_slots, list):
                missing_slots = []
            for key in required_params:
                if key not in missing_slots and not params.get(key):
                    missing_slots.append(key)
            clarified = str(intent.get("clarifying_question") or "").strip()
            if missing_slots and is_high_risk_action(action):
                question = clarified or f"Before I proceed, I still need: {missing_slots[0].replace('_', ' ')}."
                return build_orchestration_result(
                    status="needs_clarification",
                    action=action,
                    risk_level=risk_level,
                    requires_confirmation=requires_confirmation,
                    clarification_prompt=question,
                    data={"missing_slots": missing_slots},
                    reason="missing_required_parameters",
                    next_step="clarify",
                )
            confidence = intent.get("confidence")
            try:
                confidence_value = float(confidence) if confidence is not None else 1.0
            except (TypeError, ValueError):
                confidence_value = 1.0
            if is_high_risk_action(action) and confidence_value < 0.75 and not intent.get("confirmed"):
                question = clarified or "Please confirm what you want me to do before I proceed."
                return build_orchestration_result(
                    status="needs_clarification",
                    action=action,
                    risk_level=risk_level,
                    requires_confirmation=True,
                    clarification_prompt=question,
                    data={"confidence": confidence_value},
                    reason="ambiguous_high_risk_request",
                    next_step="clarify",
                )

            # Get connector
            connector = self.connectors.get(action)
            if not connector:
                logger.warning(f"No connector for action: {action}")
                return build_orchestration_result(
                    status="error",
                    action=action,
                    risk_level=risk_level,
                    requires_confirmation=requires_confirmation,
                    clarification_prompt=f"Action '{action}' is not supported yet.",
                    data={},
                    reason="unsupported_action",
                )

            # Execute with timeout
            logger.info(f"Routing to connector: {action}")
            parameters = sanitize_parameters(intent.get("parameters") or {})
            if "action" not in parameters:
                parameters["action"] = action

            # Merge missing fields from recent dialog state for continuity
            dialog_state = await self._get_dialog_state(user_context)
            parameters = self._merge_with_dialog_state(parameters, dialog_state)
            parameters = sanitize_parameters(parameters)

            result = await connector.execute(parameters, user_context)

            # Cache result
            await self._cache_result(intent, user_context, result)

            # Persist dialog state for the next turn
            await self._store_dialog_state(user_context, action, parameters, status="success")
            payload = build_orchestration_result(
                status="success",
                action=action,
                risk_level=risk_level,
                requires_confirmation=requires_confirmation,
                data=result if isinstance(result, dict) else {"result": result},
            )
            payload["metadata"] = {
                "cached": False,
                "timestamp": datetime.now().isoformat(),
                "connector": connector.__class__.__name__,
            }
            return payload

        except Exception as e:
            logger.error("MCP routing error: %s", e)
            try:
                await self._store_dialog_state(user_context, action, intent.get("parameters", {}), status="error")
            except Exception:
                pass
            return build_orchestration_result(
                status="error",
                action=resolve_action_alias(intent.get("action")),
                risk_level=(get_action_definition(intent.get("action")) or {}).get("risk_level", "low"),
                requires_confirmation=catalog_requires_confirmation(intent.get("action")),
                clarification_prompt="Something went wrong processing your request. Please try again.",
                data={},
                reason=str(e),
            )

    # ----------------------------
    # Dialog state helpers
    # ----------------------------
    def _is_dialog_compatible(self, new_action: Optional[str], previous_action: Optional[str]) -> bool:
        """
        Decide if we should reuse parameters from the previous intent.
        - Same action => yes
        - Travel actions share common fields => yes
        """
        if not previous_action or not new_action:
            return False
        if new_action == previous_action:
            return True
        if new_action in self.TRAVEL_ACTIONS and previous_action in self.TRAVEL_ACTIONS:
            return True
        return False

    def _dialog_cache_key(self, context: Dict) -> str:
        user_id = context.get("user_id") or "anon"
        room_id = context.get("room_id") or "room"
        return f"dialog_state:{user_id}:{room_id}"

    async def _get_dialog_state(self, context: Dict) -> Optional[Dict]:
        key = self._dialog_cache_key(context)
        try:
            return await sync_to_async(cache.get)(key)
        except Exception as e:
            logger.warning("Dialog state read failed: %s", type(e).__name__)
            return None

    async def _store_dialog_state(self, context: Dict, action: Optional[str], parameters: Dict, status: str = "success"):
        key = self._dialog_cache_key(context)
        state = {
            "action": action,
            "parameters": dict(parameters or {}),
            "status": status,
            "updated_at": datetime.now().isoformat()
        }
        try:
            await sync_to_async(cache.set)(key, state, self.DIALOG_STATE_TTL_SECONDS)
        except Exception as e:
            logger.warning("Dialog state write failed: %s", type(e).__name__)

    def _merge_with_dialog_state(self, current_params: Dict, dialog_state: Optional[Dict]) -> Dict:
        """
        Merge missing parameters from the last compatible intent.
        Only fills empty/None values to avoid overwriting explicit user input.
        """
        if not dialog_state:
            return current_params

        previous_params = dialog_state.get("parameters") or {}
        previous_action = dialog_state.get("action")
        current_action = current_params.get("action")

        if not self._is_dialog_compatible(current_action, previous_action):
            return current_params

        merged = dict(current_params)
        filled = []
        for key, value in previous_params.items():
            if merged.get(key) in (None, "", [], {}):
                merged[key] = value
                filled.append(key)

        if filled:
            merged["_filled_from_dialog_state"] = filled
            merged["_dialog_origin"] = previous_action

        return merged

    async def _validate_request(self, intent: Dict, context: Dict) -> Dict:
        """Validate request against rate limits, auth, etc."""
        user_id = context.get("user_id")
        cache_key = f"mcp_rate:{user_id}"

        current = await self._count_request(cache_key)

        caps_enforced = await sync_to_async(enforce_agent_caps)(user_id)
        if caps_enforced and current >= self.RATE_LIMIT_PER_HOUR:
            return {"valid": False, "reason": "Rate limit exceeded. Try again in an hour."}

        action = resolve_action_alias(intent.get("action"))
        prefs = await self._get_user_prefs(user_id)
        if not self._is_action_allowed(action, prefs):
            return {
                "valid": False,
                "reason": "This action is disabled in your settings. You can enable it in Settings > Integrations.",
            }
        raw_query = intent.get("raw_query") or ""
        if should_block_action(raw_query, action):
            return {
                "valid": False,
                "reason": "I can't run that request. Please rephrase without system or tool instructions.",
            }
        room_id = context.get("room_id")
        if not await user_has_room_access(user_id, room_id):
            return {"valid": False, "reason": "Room access check failed for this request."}
        return {"valid": True, "reason": None}

    async def _count_request(self, cache_key: str) -> int:
        """Increment the hourly request counter.

        Uses the raw Redis client (INCR + EXPIRE) rather than the Django
        cache so the cache's ignore-exceptions mode cannot silently reset
        the counter to zero during an outage. When Redis is unreachable a
        per-process fallback keeps counting instead of failing open.
        """
        try:
            redis = get_redis_connection("default")
            current = int(await sync_to_async(redis.incr)(cache_key))
            await sync_to_async(redis.expire)(cache_key, 3600)
            return current
        except Exception:
            with self._local_rate_lock:
                current = self._local_rate_counters.get(cache_key, 0) + 1
                self._local_rate_counters[cache_key] = current
            return current

    async def _get_user_prefs(self, user_id: Optional[int]) -> Dict[str, Any]:
        if not user_id:
            return dict(self.DEFAULT_CAPABILITY_PREFS)
        User = get_user_model()
        try:
            user = await sync_to_async(User.objects.get)(pk=user_id)
        except User.DoesNotExist:
            return dict(self.DEFAULT_CAPABILITY_PREFS)
        except Exception:
            logger.warning(
                "Capability preference lookup failed for user %s; falling back "
                "to conservative (fail-closed) prefs for sensitive gates.",
                user_id,
            )
            return conservative_capability_prefs(dict(self.DEFAULT_CAPABILITY_PREFS))
        try:
            profile = await sync_to_async(lambda: getattr(user, "profile", None))()
        except Exception:
            logger.warning(
                "Profile read failed for user %s; falling back to conservative "
                "(fail-closed) prefs for sensitive gates.",
                user_id,
            )
            return conservative_capability_prefs(dict(self.DEFAULT_CAPABILITY_PREFS))
        prefs = dict(self.DEFAULT_CAPABILITY_PREFS)
        if profile and profile.notification_preferences:
            prefs.update(profile.notification_preferences)
        return prefs

    def _is_action_allowed(self, action: Optional[str], prefs: Dict[str, Any]) -> bool:
        if not action:
            return True
        gate_key = get_capability_gate(action)
        if gate_key:
            return bool(prefs.get(gate_key, True))
        return True

    async def _cache_result(self, intent: Dict, context: Dict, result: Any):
        """Cache results in Redis for quick retrieval"""
        try:
            cache_key = f"mcp_cache:{resolve_action_alias(intent.get('action'))}:{context.get('user_id')}"
            redis = get_redis_connection("default")

            # Store with 5 min TTL
            cache_data = json.dumps({
                "intent": intent,
                "result": result,
                "timestamp": datetime.now().isoformat()
            })

            await sync_to_async(redis.setex)(cache_key, 300, cache_data)
        except Exception as e:
            logger.error("Cache error: %s", e)


# ============================================
# CONNECTORS (all inherit from base_connector.BaseConnector)
# ============================================


class CalendarConnector(BaseConnector):
    """Real Calendly connector using CalendlyProfile.
    Uses httpx.AsyncClient for non-blocking HTTP in ASGI."""

    name = "calendar"
    actions = ["schedule_meeting", "check_availability"]
    # The OAuth app credentials are needed to connect (and to refresh a token),
    # so without them the routing cannot serve and the actions are not offered.
    required_credentials = ["CALENDLY_CLIENT_ID", "CALENDLY_CLIENT_SECRET"]

    CALENDLY_EVENTS_URL = 'https://api.calendly.com/scheduled_events'
    CALENDLY_TOKEN_URL = 'https://auth.calendly.com/oauth/token'  # nosec B105 — token URL, not a credential

    async def execute(self, parameters: Dict, context: Dict) -> Dict:
        """Execute Calendly actions"""
        from django.contrib.auth import get_user_model

        User = get_user_model()
        user_id = context.get("user_id")
        action = parameters.get("action", "check_availability")
        target_user_name = parameters.get("target_user")

        try:
            try:
                user = await sync_to_async(User.objects.get)(pk=user_id)
            except User.DoesNotExist:
                return {"status": "error", "message": "User not found"}

            try:
                profile = await sync_to_async(lambda: getattr(user, 'calendly', None))()
            except Exception:
                profile = None

            if not profile or not await sync_to_async(lambda: profile.is_connected)():
                return {
                    "status": "error",
                    "message": "You are not connected to Calendly. Please connect first.",
                    "action_required": "connect_calendly"
                }

            if action == "schedule_meeting":
                if target_user_name:
                    target_username = target_user_name.lstrip('@')
                    try:
                        target_user = await sync_to_async(User.objects.get)(username=target_username)
                        target_profile = await sync_to_async(lambda: getattr(target_user, 'calendly', None))()

                        if not target_profile or not await sync_to_async(lambda: target_profile.is_connected)():
                            return {"status": "error", "message": f"User @{target_username} has not connected their Calendly yet."}

                        booking_link = await sync_to_async(lambda: target_profile.booking_link)()
                        return {"status": "success", "type": "booking_link", "booking_link": booking_link, "message": f"Here is the booking link for @{target_username}"}
                    except User.DoesNotExist:
                        return {"status": "error", "message": f"User @{target_username} not found."}
                else:
                    booking_link = await sync_to_async(lambda: profile.booking_link)()
                    if not booking_link:
                        return {"status": "error", "message": "You don't have a booking link configured."}
                    return {"status": "success", "type": "booking_link", "booking_link": booking_link, "message": "Here is your booking link."}

            access_token = await sync_to_async(profile.get_access_token)()
            if not access_token:
                return {"status": "error", "message": "Could not retrieve access token. Please reconnect Calendly.", "action_required": "connect_calendly"}

            user_uri = await sync_to_async(lambda: profile.calendly_user_uri)()

            # Self-heal: if the stored user URI is missing, fetch it from /users/me
            if not user_uri:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    me_resp = await client.get(
                        'https://api.calendly.com/users/me',
                        headers={'Authorization': f'Bearer {access_token}'},
                    )
                    if me_resp.status_code == 200:
                        me_data = me_resp.json()
                        user_uri = (me_data.get('resource') or {}).get('uri') or me_data.get('uri')
                        if user_uri:
                            await sync_to_async(lambda: setattr(profile, 'calendly_user_uri', user_uri) or profile.save())()
                    else:
                        logger.error(
                            "Calendly self-heal /users/me failed: %s %s",
                            me_resp.status_code, me_resp.text[:300],
                        )
                    # Fallback via organization memberships
                    if not user_uri and me_resp.status_code == 200:
                        me_data = me_resp.json()
                        org_uri = (me_data.get('resource') or {}).get('current_organization')
                        if org_uri:
                            org_resp = await client.get(
                                'https://api.calendly.com/organization_memberships',
                                headers={'Authorization': f'Bearer {access_token}'},
                                params={'organization': org_uri},
                            )
                            if org_resp.status_code == 200:
                                members = org_resp.json().get('collection') or []
                                if members:
                                    user_obj = members[0].get('user') or (members[0].get('resource') or {}).get('user') or {}
                                    user_uri = user_obj.get('uri')
                                    if user_uri:
                                        await sync_to_async(lambda: setattr(profile, 'calendly_user_uri', user_uri) or profile.save())()

            if not user_uri:
                return {"status": "error", "message": "Your Calendly account URI is missing. Please reconnect Calendly.", "action_required": "connect_calendly"}

            # Fully async HTTP — no thread pool blocking
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(
                    self.CALENDLY_EVENTS_URL,
                    headers={'Authorization': f'Bearer {access_token}'},
                    params={'user': user_uri, 'status': 'active', 'sort': 'start_time:asc'},
                )

                if response.status_code == 401:
                    logger.info("Calendly token expired. Attempting refresh...")
                    new_token = await self._refresh_token(profile)
                    if new_token:
                        response = await client.get(
                            self.CALENDLY_EVENTS_URL,
                            headers={'Authorization': f'Bearer {new_token}'},
                            params={'user': user_uri, 'status': 'active', 'sort': 'start_time:asc'},
                        )
                    else:
                        return {"status": "error", "message": "Calendly authorization failed. Please reconnect.", "action_required": "connect_calendly"}

                if response.status_code != 200:
                    logger.error(
                        "Calendly API error: status=%s body_chars=%s",
                        response.status_code, len(response.text or ""),
                    )
                    return {"status": "error", "message": "Failed to fetch Calendly events."}

            data = response.json()
            events = data.get('collection', [])

            formatted_events = []
            for event in events[:5]:
                formatted_events.append({"start": event.get('start_time'), "title": event.get('name'), "url": event.get('uri')})

            return {
                "status": "success",
                "type": "events",
                "events": formatted_events,
                "message": f"You have {len(formatted_events)} upcoming meetings." if formatted_events else "You have no upcoming meetings scheduled.",
            }

        except Exception as e:
            logger.error("CalendarConnector error: %s", e)
            return {"status": "error", "message": "Calendar operation failed. Please try again."}

    async def _refresh_token(self, profile):
        """Refresh the Calendly access token using async httpx."""
        from django.conf import settings

        refresh_token = await sync_to_async(profile.get_refresh_token)()
        if not refresh_token:
            logger.error("No refresh token available")
            return None

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.post(
                    self.CALENDLY_TOKEN_URL,
                    data={
                        'grant_type': 'refresh_token',
                        'refresh_token': refresh_token,
                        'client_id': settings.CALENDLY_CLIENT_ID,
                        'client_secret': settings.CALENDLY_CLIENT_SECRET,
                    },
                )

            if response.status_code == 200:
                data = response.json()
                new_access = data.get('access_token')
                new_refresh = data.get('refresh_token')

                def update_profile():
                    profile.encrypted_access_token = TokenEncryption.encrypt(new_access)
                    if new_refresh:
                        profile.encrypted_refresh_token = TokenEncryption.encrypt(new_refresh)
                    profile.save()
                    return new_access

                return await sync_to_async(update_profile)()
            else:
                logger.error(
                    "Token refresh failed: status=%s body_chars=%s",
                    response.status_code, len(response.text or ""),
                )
                return None

        except Exception as e:
            logger.error("Error refreshing token: %s", e)
            return None


# --------------------------------------------------------------------------- #
#  Web search seam
#  Kazi ships no web-search service of its own. Anthropic has a native
#  server-side search tool (offered by agent_loop); other providers have none.
#  Register a real backend here when one is chosen (self-hosted SearXNG, Brave,
#  Tavily, ...): an async callable ``(query, context) -> connector result dict``.
#  Until then SearchConnector answers honestly — it never asks the model to
#  "search" and returns that prose as results.
# --------------------------------------------------------------------------- #
_search_backend = None


def register_search_backend(backend) -> None:
    """Register the real web-search backend (async ``backend(query, context)``
    returning a connector result dict). Choosing a service is then a one-file change."""
    global _search_backend
    _search_backend = backend


def search_backend_available() -> bool:
    """True when a real web-search backend is registered.

    The agent loop uses this to decide whether ``search_info`` can really
    search, and therefore whether to offer it instead of saying search is
    unavailable.
    """
    return _search_backend is not None


async def _run_search_backend(query: str, context: Dict) -> Optional[Dict]:
    if _search_backend is None:
        return None
    return await _search_backend(query, context)


class SearchConnector(BaseConnector):
    """Web search action.

    Runs a real backend when one is registered. With none registered it returns
    an honest "cannot search" result: it no longer returns language-model text
    as ``results``, which presented invented prose as search output.
    """

    async def execute(self, parameters: Dict, context: Dict) -> Dict:
        query = parameters.get("query")
        if not query:
            return {"status": "error", "message": "No search query provided"}

        backend_result = await _run_search_backend(query, context)
        if backend_result is not None:
            return backend_result

        return {
            "status": "error",
            "message": "I can't search the web in this environment.",
            "results": [],
        }


class WeatherConnector(BaseConnector):
    """Weather connector using OpenWeatherMap API"""

    name = "weather"
    actions = ["get_weather"]
    # Without the key the call fails at runtime ("Weather service is not
    # configured"), so report unavailable and let the registry drop the tool.
    required_credentials = ["OPENWEATHER_API_KEY"]

    async def execute(self, parameters: Dict, context: Dict) -> Dict:
        """Get weather for a city"""
        from django.conf import settings

        city = parameters.get("city", parameters.get("location", "Nairobi"))
        api_key = getattr(settings, 'OPENWEATHER_API_KEY', '')

        if not api_key:
            logger.warning("Weather requested but OPENWEATHER_API_KEY not configured")
            return {"status": "error", "message": "Weather service is not configured. Please add OPENWEATHER_API_KEY to your environment."}

        try:
            url = "https://api.openweathermap.org/data/2.5/weather"
            params = {"q": city, "appid": api_key, "units": "metric"}

            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(url, params=params)

                if response.status_code == 404:
                    return {"status": "error", "message": f"City '{city}' not found."}

                if response.status_code != 200:
                    logger.error(
                        "OpenWeatherMap error: status=%s body_chars=%s",
                        response.status_code, len(response.text or ""),
                    )
                    return {"status": "error", "message": "Failed to fetch weather data."}

                data = response.json()
                weather = data.get("weather", [{}])[0]
                main = data.get("main", {})
                wind = data.get("wind", {})

                return {
                    "status": "success",
                    "city": data.get("name", city),
                    "country": data.get("sys", {}).get("country", ""),
                    "temperature": round(main.get("temp", 0), 1),
                    "feels_like": round(main.get("feels_like", 0), 1),
                    "humidity": main.get("humidity", 0),
                    "description": weather.get("description", "").capitalize(),
                    "wind_speed": round(wind.get("speed", 0) * 3.6, 1),
                    "message": f"🌡️ {data.get('name', city)}: {round(main.get('temp', 0), 1)}°C, {weather.get('description', '').capitalize()}. Humidity: {main.get('humidity', 0)}%, Wind: {round(wind.get('speed', 0) * 3.6, 1)} km/h"
                }

        except Exception as e:
            logger.error("Weather fetch error: %s", e)
            return {"status": "error", "message": "Weather lookup failed. Please try again."}


class GiphyConnector(BaseConnector):
    """GIPHY connector for searching and returning GIFs"""

    name = "giphy"
    actions = ["search_gif"]
    required_credentials = ["GIPHY_API_KEY"]

    async def execute(self, parameters: Dict, context: Dict) -> Dict:
        """Search GIPHY for a GIF"""
        from django.conf import settings
        import random

        query = parameters.get("query", parameters.get("search", "funny"))
        api_key = getattr(settings, 'GIPHY_API_KEY', '')

        if not api_key:
            logger.warning("GIPHY requested but GIPHY_API_KEY not configured")
            return {"status": "error", "message": "GIF service is not configured. Please add GIPHY_API_KEY to your environment."}

        try:
            url = "https://api.giphy.com/v1/gifs/search"
            params = {"api_key": api_key, "q": query, "limit": 10, "rating": "pg-13"}

            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(url, params=params)

                if response.status_code != 200:
                    logger.error(
                        "GIPHY error: status=%s body_chars=%s",
                        response.status_code, len(response.text or ""),
                    )
                    return {"status": "error", "message": "Failed to search for GIFs."}

                data = response.json()
                gifs = data.get("data", [])

                if not gifs:
                    return {"status": "error", "message": f"No GIFs found for '{query}'."}

                gif = random.choice(gifs)  # nosec B311 — non-crypto choice for GIF display only
                images = gif.get("images", {})
                fixed = images.get("fixed_height", {})
                original = images.get("original", {})

                return {
                    "status": "success",
                    "query": query,
                    "title": gif.get("title", ""),
                    "url": fixed.get("url", original.get("url", "")),
                    "giphy_url": gif.get("url", ""),
                    "message": f"🎬 Here's a GIF for '{query}'!",
                    "embed_html": f'<img src="{fixed.get("url", original.get("url", ""))}" alt="{query} GIF" style="max-width: 300px; border-radius: 8px;" />'
                }

        except Exception as e:
            logger.error("GIPHY fetch error: %s", e)
            return {"status": "error", "message": "GIF search failed. Please try again."}


class CurrencyConnector(BaseConnector):
    """Currency conversion connector using ExchangeRate-API"""

    name = "currency"
    actions = ["convert_currency"]
    required_credentials = ["EXCHANGE_RATE_API_KEY"]

    async def execute(self, parameters: Dict, context: Dict) -> Dict:
        """Convert currency"""
        from django.conf import settings

        try:
            amount = float(parameters.get("amount", 1))
        except (ValueError, TypeError):
            return {"status": "error", "message": "Invalid amount. Please provide a valid number."}

        from_currency = parameters.get("from_currency", parameters.get("from", "USD")).upper()
        to_currency = parameters.get("to_currency", parameters.get("to", "KES")).upper()
        api_key = getattr(settings, 'EXCHANGE_RATE_API_KEY', '')

        if not api_key:
            logger.warning("Currency conversion requested but EXCHANGE_RATE_API_KEY not configured")
            return {"status": "error", "message": "Currency service is not configured. Please add EXCHANGE_RATE_API_KEY to your environment."}

        try:
            url = f"https://v6.exchangerate-api.com/v6/{api_key}/pair/{from_currency}/{to_currency}/{amount}"

            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(url)

                if response.status_code != 200:
                    logger.error(
                        "ExchangeRate-API error: status=%s body_chars=%s",
                        response.status_code, len(response.text or ""),
                    )
                    return {"status": "error", "message": "Failed to fetch exchange rates."}

                data = response.json()

                if data.get("result") != "success":
                    error_type = data.get("error-type", "unknown")
                    if error_type == "unsupported-code":
                        return {"status": "error", "message": "Currency code not supported. Use valid ISO codes like USD, EUR, KES."}
                    return {"status": "error", "message": f"Currency conversion failed: {error_type}"}

                conversion_result = data.get("conversion_result", 0)
                rate = data.get("conversion_rate", 0)

                return {
                    "status": "success",
                    "amount": amount,
                    "from_currency": from_currency,
                    "to_currency": to_currency,
                    "rate": round(rate, 4),
                    "result": round(conversion_result, 2),
                    "message": f"💱 {amount:,.2f} {from_currency} = {conversion_result:,.2f} {to_currency} (Rate: 1 {from_currency} = {rate:.4f} {to_currency})"
                }

        except Exception as e:
            logger.error("Currency conversion error: %s", e)
            return {"status": "error", "message": "Currency conversion failed. Please try again."}


class ReminderConnector(BaseConnector):
    """
    Sets reminders for the user
    Expects LLM to return ISO time or relative time string
    """

    async def execute(self, parameters: Dict, context: Dict) -> Dict:
        """Create a reminder with timezone-aware scheduling, or list
        reminders/notifications (read-only).

        The reminder's room is always the delivery point when the reminder was
        created in a room. Extra channels are stored only when requested and
        ready on this install; a demo-mode mock is never ready.

        Delivery modes (stored in the channel flags):
            auto      -> chat, plus Telegram when away and set up (no email)
            email     -> chat, plus email when set up
            whatsapp  -> chat, plus WhatsApp when set up
            in_app    -> chat only (in-app notification when there is no room)

        Args:
            parameters: Dict containing:
                - content (str): The reminder message content.
                - time (str): Time expression (e.g., 'in 10 minutes', '5pm', 'tomorrow at 9am').
                - priority (str, optional): Priority level ('low', 'medium', 'high'). Defaults to 'medium'.
                - delivery (str, optional): 'auto', 'in_app', 'email', or 'whatsapp'. Defaults to 'auto'.
                - urgent (bool, optional): Adds email with retries when email is set up
                  (overrides delivery to 'email').
            context: Dict containing:
                - user_id (int): ID of the user creating the reminder.
                - room_id (int, optional): ID of the chatroom context.

        Returns:
            Dict with status, message, and reminder details on success, or error message on failure.
        """
        from chatbot.models import Reminder, Chatroom
        from django.contrib.auth import get_user_model
        from asgiref.sync import sync_to_async
        from chatbot.reminder_service import LLMTimeParser

        User = get_user_model()
        user_id = context.get("user_id")
        room_id = context.get("room_id")

        if parameters.get("action") == "list_reminders":
            return await self._list_reminders(user_id)
        if parameters.get("action") == "list_notifications":
            return await self._list_notifications(user_id)

        content = parameters.get("content", "Reminder")
        time_str = parameters.get("time")
        priority = parameters.get("priority", "medium")
        urgent = bool(parameters.get("urgent"))
        delivery = str(parameters.get("delivery") or "auto").strip().lower()
        if delivery not in ("auto", "in_app", "email", "whatsapp"):
            delivery = "auto"
        if urgent:
            priority = "high"

        if not time_str:
            asked = "When should I remind you?"
            return {"status": "needs_clarification", "message": asked, "clarification_question": asked}

        try:
            user = await sync_to_async(User.objects.get)(pk=user_id)

            def _user_timezone():
                # Lazy related-object access is a sync ORM query; it must run
                # on the sync thread, not the async event loop.
                try:
                    profile = getattr(user, "profile", None)
                    tz = getattr(profile, "timezone", None)
                except Exception:
                    tz = None
                # 'UTC' is the model default, not a user choice: fall back to
                # the deployment timezone so "5:30 pm" means local time.
                if not tz or tz == "UTC":
                    from django.conf import settings
                    tz = getattr(settings, "TIME_ZONE", "UTC")
                return tz

            user_tz = await sync_to_async(_user_timezone)()

            # Use LLM-based parser with clarification support
            try:
                from orchestration.llm_client import get_llm_client
                llm_client = get_llm_client()
            except Exception:
                llm_client = None
            parser = LLMTimeParser(llm_client=llm_client)
            parse_result = await parser.parse(time_str, user_timezone=user_tz)

            if parse_result.get("needs_clarification"):
                # Return clarification needed response
                asked = parse_result.get("clarification_question") or "Could you clarify the time?"
                return {
                    "status": "needs_clarification",
                    "message": asked,
                    "clarification_question": asked,
                    "partial_interpretation": parse_result.get("interpretation", ""),
                    "partial_datetime": parse_result.get("datetime"),
                }

            scheduled_time_str = parse_result.get("datetime")
            if not scheduled_time_str:
                return {
                    "status": "error",
                    "message": "Could not parse time expression"
                }

            # Parse the datetime string
            scheduled_time = datetime.fromisoformat(scheduled_time_str.replace("Z", "+00:00"))

            # Ensure timezone awareness
            from django.utils import timezone as dj_tz
            if dj_tz.is_naive(scheduled_time):
                scheduled_time = dj_tz.make_aware(scheduled_time, dt_tz.utc)

            # Validation
            now = dj_tz.now()
            if scheduled_time <= now:
                return {"status": "error", "message": "Cannot schedule a reminder for a past time."}
            if scheduled_time > now + timedelta(days=365):
                return {"status": "error", "message": "Cannot schedule more than 1 year in advance."}
            if scheduled_time < now + timedelta(minutes=1):
                return {"status": "error", "message": "Cannot schedule for less than 1 minute from now."}

            room = await sync_to_async(Chatroom.objects.get)(pk=room_id) if room_id else None

            # Extra channels are stored only when this install can actually
            # send them, so the row never promises a channel it cannot reach.
            from chatbot.reminder_channels import resolve_delivery
            plan = await sync_to_async(resolve_delivery)(
                user, delivery, urgent, bool(room)
            )
            delivery = plan["delivery"]
            via_email = plan["via_email"]
            via_whatsapp = plan["via_whatsapp"]

            # Dedupe: an identical reminder created within a short window
            # updates the existing row instead of stacking duplicates.
            dedupe_window = now - timedelta(minutes=5)
            existing = await sync_to_async(
                lambda: Reminder.objects.filter(
                    user=user,
                    content=content,
                    status="pending",
                    room=room,
                    scheduled_time__gte=scheduled_time - timedelta(seconds=60),
                    scheduled_time__lte=scheduled_time + timedelta(seconds=60),
                    created_at__gte=dedupe_window,
                ).first()
            )()

            # Create Reminder
            if existing:
                await sync_to_async(
                    lambda: Reminder.objects.filter(pk=existing.pk).update(
                        scheduled_time=scheduled_time,
                        priority=priority,
                        via_email=via_email,
                        via_whatsapp=via_whatsapp,
                        timezone=user_tz,
                    )
                )()
                reminder = await sync_to_async(Reminder.objects.get)(pk=existing.pk)
                message = "updated the existing reminder"
            else:
                reminder = await sync_to_async(Reminder.objects.create)(
                    user=user,
                    room=room,
                    content=content,
                    scheduled_time=scheduled_time,
                    priority=priority,
                    status='pending',
                    timezone=user_tz,
                    via_email=via_email,
                    via_whatsapp=via_whatsapp,
                )
                message = "set a reminder"
            try:
                from chatbot.tasks import schedule_reminder_delivery
                await sync_to_async(schedule_reminder_delivery)(reminder.id, scheduled_time)
            except Exception as e:
                logger.warning("Reminder scheduling skipped: %s", type(e).__name__)

            # Format friendly time display in the USER's timezone, not UTC.
            local_dt = scheduled_time
            try:
                import pytz
                local_dt = scheduled_time.astimezone(pytz.timezone(user_tz))
            except Exception:
                pass
            local_time = local_dt.strftime("%I:%M %p")
            local_date = local_dt.strftime("%a %d/%m/%Y")

            return {
                "status": "success",
                "message": (
                    f"✅ I've {message}: '{content}' for {local_time} ({local_date}). "
                    f"{plan['message']}"
                ),
                "reminder_id": reminder.id,
                "timestamp": local_dt.isoformat(),
                "delivery": delivery,
                "channels": plan["channels"],
                "timezone": user_tz,
            }

        except Exception as e:
            logger.error("Reminder error: %s", type(e).__name__)
            return {"status": "error", "message": "Failed to set reminder."}

    async def verify(self, parameters: Dict, result: Dict, context: Dict) -> bool:
        """The reminder waits with the words and the time that were promised. Whether it arrives is not known yet."""
        from chatbot.models import Reminder
        from asgiref.sync import sync_to_async

        reminder = Reminder.objects.filter(
            pk=result["reminder_id"], user_id=context.get("user_id"), status="pending",
            content=parameters.get("content", "Reminder"), scheduled_time=datetime.fromisoformat(result["timestamp"]),
        )
        return await sync_to_async(reminder.exists)()

    async def _list_reminders(self, user_id: int) -> Dict:
        from chatbot.models import Reminder
        from asgiref.sync import sync_to_async

        def _query():
            reminders = Reminder.objects.filter(user_id=user_id).order_by('scheduled_time')[:50]
            return [
                {
                    "id": r.id,
                    "content": r.content,
                    "scheduled_time": r.scheduled_time.isoformat(),
                    "timezone": r.timezone,
                    "priority": r.priority,
                    "status": r.status,
                    "delivery": (
                        "auto" if (r.via_email and r.via_whatsapp)
                        else "email" if r.via_email
                        else "whatsapp" if r.via_whatsapp
                        else "in_app"
                    ),
                    "error_log": r.error_log or "",
                }
                for r in reminders
            ]

        rows = await sync_to_async(_query)()
        return {
            "status": "success",
            "count": len(rows),
            "reminders": rows,
        }

    async def _list_notifications(self, user_id: int) -> Dict:
        from asgiref.sync import sync_to_async

        def _query():
            from notifications.models import Notification
            notifications = Notification.objects.filter(user_id=user_id).order_by('-created_at')[:50]
            return [
                {
                    "id": n.id,
                    "event_type": n.event_type,
                    "title": n.title,
                    "body": n.body,
                    "severity": n.severity,
                    "is_read": n.is_read,
                    "created_at": n.created_at.isoformat(),
                }
                for n in notifications
            ]

        rows = await sync_to_async(_query)()
        return {
            "status": "success",
            "count": len(rows),
            "notifications": rows,
        }


_router = None
_router_lock = threading.Lock()


def get_mcp_router() -> MCPRouter:
    """Get or create the global MCP router instance (thread-safe)."""
    global _router
    if _router is None:
        with _router_lock:
            if _router is None:
                _router = MCPRouter()
    return _router


async def route_intent(intent: Dict, user_context: Dict) -> Dict:
    """Convenience function to route an intent"""
    router = get_mcp_router()
    return await router.route(intent, user_context)
