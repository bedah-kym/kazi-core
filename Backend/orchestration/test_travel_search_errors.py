"""#531: a travel search that cannot run is an error; one that finds nothing is not.

The real connectors run; only the provider's client or the network is replaced.
"""
from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.test import TestCase, override_settings

from chatbot.models import Chatroom, Member
from orchestration.agent_loop import (
    LoopState, _account_tool_result, _circuit_breaker_open, _create_workflow_handoff, reset_circuit_breakers,
)
from orchestration.connectors.travel_buses_connector import TravelBusesConnector
from orchestration.connectors.travel_events_connector import TravelEventsConnector
from orchestration.connectors.travel_flights_connector import TravelFlightsConnector
from orchestration.connectors.travel_hotels_connector import TravelHotelsConnector
from orchestration.connectors.travel_transfers_connector import TravelTransfersConnector

NO_AMADEUS = "Amadeus credentials not configured. Set AMADEUS_API_KEY and AMADEUS_API_SECRET."
NO_KEYS = {"AMADEUS_API_KEY": "", "AMADEUS_API_SECRET": "", "EVENTBRITE_API_KEY": ""}  # nosec B105 — empty
KEYS = {"AMADEUS_API_KEY": "fake-key", "AMADEUS_API_SECRET": "fake-secret", "EVENTBRITE_API_KEY": "fake-token"}  # nosec B105 — fake
FLIGHT = {"origin": "NBO", "destination": "MBA", "departure_date": "2099-10-02"}
HOTEL = {"location": "NBO", "check_in_date": "2099-10-02", "check_out_date": "2099-10-04"}
TRANSFER = {"origin": "NBO", "destination": "Westlands", "travel_date": "2099-10-02"}
BUS = {"origin": "Nairobi", "destination": "Mombasa", "travel_date": "2099-10-02"}
AMADEUS = ((TravelFlightsConnector, FLIGHT, "flight_offers_search"),
           (TravelHotelsConnector, HOTEL, "hotel_offers_search"),
           (TravelTransfersConnector, TRANSFER, "transfer_offers"))


def _page(status=200, text="", json=None):
    """An aiohttp session whose one answer is this."""
    answer = MagicMock(status=status, text=AsyncMock(return_value=text), json=AsyncMock(return_value=json))
    session = MagicMock()
    session.__aenter__.return_value = session
    session.get.return_value.__aenter__.return_value = answer
    return patch("aiohttp.ClientSession", return_value=session)


