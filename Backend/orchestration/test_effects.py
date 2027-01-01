"""#220: a save is only called done when the record shows it.

The real loop, executor, tools, records and receipts run here. Only the model is a fake,
and a tool where the case needs one that says something untrue.
"""
import asyncio
import json
import re
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from chatbot.kazi_voice import post_voice_note
from chatbot.models import Chatroom, Contact, Reminder, RoomContext, RoomNote
from orchestration import effects
from orchestration.action_catalog import ACTION_CATALOG
from orchestration.agent_loop import LoopState, reset_circuit_breakers, run_agent_loop
from orchestration.base_connector import BaseConnector
from orchestration.connector_registry import discover_connectors
from orchestration.connectors.gmail_connector import GmailConnector
from orchestration.connectors.itinerary_connector import ItineraryConnector
from orchestration.connectors.mailgun_connector import MailgunConnector
from orchestration.connectors.telegram_bot_connector import TelegramBotConnector
from orchestration.contact_tools import CONTACT_TOOL_CATALOG
from orchestration.contracts import validate_catalog_entry
from orchestration.memory_tools import MEMORY_TOOL_CATALOG
from orchestration.models import ActionReceipt, Turn, TurnToolCall
from orchestration.tool_calls import landed, receipt_status, record_from_event
from travel.models import Itinerary, ItineraryItem
from workflows.models import UserWorkflow, WorkflowDraft, WorkflowTrigger
from workflows.test_handoff_step_details import set_up_here

NOTE = ("create_note", {"content": " Rent is due on Friday ", "note_type": "insight"})
REMINDER = ("set_reminder", {"content": "call the bank", "time": "tomorrow at 9"})
TRIP = ("create_itinerary", {"title": "Mombasa", "start_date": "2027-02-01", "end_date": "2027-02-04", "budget_ksh": 30000})
STOP = ("add_to_itinerary", {"item_type": "Hotel", "title": "Beach house", "start_datetime": "2027-02-01T14:00", "price_ksh": "12000.5"})
WEATHER = [{"id": "s1", "action": "get_weather", "params": {"city": "Nairobi"}}]
DAILY = ("handoff_to_workflow", {"description": "Morning weather", "steps": WEATHER, "trigger_type": "schedule",
                                 "schedule": "0 9 * * *", "timezone": "Africa/Nairobi"})
SAID_YES = {"status": "success", "message": "Note #999999 created.", "note_id": 999999}


def _step(*calls, start=0):
    blocks = [{"type": "tool_use", "id": f"c{start + i}", "name": name, "input": given}
              for i, (name, given) in enumerate(calls)]
    return {"content": blocks, "stop_reason": "tool_use", "usage": {"input_tokens": 1, "output_tokens": 1}}


def _say(text="Done."):
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "usage": {}}


