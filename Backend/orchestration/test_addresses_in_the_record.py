"""#636: the record keeps real addresses for the person's own turns, and nobody else gets one from it."""
import json
import re
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from chatbot.activity_api import _one_line
from chatbot.context_manager import ContextManager
from chatbot.message_steps import steps_for_messages
from chatbot.models import Chatroom, Message, RoomContext
from chatbot.stream_protocol import GroupStreamTransport, build_stream_sink, tool_summary
from chatbot.stream_v2_testkit import _response, _text, _tool
from chatbot.tasks import refresh_room_context_summary
from chatbot.test_untrusted_history import ScriptedChatCase, _uses
from chatbot.transcript import _shorten
from orchestration.coordinator import _tool_record
from orchestration.effects import target_of
from orchestration.memory_state import load_memory_state, save_memory_state, update_memory_state_batch
from orchestration.models import Turn, TurnToolCall
from orchestration.preference_mining import LEARNED_OVERRIDES_KEY
from orchestration.reply_addresses import hide_secrets
from orchestration.shell.profile_store import change_preferences
from orchestration.tool_calls import decrypt_body, record_tool_calls, shorten_for_record
from orchestration.whole_cuts import end_before, start_after

ANN = "ann.otieno@example.com"
CLINIC = "+254 700 111 222"
WHOLE = (ANN, CLINIC, "0712345678", "(020) 271 3000", "+33 6 12 34 56 78", "4111222233334444",
         "[REDACTED SECRET]")
LOGIN = "https://joe:hunter2222@example.com/x"
MARKS = re.compile(r"\[record shortened[^\]]*\]|\[\.\.\.[^\]]*\]|…|\.\.\.|\bto: |\bcontent: ")


class CutTests(SimpleTestCase):
    """A cut through an address leaves the whole of it, or nothing."""

    def _sweep(self, cut, lengths):
        """Put each address at every place around the cut, before and behind a long text."""
        for address in WHOLE:
            seen = set()
            for length in lengths:
                for text in (f"{'z' * length} {address} {'z' * 3000}", f"{'z' * 3000} {address} {'z' * length}"):
                    left = re.sub(r"[z\s]+", " ", MARKS.sub(" ", cut(text))).strip()
                    self.assertIn(left, ("", address), (address, length))
                    seen.add(left)
            self.assertEqual(seen, {"", address})  # so the cut did go through it

    def test_a_stored_result(self):
        self._sweep(lambda text: shorten_for_record(text)[0], range(930, 1010))

    def test_a_stored_result_is_never_over_its_limit(self):
        for length in range(150, 200):
            text = f"{'z' * length} {ANN} {'z' * 700} {ANN} {'z' * length}"
            self.assertLessEqual(len(shorten_for_record(text, 400)[0]), 400)
        # Moved by one letter, 999 characters left out become 1,000, which is two letters longer.
        text = f"{'z' * 171} {ANN} {'z' * 954} {ANN} {'z' * 171}"
        self.assertLessEqual(len(shorten_for_record(text, 400)[0]), 400)

    def test_a_cut_in_one_very_long_run_keeps_the_text(self):
        for run in ("7" * 5000, "0712345678" * 500):
            self.assertEqual((end_before(run, 2000), start_after(run, 2000)), (2000, 2000))
        row = "0700 000 111 " * 400  # each number could also begin inside the one before it
        for cut in range(2000, 2013):
            for at in (end_before(row, cut), start_after(row, cut)):
                self.assertLess(abs(at - cut), 20)
                self.assertFalse(row[at - 1].isdigit() and row[at].isdigit(), (cut, at))

    def test_a_message_that_is_given_again(self):
        self._sweep(lambda text: _shorten(text, 400), range(120, 200))

    def test_the_list_of_calls_that_an_answer_keeps_without_rows(self):
        seen = set()
        for length in range(1970, 2010):
            shown = _tool_record({"shown": f"{'z' * length} {ANN} {'z' * 99}"})["shown"]
            seen.add(re.sub(r"[z\s]+", "", shown))
        self.assertEqual(seen, {"", "[REDACTEDEMAIL]"})

    def test_the_short_lines_for_people(self):
        for cut in (_one_line, lambda text: tool_summary({"to": text[:240]}, hide_secrets),
                    lambda text: target_of("send_email", {"subject": text}, hide_secrets)):
            for address in WHOLE:
                seen = set()
                for length in range(20, 125):
                    left = re.sub(r"[z\s]+", " ", MARKS.sub(" ", cut(f"{'z' * length} {address} {'z' * 200}"))).strip()
                    self.assertIn(left, ("", address), (address, length))
                    seen.add(left)
                self.assertEqual(seen, {"", address})


class RecordTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = get_user_model().objects.create_user(username="keeper", password="pw")  # nosec B106 (fake)
        self.room = Chatroom.objects.get(participants__User=self.user)
        self.turn = Turn.objects.create(room=self.room, user=self.user, state="completed")
        self.context = {"room_id": self.room.id, "user_id": self.user.id, "turn_id": str(self.turn.id)}

    def _call(self, name, given, **more):
        return record_tool_calls(self.turn.id, self.room, [{
            "call_id": "c", "name": name, "input": given, "result": {"status": "success"}, **more}])[0]

    def _read(self, row, field="input_enc"):
        return decrypt_body(self.room, getattr(row, field), turn_id=row.turn_id, seq=row.seq)

    def _facts(self):
        return RoomContext.objects.get(chatroom=self.room).memory_facts

    def _room_memory(self):
        return json.dumps([self._facts(), cache.get(f"memory_state:{self.user.id}:{self.room.id}")])

    def test_no_address_gets_into_the_rooms_memory(self):
        RoomContext.objects.get_or_create(chatroom=self.room)
        self._call("search_hotels", {"city": "Nairobi", "email": ANN, "phone_number": CLINIC, "location": f"ask {ANN}"})
        async_to_sync(update_memory_state_batch)(self.context, [])
        self.assertIn("Nairobi", self._room_memory())
        for address in (ANN, CLINIC):
            self.assertNotIn(address, self._room_memory())

    def test_what_the_rooms_memory_still_holds_is_not_written_again(self):
        RoomContext.objects.get_or_create(chatroom=self.room)
        old = {"entities": {"email": ANN, "city": "Nairobi"}, "result_entities": {"phone_number": CLINIC}}
        async_to_sync(save_memory_state)(self.context, old)
        state = async_to_sync(load_memory_state)(self.context)
        self.assertEqual((state["entities"], state["result_entities"]), ({"city": "Nairobi"}, {}))
        async_to_sync(update_memory_state_batch)(self.context, [])
        for address in (ANN, CLINIC):
            self.assertNotIn(address, self._room_memory())

    def _old_facts(self):
        now = timezone.now().isoformat()
        facts = [{"key": key, "value": value, "confidence": 0.8, "updated_at": now}
                 for key, value in (("Email", ANN), ("phone_number", CLINIC), ("city", "Nairobi"))]
        RoomContext.objects.update_or_create(chatroom=self.room, defaults={"memory_facts": facts})
        return facts

    def test_an_address_saved_as_a_fact_before_is_not_given_to_the_model(self):
        facts = self._old_facts()
        ranked = [item["fact"]["value"] for item in ContextManager.rank_memory_facts(self.room, "email in Nairobi", 9)]
        given = ContextManager.get_context_for_ai(self.room)["memory_facts"]
        self.assertEqual((ranked, [fact["value"] for fact in given]), (["Nairobi"], ["Nairobi"]))
        self.assertEqual(self._facts(), facts)  # nothing is deleted

    def test_the_summary_job_neither_reads_nor_writes_one(self):
        self._old_facts()
        for number in range(12):
            message = Message.objects.create(
                member=self.room.participants.get(User=self.user), content=f"Message {number}", timestamp=timezone.now())
            self.room.chats.add(message)
        told = AsyncMock(return_value=json.dumps({"summary": "s", "memory_facts": [
            {"key": "phone_number", "value": "+254 733 999 888"}, {"key": "team", "value": "Blue"}]}))
        with patch("chatbot.tasks.get_llm_client") as client:
            client.return_value.generate_text = told
            refresh_room_context_summary(self.room.id, message_delta=12)
        prompt = told.await_args.kwargs["user_prompt"]
        self.assertIn("Nairobi", prompt)
        self.assertFalse([address for address in (ANN, CLINIC) if address in prompt])
        self.assertEqual({fact["key"]: fact["value"] for fact in self._facts()},
                         {"Email": ANN, "phone_number": CLINIC, "city": "Nairobi", "team": "Blue"})


class LineTests(ScriptedChatCase):
    """The lines under a reply go to every screen in the room, live and after a reload."""

    def setUp(self):
        super().setUp()
        change_preferences(self.user.id, lambda prefs: prefs.update(
            {LEARNED_OVERRIDES_KEY: {str(self.room.id): {"send_email": "auto"}}}))
        self.execute_tool.return_value = {"status": "success", "effect": "accepted", "message": "Sent."}

    def _lines(self, watcher):
        """What the watcher's screen gets for an email to Ann, and what this person gets when the page is opened again."""
        self.llm.queue(_uses(_tool("m1", "send_email", {"to": ANN, "subject": f"For {ANN}", "text": f"Call {CLINIC}"})), _response([_text(f"Sent to {ANN}.")]))

        async def scenario():
            writes, _ = await self._connect(hello=True)
            sees, _ = await self._connect(user=watcher, hello=True)
            await self._send(writes, "@kazi email Ann")
            self.assertTrue(await self._wait_for(lambda: Turn.objects.filter(state="completed").exists()))
            await self.runner.drain(timeout=15)
            return await self._drain(sees)

        everything = self._run(scenario())
        frames = self._turn_frames(everything, types={"tool.started", "tool.result"})
        self.assertEqual([frame["type"] for frame in frames], ["tool.started", "tool.result"])
        again = [self._after_a_reload(person) for person in {self.user, watcher}]
        self.assertEqual(frames[1]["target"], self._after_a_reload(self.user)["target"])
        self.assertIn("Sent to ", json.dumps(everything))
        return json.dumps([everything, again])

    def _after_a_reload(self, viewer):
        row = TurnToolCall.objects.get()
        return steps_for_messages(self.room, [row.message_id], viewer.id)[row.message_id][0]

    def test_in_a_room_with_others_they_hide_it(self):
        self.room.participants.add(self.other_member)
        lines = self._lines(self.other)
        self.assertIn("[REDACTED EMAIL]", lines)
        self.assertFalse([address for address in (ANN, CLINIC) if address in lines])

    def test_when_the_people_cannot_be_read_they_hide_it(self):
        self._lines(self.user)
        with patch("chatbot.room_people.people_of", side_effect=RuntimeError("down")):
            self.assertEqual(self._after_a_reload(self.user)["target"], "For [REDACTED EMAIL]")
        # A live turn that was not told who reads the room hides them too.
        sink = build_stream_sink(AsyncMock(), AsyncMock(), step_id="s", v2_transport=GroupStreamTransport(None, "room"))
        self.assertEqual(sink._v2.hide(f"{ANN} {CLINIC}"), "[REDACTED EMAIL] [REDACTED PHONE]")