@override_settings(TRAVEL_ALLOW_FALLBACK=False)
class TravelSearchErrorTests(TestCase):
    def _search(self, connector, parameters):
        return async_to_sync(connector().execute)(dict(parameters), {})

    def _said(self, connector, parameters):
        said = self._search(connector, parameters)
        return said["status"], said["count"], said["message"]

    def _amadeus(self, connector, offers, **answer):
        client = MagicMock()
        getattr(client.shopping, offers).get.configure_mock(**answer)
        return patch(f"{connector.__module__}.get_amadeus_client", return_value=client)

    def test_without_a_key_it_is_an_error_that_says_why(self):
        with patch.dict(os.environ, NO_KEYS):
            for connector, parameters, _ in AMADEUS:
                with self.subTest(connector.__name__):
                    self.assertEqual(self._said(connector, parameters), ("error", 0, NO_AMADEUS))
            self.assertEqual(self._said(TravelEventsConnector, {"location": "Nairobi"}),
                             ("error", 0, "EVENTBRITE_API_KEY not set"))

    def test_a_request_that_fails_is_an_error(self):
        with patch.dict(os.environ, KEYS):
            for connector, parameters, offers in AMADEUS:
                with self.subTest(connector.__name__), \
                        self._amadeus(connector, offers, side_effect=RuntimeError("no route")):
                    self.assertEqual(self._said(connector, parameters)[:2], ("error", 0))
        for page in (_page(status=503), patch("aiohttp.ClientSession", side_effect=aiohttp.ClientError("no route"))):
            with page:
                self.assertEqual(self._said(TravelBusesConnector, BUS), ("error", 0, "Failed to fetch from Buupass."))

    def test_a_search_that_finds_nothing_is_a_success(self):
        nothing = MagicMock(data=[])
        with patch.dict(os.environ, KEYS):
            for connector, parameters, offers in AMADEUS:
                with self.subTest(connector.__name__), self._amadeus(connector, offers, return_value=nothing):
                    said = self._search(connector, parameters)
                    self.assertEqual((said["status"], said["count"]), ("success", 0), said)
                    self.assertRegex(said["metadata"]["notice"], "^No .* returned from Amadeus")
            with _page(json={"events": []}):
                self.assertEqual(self._said(TravelEventsConnector, {"location": "Nairobi"})[:2], ("success", 0))
        with _page(text="<html></html>"):
            self.assertEqual(self._said(TravelBusesConnector, BUS)[:2], ("success", 0))

    def _paused_after_three(self, connector, parameters):
        reset_circuit_breakers()
        for _ in range(3):
            _account_tool_result(LoopState(messages=[]), "search", {}, "travel", self._search(connector, parameters))
        return _circuit_breaker_open("travel")

    def test_only_failures_of_the_provider_pause_the_other_travel_actions(self):
        self.addCleanup(reset_circuit_breakers)
        with patch.dict(os.environ, NO_KEYS):
            for connector, parameters, _ in (*AMADEUS, (TravelEventsConnector, {"location": "Nairobi"}, "")):
                with self.subTest(connector.__name__):
                    self.assertFalse(self._paused_after_three(connector, parameters))
        with patch.dict(os.environ, KEYS):
            self.assertFalse(self._paused_after_three(TravelFlightsConnector, {**FLIGHT, "departure_date": "2020-01-01"}))
            for connector, parameters, offers in AMADEUS:
                with self.subTest(connector.__name__, failed=True), \
                        self._amadeus(connector, offers, side_effect=RuntimeError("no route")):
                    self.assertTrue(self._paused_after_three(connector, parameters))
            with _page(status=503):
                self.assertTrue(self._paused_after_three(TravelEventsConnector, {"location": "Nairobi"}))
                self.assertTrue(self._paused_after_three(TravelBusesConnector, BUS))

    @override_settings(TRAVEL_ALLOW_FALLBACK=True)
    def test_results_next_to_an_error_stay_a_success(self):
        with patch.object(TravelBusesConnector, "_scrape_buupass", side_effect=RuntimeError("no route")):
            said = self._search(TravelBusesConnector, BUS)
        self.assertEqual((said["status"], said["metadata"]["error"]), ("success", "Failed to fetch from Buupass."))
        self.assertGreater(said["count"], 0)

    def test_the_eventbrite_key_is_not_in_the_error(self):
        """aiohttp puts the whole address, key included, in some of its errors."""
        broken = aiohttp.ClientError("bad answer, url='https://www.eventbriteapi.com/v3/?token=fake-token'")
        with patch.dict(os.environ, KEYS), patch("aiohttp.ClientSession", side_effect=broken), \
                self.assertLogs("orchestration.connectors", "DEBUG") as logs:
            said = self._search(TravelEventsConnector, {"location": "Nairobi"})
        self.assertEqual(said["message"], "Eventbrite API error: ClientError")
        self.assertNotIn("fake-token", str(said) + str(logs.output))

    @override_settings(TEMPORAL_DISABLED=True)
    def test_a_workflow_stops_at_a_search_that_could_not_run(self):
        caches["default"].clear()
        self.addCleanup(caches["default"].clear)
        user = get_user_model().objects.create_user(username="traveller", password="fake-token")  # nosec B106
        member, _ = Member.objects.get_or_create(User=user)
        room = Chatroom.objects.create()
        room.participants.add(member)
        steps = [{"id": name, "service": "travel", "action": "search_hotels", "params": HOTEL}
                 for name in ("find", "again")]
        with patch.dict(os.environ, NO_KEYS):
            said = async_to_sync(_create_workflow_handoff)(
                {"description": "Find a hotel", "steps": steps}, {"user_id": user.id, "room_id": room.id})
        self.assertEqual(said, {
            "status": "error", "message": f"Failed to create workflow: Step 'find' failed: {NO_AMADEUS}"})