@override_settings(KAZI_TOKEN_STREAMING=False)
class EffectsTests(TransactionTestCase):
    def setUp(self):
        for reset in (cache.clear, reset_circuit_breakers):
            reset()
            self.addCleanup(reset)
        self.user = get_user_model().objects.create_user(username="effects", password="pw")  # nosec B106 (fake)
        self.room = Chatroom.objects.get(participants__User=self.user)
        self.turn = Turn.objects.create(room=self.room, user=self.user, state="running")
        self._patch("orchestration.agent_loop._retry_backoff_seconds", return_value=0)
        self._patch("orchestration.effects.READ_AT", (0, 0.01, 0.02, 0.03))

    def _patch(self, target, *args, **kwargs):
        started = patch(target, *args, **kwargs)
        self.addCleanup(started.stop)
        return started.start()

    def _tool(self, action, answer):
        """The real loop and check, with a tool that answers what the case needs. Returns the calls it got."""
        calls = []

        async def run(given, context):
            calls.append(given)
            if answer == "hang":
                await asyncio.sleep(30)
            return dict(answer)

        started = patch.dict("orchestration.memory_tools._MEMORY_TOOL_MAP", {action: run})
        started.start()
        self.addCleanup(started.stop)
        return calls

    def _run(self, *replies, **more):
        self.model = MagicMock()
        self.model.create_message = AsyncMock(side_effect=[*replies, _say()])

        async def drive():
            context = {"user_id": self.user.id, "room_id": self.room.id, "username": "effects"}
            return [event async for event in run_agent_loop(
                user_message="" if more else "go", context=context, preferences={}, **more)]

        with patch("orchestration.agent_loop.get_llm_client", return_value=self.model):
            events = async_to_sync(drive)()
        results = [event.data for event in events if event.kind == "tool_result"]
        for data in results:
            record_from_event(self.turn.id, self.room, data)
        return results

    def _rows(self):
        return list(TurnToolCall.objects.filter(turn=self.turn).order_by("seq").values_list("name", "status", "effect"))

    def _forget(self):
        TurnToolCall.objects.filter(turn=self.turn).delete()

    def _told(self):
        """Every tool result that a model was shown."""
        shown = [message for call in self.model.create_message.await_args_list for message in call.kwargs["messages"]]
        return json.dumps([m["content"] for m in shown if m["role"] == "user" and isinstance(m["content"], list)])

    # --- notes ------------------------------------------------------------ #

    def test_a_note_that_is_there_is_verified(self):
        result = self._run(_step(NOTE))[0]["result"]

        self.assertEqual(RoomNote.objects.get(pk=result["note_id"]).content, "Rent is due on Friday")
        self.assertEqual(self._rows(), [("create_note", "ok", "verified")])
        self.assertIn('\\"effect\\": \\"verified\\"', self._told())

    def test_a_note_that_is_not_there_did_not_happen(self):
        calls = self._tool("create_note", SAID_YES)
        result = self._run(_step(NOTE))[0]["result"]

        self.assertEqual((result["status"], result.get("effect")), ("error", "missing"))
        self.assertEqual(self._rows(), [("create_note", "error", "missing")])
        self.assertIn("the record does not show it", self._told())
        self.assertEqual(len(calls), 1)

    def test_a_note_that_is_not_there_can_be_saved_again(self):
        calls = self._tool("create_note", SAID_YES)
        self._run(_step(NOTE), _step(NOTE, start=1))

        self.assertEqual(len(calls), 2)

    def test_a_note_with_a_priority_that_does_not_exist_is_not_touched(self):
        note_id = self._run(_step(NOTE))[0]["result"]["note_id"]
        self._run(_step(("update_note", {"note_id": note_id, "content": "Rent is paid", "priority": "urgent"}), start=1))

        self.assertEqual(self._rows()[1:], [("update_note", "error", "failed")])
        self.assertIn("priority must be low, medium or high", self._told())
        self.assertEqual(RoomNote.objects.get(id=note_id).content, "Rent is due on Friday")

        self._run(_step(("update_note", {"note_id": note_id, "content": "Rent is paid", "priority": " High "}), start=2))
        self.assertEqual(self._rows()[2:], [("update_note", "ok", "verified")])
        note = RoomNote.objects.get(id=note_id)
        self.assertEqual((note.content, note.priority), ("Rent is paid", "high"))

    def test_another_rooms_note_or_other_words_are_not_this_note(self):
        other = Chatroom.objects.create()
        for room, content in ((other, "Rent is due on Friday"), (self.room, "Rent is due on Monday")):
            with self.subTest(content):
                self._forget()
                context, _ = RoomContext.objects.get_or_create(chatroom=room)
                note = RoomNote.objects.create(room_context=context, note_type="insight", content=content)
                self._tool("create_note", {**SAID_YES, "note_id": note.id})
                self._run(_step(NOTE))
                self.assertEqual(self._rows(), [("create_note", "error", "missing")])

    def test_a_note_known_only_by_its_number_is_named_so(self):
        self.assertEqual(effects.target_of("complete_note", {"note_id": 12}), "#12")
        self.assertEqual(effects.target_of("update_note", {"note_id": 12, "content": "Rent is paid"}), "Rent is paid")
        self.assertEqual(effects.target_of("update_note", {"note_id": 12, "priority": "high"}), "#12")
        self.assertEqual(effects.target_of("remove_from_itinerary", {"item_id": 7}), "#7")
        self.assertEqual(effects.target_of("remove_from_itinerary", {"item_id": 7, "title": "Beach house"}), "Beach house")
        self.assertEqual(effects.target_of(*DAILY), "Morning weather")

    def test_a_contact_given_an_empty_email_is_still_that_contact(self):
        self._run(_step(("save_contact", {"name": "Jo", "email": "jo@example.com", "phone": "0700"})))
        self._run(_step(("save_contact", {"name": "Jo", "email": " ", "phone": "0700"})))
        self.assertEqual(self._rows()[-1], ("save_contact", "ok", "verified"))

    def test_a_change_to_a_note_is_checked_against_the_note(self):
        note_id = self._run(_step(NOTE))[0]["result"]["note_id"]
        self._run(_step(("update_note", {"note_id": note_id, "content": "Rent is paid"}), start=1),
                  _step(("update_note", {"note_id": note_id, "priority": "high"}), start=2),
                  _step(("complete_note", {"note_id": note_id}), start=3),
                  _step(("archive_note", {"note_id": note_id}), start=4))

        self.assertEqual(self._rows()[1:], [
            ("update_note", "ok", "verified"), ("update_note", "ok", "verified"),
            ("complete_note", "ok", "verified"), ("archive_note", "ok", "verified")])

    def test_a_tool_that_says_no_is_not_done(self):
        self._run(_step(("complete_note", {"note_id": 999999})))

        self.assertEqual(self._rows(), [("complete_note", "error", "failed")])

    # --- the check itself --------------------------------------------------- #

    def test_a_check_that_breaks_is_not_sure_and_the_note_is_not_saved_twice(self):
        async def slow(*_):
            await asyncio.sleep(30)

        for name, broken in (("raises", AsyncMock(side_effect=RuntimeError("down"))), ("cannot say", AsyncMock(return_value=None)),
                             ("slow", slow)):
            with self.subTest(name):
                self._forget()
                RoomNote.objects.all().delete()
                with patch.dict("orchestration.memory_tools.CHECKS", {"create_note": broken}), \
                        patch("orchestration.effects.CHECK_SECONDS", 0.05):
                    results = self._run(_step(NOTE), _step(NOTE, start=1))

                self.assertIn("could not check", results[0]["result"]["message"])
                self.assertEqual(self._rows(), [("create_note", "outcome_unknown", "unknown"),
                                                ("create_note", "outcome_unknown", "")])
                self.assertEqual(RoomNote.objects.count(), 1)

    def test_no_answer_in_time_is_not_sure_and_the_same_save_is_not_sent_again(self):
        calls = self._tool("create_note", "hang")
        with patch("orchestration.agent_loop._execute_with_timeout.__defaults__", (0.05,)):
            self._run(_step(NOTE), _step(NOTE, start=1))

        self.assertEqual(self._rows(), [("create_note", "outcome_unknown", "unknown"), ("create_note", "outcome_unknown", "")])
        self.assertEqual(len(calls), 1)

    def test_a_check_reads_once_when_the_record_is_there_and_four_times_at_most(self):
        for answer, expected, count in ((True, "verified", 1), (False, "missing", 4)):
            check = AsyncMock(return_value=answer)
            with patch.dict("orchestration.memory_tools.CHECKS", {"create_note": check}):
                result = async_to_sync(effects.settle)(*NOTE, dict(SAID_YES), {"room_id": self.room.id})
            self.assertEqual((result["effect"], check.await_count), (expected, count))

    def test_one_read_of_the_database_for_a_save_and_none_for_anything_else(self):
        note_id = self._run(_step(NOTE))[0]["result"]["note_id"]
        context = {"room_id": self.room.id, "user_id": self.user.id}
        for name, given, answer, count in ((*NOTE, {"status": "success", "note_id": note_id}, 1),
                                           (*NOTE, {"status": "error"}, 0),
                                           ("search_notes", {"query": "rent"}, {"status": "success"}, 0),
                                           ("get_weather", {"city": "x"}, {"status": "success"}, 0)):
            with self.subTest(name), CaptureQueriesContext(connection) as queries:
                async_to_sync(effects.settle)(name, given, dict(answer), context)
            self.assertEqual(len(queries), count)

    def test_a_tool_that_declares_no_check_answers_exactly_as_before(self):
        claimed = {"status": "success", "effect": "verified", "data": {"x": 1}}
        for name in ("get_weather", "send_message", "run_command", "not_a_tool"):
            result = dict(claimed)
            self.assertIs(async_to_sync(effects.settle)(name, {}, result, {}), result)
            self.assertEqual((result, effects.effect_of(name, result)), (claimed, ""))

    def test_a_connector_that_cannot_look_answers_exactly_as_before(self):
        result = {"status": "success", "reminder_id": 1}
        for connector in (object(), BaseConnector()):
            with patch("orchestration.tool_executor._get_connector_map", return_value={"set_reminder": connector}):
                self.assertEqual(async_to_sync(effects.settle)(*REMINDER, dict(result), {}), result)

    def test_a_service_that_took_it_is_accepted_not_verified(self):
        class Sends(BaseConnector):
            async def verify(self, parameters, result, context):
                return bool(result.get("id")) and parameters["action"] == "send_email"

        rule = {"action": "send_email", "mutates_state": True, "reaches": "outside",
                "postcondition": {"kind": "accepted", "target": ["to"]}}
        with patch("orchestration.tool_executor._get_connector_map", return_value={"send_email": Sends()}), \
                patch("orchestration.effects.get_action_definition", return_value=rule):
            found = [async_to_sync(effects.settle)("email", {}, {"status": "success", "id": given}, {})["effect"]
                     for given in ("m1", "")]
        self.assertEqual(found, ["accepted", "missing"])

    # --- contacts, reminders, voice, skills -------------------------------- #

    def test_a_contact_is_verified_only_when_it_holds_what_was_given(self):
        given = {"name": "Jo", "phone": "0700", "email": "jo@example.com"}
        self._run(_step(("save_contact", given)), _step(("save_contact", {**given, "name": "jo"}), start=1))
        contact = Contact.objects.get(user=self.user)
        said = AsyncMock(return_value={"status": "success", "contact": {"id": contact.id}})
        with patch.dict("orchestration.contact_tools._CONTACT_TOOL_MAP", {"save_contact": said}):
            self._run(_step(("save_contact", {**given, "phone": "0711"}), start=2))

        self.assertEqual(self._rows(), [("save_contact", "ok", "verified")] * 2 + [("save_contact", "error", "missing")])

    def test_a_contact_is_the_same_one_in_small_or_capital_letters(self):
        given = {"name": "Zoë", "email": "zoe@example.com", "phone": "0700", "label": "Élève"}
        self._run(_step(("save_contact", given)),
                  _step(("save_contact", {"name": "ZOË", "email": "Zoe@Example.com", "phone": "0700", "label": "élève"}), start=1))

        self.assertEqual(self._rows(), [("save_contact", "ok", "verified")] * 2)
        self.assertEqual(Contact.objects.filter(user=self.user).count(), 1)

    def test_a_detail_that_kazi_hid_in_its_own_record_is_not_saved_as_one(self):
        # An earlier call is shown to the model with its email hidden, and the model copies what it sees.
        for key, hidden in (("email", "[REDACTED EMAIL]"), ("phone", "[REDACTED PHONE]")):
            with self.subTest(key):
                self._forget()
                self._run(_step(("save_contact", {"name": "Jo", key: hidden})),
                          _step(("save_contact", {"name": "Jo", "email": f"{key}@example.com"}), start=1))
                self.assertEqual(self._rows(), [("save_contact", "skipped", ""), ("save_contact", "ok", "verified")])
                self.assertIn("Not run: a value in this call is only the mark", self._told())
                self.assertFalse(Contact.objects.filter(**{f"{key}__contains": "REDACTED"}).exists())

    def test_a_contact_that_is_there_with_other_details_is_neither_saved_nor_lost(self):
        self._run(_step(("save_contact", {"name": "Jo", "email": "jo@example.com", "phone": "0700"})))
        for by, given in (("email", {"name": "Jo Smith", "email": "jo@example.com", "label": "client"}),
                          ("phone", {"name": "Jo Smith", "phone": "0700", "label": "client"})):
            with self.subTest(by):
                self._forget()
                self._run(_step(("save_contact", given)))
                self.assertEqual(self._rows(), [("save_contact", "ok", "")])
                self.assertIn("'Jo' is already in the contacts", self._told())
                self.assertIn("nothing was changed: name, label", self._told())
                contact = Contact.objects.get(user=self.user)
                self.assertEqual((contact.name, contact.label), ("Jo", ""))

    def _when(self, moment):
        return patch("chatbot.reminder_service.LLMTimeParser.parse", AsyncMock(return_value={"datetime": moment.isoformat()}))

    def test_a_reminder_is_verified_and_says_its_time_as_the_person_would(self):
        moment = timezone.now().replace(microsecond=0) + timedelta(days=1)
        with self._when(moment), override_settings(TIME_ZONE="Africa/Nairobi"):
            result = self._run(_step(REMINDER))[0]["result"]

        self.assertEqual(Reminder.objects.get(user=self.user).id, result["reminder_id"])
        self.assertEqual(self._rows(), [("set_reminder", "ok", "verified")])
        self.assertTrue(result["timestamp"].endswith("+03:00"), result["timestamp"])
        self.assertEqual([r.status for r in ActionReceipt.objects.filter(user=self.user)], ["success"])

    def test_a_reminder_that_is_gone_or_changed_did_not_happen(self):
        moment = timezone.now().replace(microsecond=0) + timedelta(days=1)
        connector = discover_connectors()["set_reminder"]
        really = connector.execute
        for change in ({"status": "cancelled"}, {"scheduled_time": moment + timedelta(hours=1)}, {"content": "call mum"}):
            async def execute(parameters, context, change=change):
                answer = await really(parameters, context)
                await Reminder.objects.filter(pk=answer["reminder_id"]).aupdate(**change)
                return answer

            with self.subTest(change):
                self._forget()
                with self._when(moment), patch.object(connector, "execute", execute):
                    self._run(_step(REMINDER))
                self.assertEqual(self._rows(), [("set_reminder", "error", "missing")])
                self.assertEqual(ActionReceipt.objects.filter(user=self.user).latest("id").status, "error")

    def test_a_reminder_without_a_time_only_asks(self):
        result = self._run(_step(("set_reminder", {"content": "call the bank"})))[0]["result"]

        self.assertEqual((result["status"], result.get("clarification_question"), result.get("message")),
                         ("needs_clarification", "When should I remind you?", "When should I remind you?"))
        with patch("orchestration.llm_client.get_llm_client", side_effect=RuntimeError):
            unclear = self._run(_step(("set_reminder", {"content": "call the bank", "time": "whenever"}), start=1))[0]["result"]
        self.assertEqual((unclear["status"], unclear.get("message")), ("needs_clarification", unclear["clarification_question"]))
        self._forget()
        self._run(_step(("set_reminder", {"content": "call the bank"})))
        self.assertEqual(self._rows(), [("set_reminder", "ok", "")])
        self.assertFalse(ActionReceipt.objects.filter(user=self.user).exists())

    def test_a_voice_note_is_verified_when_the_message_and_its_sound_are_there(self):
        from chatbot.kazi_messages import kazi_sounds

        def without_its_sound(*given):
            message = post_voice_note(*given)
            kazi_sounds.delete(message.audio_url)
            return message

        made = {"status": "success", "data": {"audio_base64": "eA==", "format": "mp3"}}
        connector = discover_connectors()["generate_speech"]
        with tempfile.TemporaryDirectory() as folder, override_settings(MEDIA_ROOT=folder), \
                patch.object(connector, "make_speech", AsyncMock(side_effect=lambda given: json.loads(json.dumps(made)))):
            self._run(_step(("generate_speech", {"text": "hello"})))
            with patch("chatbot.kazi_voice.post_voice_note", side_effect=without_its_sound):
                self._run(_step(("generate_speech", {"text": "hello again"}), start=1))

        self.assertEqual(self._rows(), [("generate_speech", "ok", "verified"), ("generate_speech", "error", "missing")])

    def test_a_skill_is_verified_as_a_draft(self):
        skill = ("save_skill", {"name": "Weekly Check", "sequence": "1. look"})
        with tempfile.TemporaryDirectory() as folder, override_settings(SKILLS_DIR=folder):
            self._run(_step(skill))
            old = WorkflowDraft.objects.get(user=self.user)
            WorkflowDraft.objects.update(status="cancelled")
            with patch("workflows.promotion.create_skill_from_text", return_value=("path", old)):
                self._run(_step(skill, start=1))

        self.assertEqual(self._rows(), [("save_skill", "ok", "verified"), ("save_skill", "error", "missing")])

    # --- trips -------------------------------------------------------------- #

    def test_a_trip_its_items_and_a_removal_are_checked(self):
        self._run(_step(TRIP), _step(STOP, start=1))
        item = ItineraryItem.objects.get(itinerary__user=self.user)
        self._approved(("remove_from_itinerary", {"item_id": str(item.id)}))

        self.assertEqual(self._rows(), [("create_itinerary", "ok", "verified"), ("add_to_itinerary", "ok", "verified"),
                                        ("remove_from_itinerary", "ok", "verified")])
        self.assertFalse(ItineraryItem.objects.exists())

    def test_a_trip_or_item_that_is_not_there_as_asked_did_not_happen(self):
        stranger = get_user_model().objects.create_user(username="stranger", password="pw")  # nosec B106 (fake)
        dates = {"start_date": timezone.now(), "end_date": timezone.now()}
        mine = Itinerary.objects.create(user=self.user, title="Mombasa", **dates)
        other = ItineraryItem.objects.create(itinerary=mine, item_type="hotel", title="Beach house", start_datetime=timezone.now())
        save = ItineraryConnector()
        theirs = async_to_sync(save.create_itinerary)(TRIP[1], {"user_id": stranger.id})["itinerary_id"]
        their_item = async_to_sync(save.add_to_itinerary)(STOP[1], {"user_id": stranger.id})["item_id"]
        yes = {"status": "success", "message": "Saved"}
        cases = ((TRIP, "create_itinerary", {**yes, "itinerary_id": theirs}), (TRIP, "create_itinerary", {**yes, "itinerary_id": mine.id}),
                 (STOP, "add_to_itinerary", {**yes, "item_id": other.id, "itinerary_id": mine.id}),
                 (STOP, "add_to_itinerary", {**yes, "item_id": their_item, "itinerary_id": theirs}))
        for call, method, answer in cases:
            with self.subTest(method, answer=answer), patch.object(ItineraryConnector, method, AsyncMock(return_value=answer)):
                self._forget()
                reset_circuit_breakers()
                self._run(_step(call))
                self.assertEqual(self._rows(), [(method, "error", "missing")])

    def test_an_answer_that_names_no_trip_or_item_is_not_sure(self):
        for call in (TRIP, STOP):
            with self.subTest(call[0]), patch.object(ItineraryConnector, call[0], AsyncMock(return_value={"status": "success"})):
                self._forget()
                self._run(_step(call))
                self.assertEqual(self._rows(), [(call[0], "outcome_unknown", "unknown")])

    def test_an_item_that_is_still_there_was_not_removed(self):
        self._run(_step(TRIP), _step(STOP, start=1))
        item = ItineraryItem.objects.get(itinerary__user=self.user)
        for answer, row in (({"status": "success", "item_id": item.id}, ("error", "missing")),
                            ({"status": "success"}, ("outcome_unknown", "unknown"))):
            with self.subTest(row), patch.object(ItineraryConnector, "remove_from_itinerary", AsyncMock(return_value=answer)):
                self._forget()
                self._approved(("remove_from_itinerary", {"item_id": str(item.id)}))
                self.assertEqual(self._rows(), [("remove_from_itinerary", *row)])

    def test_a_trip_without_a_date_was_not_done(self):
        self._run(_step(("create_itinerary", {"title": "Mombasa"})))

        self.assertEqual(self._rows(), [("create_itinerary", "error", "failed")])
        self.assertIn("start_date is needed", self._told())

    # --- workflows ---------------------------------------------------------- #

    def test_a_schedule_is_verified_when_its_trigger_is_registered(self):
        set_up_here(self, "get_weather")
        self._patch("workflows.temporal_integration.get_temporal_client", new=AsyncMock(return_value=AsyncMock()))
        self._approved(DAILY)

        trigger = WorkflowTrigger.objects.get(workflow__user=self.user)
        self.assertEqual((trigger.schedule_cron, trigger.schedule_status, bool(trigger.temporal_schedule_id)), ("0 9 * * *", "active", True))
        self.assertEqual(self._rows(), [("handoff_to_workflow", "ok", "verified")])

    def test_a_schedule_whose_trigger_was_never_registered_did_not_happen(self):
        set_up_here(self, "get_weather")
        self._patch("workflows.creation.create_schedule_for_trigger", new=AsyncMock())
        self._approved(DAILY)

        self.assertEqual(UserWorkflow.objects.filter(user=self.user).count(), 1)
        self.assertEqual(self._rows(), [("handoff_to_workflow", "error", "missing")])
        self.assertIn("the record does not show it", self._told())

    def test_a_schedule_at_another_time_or_of_another_person_is_not_this_one(self):
        set_up_here(self, "get_weather")
        self._patch("workflows.temporal_integration.get_temporal_client", new=AsyncMock(return_value=AsyncMock()))
        self._approved(DAILY)
        workflow = UserWorkflow.objects.get(user=self.user)
        stranger = get_user_model().objects.create_user(username="stranger", password="pw")  # nosec B106 (fake)
        said = {"status": "success", "message": "Scheduled", "workflow_id": workflow.id}
        self._patch("orchestration.agent_loop._create_workflow_handoff", new=AsyncMock(return_value=said))
        for name, value in (("schedule", "0 10 * * *"), ("timezone", "UTC")):
            with self.subTest(name):
                self._forget()
                self._approved((DAILY[0], {**DAILY[1], name: value}))
                self.assertEqual(self._rows(), [("handoff_to_workflow", "error", "missing")])
        for changed in ({"user": stranger}, {"status": "failed"}):
            with self.subTest(changed=list(changed)):
                self._forget()
                UserWorkflow.objects.filter(id=workflow.id).update(**changed)
                self._approved(DAILY)
                self.assertEqual(self._rows(), [("handoff_to_workflow", "error", "missing")])
                UserWorkflow.objects.filter(id=workflow.id).update(user=self.user, status="active")

    def test_a_time_without_a_schedule_is_not_called_scheduled(self):
        """The tool runs it now when the kind of trigger is missing, so the asked time is nowhere."""
        ran = UserWorkflow.objects.create(user=self.user, name="Weather now", definition={"steps": WEATHER})
        answer = {"status": "completed", "message": "Started", "workflow": ran}
        with patch("orchestration.workflow_planner.execute_adhoc_workflow", AsyncMock(return_value=answer)):
            self._run(_step((DAILY[0], {"description": "Morning weather", "steps": json.dumps(WEATHER), "schedule": "0 9 * * *"})))
        self.assertEqual(self._rows(), [("handoff_to_workflow", "outcome_unknown", "unknown")])

    def test_a_workflow_that_runs_now_is_there_or_kazi_is_not_sure(self):
        now = (DAILY[0], {"description": "Weather now", "steps": json.dumps(WEATHER)})
        started = UserWorkflow.objects.create(user=self.user, name="Weather now", definition={"steps": WEATHER})
        for workflow, row in ((started, ("ok", "verified")), (None, ("outcome_unknown", "unknown")),
                              (MagicMock(id=999999), ("error", "missing"))):
            answer = {"status": "completed", "message": "Started", "workflow": workflow}
            with self.subTest(row), patch("orchestration.workflow_planner.execute_adhoc_workflow", AsyncMock(return_value=answer)):
                self._forget()
                self._run(_step(now))
                self.assertEqual(self._rows(), [("handoff_to_workflow", *row)])

    @override_settings(TEMPORAL_DISABLED=False)
    def test_a_workflow_that_has_not_finished_is_saved_and_the_model_reads_that_it_goes_on(self):
        """The record shows that it was saved. That it ran to its end is another thing."""
        for status, words in (("queued", "Your request is queued and will run when it is back up."),
                              ("waiting", "The workflow is waiting for human approval before it can continue."),
                              ("running", "Workflow 'Weather running' started.")):
            start = AsyncMock(side_effect=ConnectionError("down")) if status == "queued" else AsyncMock(return_value=MagicMock(id=1))
            with self.subTest(status), patch("orchestration.workflow_planner.start_workflow_execution", start), \
                    patch("orchestration.workflow_planner._wait_for_execution", AsyncMock(return_value=MagicMock(status=status, result={}))):
                self._forget()
                self._run(_step((DAILY[0], {"description": f"Weather {status}", "steps": json.dumps(WEATHER)})))
                self.assertEqual(self._rows(), [("handoff_to_workflow", "ok", "verified")])
                self.assertIn(words, self._told())

    # --- every way into a tool ---------------------------------------------- #

    def _approved(self, call):
        held = {"id": "c0", "name": call[0], "input": dict(call[1])}
        state = LoopState(messages=[{"role": "user", "content": "go"}, {"role": "assistant", "content": _step(call)["content"]}],
                          pending_tools=[held], pending_tool=held, paused_for_confirmation=True)
        return self._run(resumed_state=state, confirmed_tool=True)

    def test_a_call_the_person_approved_is_checked_too(self):
        self._approved(NOTE)

        self.assertEqual(self._rows(), [("create_note", "ok", "verified")])

    def test_a_helpers_calls_are_checked_and_a_refused_one_did_not_run(self):
        self._run(_step(("delegate_task", {"task": "save it"})),
                  _step(NOTE, ("send_email", {"to": "a@example.com"}), start=5), _say("Finished."))

        self.assertEqual(self._rows(), [("create_note", "ok", "verified"), ("send_email", "skipped", ""),
                                        ("delegate_task", "ok", "")])

    def test_a_helper_does_not_repeat_a_save_that_could_not_be_checked(self):
        asked = _step(("delegate_task", {"task": "save it"}))
        with patch.dict("orchestration.memory_tools.CHECKS", {"create_note": AsyncMock(return_value=None)}):
            self._run(asked, _step(NOTE, start=5), _step(NOTE, start=6), _say("Finished."))

        self.assertEqual(RoomNote.objects.count(), 1)
        self.assertEqual(self._rows(), [("create_note", "outcome_unknown", "unknown"), ("create_note", "outcome_unknown", ""),
                                        ("delegate_task", "ok", "")])
        self.assertIn("nothing ran again", self._told())

        # One that did not happen may be tried again.
        self._forget()
        calls = self._tool("create_note", SAID_YES)
        self._run(asked, _step(NOTE, start=5), _step(NOTE, start=6), _say("Finished."))
        self.assertEqual(len(calls), 2)

    def test_a_demo_send_is_no_success(self):
        demo = {"status": "sent", "mock": True}
        self.assertEqual((landed(demo), receipt_status(demo)), (False, None))
        self.assertEqual((landed({"status": "sent"}), receipt_status({"status": "sent"})), (True, "success"))

    def test_a_tools_own_effect_field_of_any_kind_is_no_word_of_ours(self):
        for theirs in ({}, [], {"a": 1}, 3, "sold"):
            for name in ("get_weather", "create_note"):
                with self.subTest(name, theirs=theirs):
                    self.assertEqual(effects.effect_of(name, {"status": "success", "effect": theirs}), "")

    def test_the_target_is_one_short_redacted_line(self):
        cases = ((*NOTE, "Rent is due on Friday"), ("complete_note", {"note_id": 12}, "#12"), ("get_weather", {"city": "x"}, ""),
                 ("create_note", {"content": "a\n" + "b" * 200}, "a " + "b" * 77 + "…"), ("create_note", {}, ""))
        for name, given, expected in cases:
            self.assertEqual(effects.target_of(name, given), expected)
        self.assertNotIn("a1B2", effects.target_of("create_note", {"content": "key sk-ant-api03-" + "a1B2" * 20}))


class DeclarationTests(SimpleTestCase):
    def test_every_built_in_action_says_whether_it_writes(self):
        entries = [*ACTION_CATALOG, *MEMORY_TOOL_CATALOG, *CONTACT_TOOL_CATALOG]
        for connector in {id(c): c for c in discover_connectors().values()}.values():
            entries += getattr(connector, "get_action_catalog_entries", list)()
        silent = {entry["action"] for entry in entries if not isinstance(entry.get("mutates_state"), bool)}

        # Nobody can know what a command changes: its exit code is all we say.
        self.assertEqual(silent, {"run_command"})
        for entry in entries:
            self.assertEqual("reaches" in entry, entry.get("mutates_state") is True, entry["action"])
            self.assertEqual(validate_catalog_entry(entry), (True, []), entry["action"])

    def test_every_check_that_is_declared_exists(self):
        entries = (*ACTION_CATALOG, *MEMORY_TOOL_CATALOG, *CONTACT_TOOL_CATALOG)
        checks = {entry["action"]: entry["postcondition"]["kind"] for entry in entries if entry.get("postcondition")}
        sends = {name for name, kind in checks.items() if kind == "accepted"}
        declared = (set(checks) - sends) | {"save_skill", "handoff_to_workflow"}

        self.assertEqual(sends, {"send_email", "send_telegram_message", "send_telegram_media", "send_telegram_keyboard",
                                 "edit_telegram_message", "delete_telegram_message"})
        self.assertEqual(declared, {"create_note", "complete_note", "update_note", "archive_note", "save_contact",
                                    "set_reminder", "generate_speech", "save_skill", "create_itinerary", "add_to_itinerary",
                                    "remove_from_itinerary", "handoff_to_workflow"})
        self.assertEqual([name for name in declared if effects.check_for(name) is None], [])
        # Telegram is in the connector map only when it is set up.
        senders = {**dict.fromkeys(sends, TelegramBotConnector()), "send_email": MailgunConnector()}
        for mail in (MailgunConnector(), GmailConnector()):
            with patch("orchestration.tool_executor._get_connector_map", return_value={**senders, "send_email": mail}):
                self.assertEqual([name for name in sends if effects.check_for(name) is None], [])

        # The line under the answer has plain words for each of them.
        page = (Path(__file__).parents[1] / "chatbot/static/js/turn-view.js").read_text(encoding="utf-8")
        for part, names in (("SAVES", declared), ("SENDS", sends)):
            words = page.split(f"var {part} = {{")[1].split("};")[0]
            self.assertEqual(set(re.findall(r"^\s+(\w+): \[", words, re.M)), names)

    def test_the_contract_refuses_a_declaration_that_cannot_work(self):
        good = {"action": "keep_it", "service": "x", "description": "d", "risk_level": "low",
                "params": {"what": {"type": "string", "description": "d"}}, "mutates_state": True, "reaches": "self",
                "postcondition": {"kind": "record", "target": ["what"], "wait_s": 1}}
        self.assertEqual(validate_catalog_entry(good), (True, []))
        for bad in ({"mutates_state": "yes"}, {"reaches": "everyone"}, {"reaches": ["room"]}, {"mutates_state": False}, {"mutates_state": None},
                    {"postcondition": "record"}, {"postcondition": {"kind": "sent"}}, {"postcondition": {"kind": ["record"]}},
                    {"postcondition": {"kind": "record", "target": ["who"]}}, {"postcondition": {"kind": "record", "target": "what"}},
                    {"postcondition": {"kind": "record", "target": [{}]}}, {"postcondition": {"kind": "record", "target": [["what"]]}},
                    {"postcondition": {"kind": "record", "wait_s": 3}}, {"postcondition": {"kind": "record", "wait_s": True}}):
            with self.subTest(bad):
                self.assertFalse(validate_catalog_entry({**good, **bad})[0])
