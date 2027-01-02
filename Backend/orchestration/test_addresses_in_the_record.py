"""#636: the record keeps real addresses for the person's own turns, and nobody else gets one from it."""
import json
import os
import re
import tempfile
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, TransactionTestCase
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
from orchestration import initiative, not_twice
from orchestration.agent_loop import _sanitize_tool_result, _serialize_delegated_result
from orchestration.ask_first import REASON
from orchestration.coordinator import _tool_record
from orchestration.effects import target_of
from orchestration.memory_state import load_memory_state, save_memory_state, update_memory_state_batch
from orchestration.models import Turn, TurnToolCall
from orchestration.preference_mining import LEARNED_OVERRIDES_KEY
from orchestration.reply_addresses import hide_secrets
from orchestration.security_policy import redact_sensitive_text
from orchestration.shell.profile_store import change_preferences
from orchestration.test_stream_redaction import SECRET_SAMPLES
from orchestration.tool_calls import decrypt_body, encrypt_body, record_tool_calls, shorten_for_record
from orchestration.tool_record import stored_input, tool_record_input
from orchestration.whole_cuts import end_before, start_after
from workflows.models import WorkflowApprovalRecord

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
                self.assertIn(at % 13, (0, 12), (cut, at))  # before a number, or right behind it
        chain = "0700 000 111a@b.c." * 300  # each address holds the end of a number and the start of the next
        for cut in range(2000, 2018):
            for at in (end_before(chain, cut), start_after(chain, cut)):
                self.assertLess(abs(at - cut), 30)
        self.assertGreater(len(_sanitize_tool_result("7" * 25_000)), 7900)

    def test_a_cut_in_a_list_of_numbers_keeps_them_whole_wherever_it_starts(self):
        for shift in range(13):
            text = "z" * shift + "0700 000 111 " * 1000
            for cut in (8000, 8001, 8006):
                for at in (end_before(text, cut), start_after(text, cut)):
                    with self.subTest(shift=shift, cut=cut):
                        self.assertLess(abs(at - cut), 13)
                        self.assertIn((at - shift) % 13, (0, 12))
        left = _sanitize_tool_result("z" * 5 + "0700 000 111 " * 1000).replace('..."}', "")
        self.assertEqual(re.sub(r"0700 000 111", "", left).strip(" z"), "")

    def test_half_of_a_login_at_the_end_of_what_was_read_is_not_kept(self):
        login = "https://joe:" + "B" * 40_000 + "@example.com"
        for before, kept in (("password=" + "A" * 9000, "password=[REDACTED SECRET] "), ("The site is", "The site is "), ("z" * 9000, "zzz")):
            with self.subTest(before[:12]):
                left = _sanitize_tool_result(json.dumps({"stdout": f"{before} {login} " + "z" * 1000}))
                self.assertNotIn("BB", left)
                self.assertTrue(left.startswith('{"stdout": "' + kept), left[:60])

    def test_half_of_a_login_with_an_apostrophe_is_not_kept(self):
        for mark in "'`":
            with self.subTest(mark):
                login = f"https://joe:x{mark}" + "B" * 40_000 + "@example.com"
                left = _sanitize_tool_result(json.dumps({"stdout": "password=" + "A" * 9000 + f" {login} " + "z" * 1000}))
                self.assertNotIn("BB", left)
                self.assertTrue(left.startswith('{"stdout": "password=[REDACTED SECRET] '), left[:60])

    def test_a_long_answer_of_a_site_inside_a_result_is_kept(self):
        inside = json.dumps([{"id": n, "name": "x"} for n in range(5000)], separators=(",", ":"))
        text = json.dumps({"stdout": inside})
        self.assertGreater(len(text), 32_000)
        left = _sanitize_tool_result(text)
        self.assertGreater(len(left), 7900)
        self.assertTrue(text.startswith(left.replace('..."}', "")))

    def test_a_long_result_without_spaces_is_kept(self):
        for rows in ([{"id": n, "name": "x"} for n in range(5000)], [[n, n] for n in range(9000)], [{"id": n} for n in range(9000)]):
            text = json.dumps(rows, separators=(",", ":"))
            with self.subTest(text[:12]):
                self.assertGreater(len(text), 32_000)
                left = _sanitize_tool_result(text)
                self.assertGreater(len(left), 7900)
                self.assertTrue(text.startswith(left.replace('..."}', "")))

    def test_a_stored_input(self):
        self._sweep(lambda text: stored_input({"content": text})["content"], range(40, 110))

    def test_a_huge_stored_input(self):
        def cut(text):
            return stored_input({"content": text + " " + "z" * 100_000})["content"]
        for address in WHOLE:
            seen = {re.sub(r"[z\s]+", " ", MARKS.sub(" ", cut(f"{'z' * length} {address}"))).strip() for length in range(110, 175)}
            self.assertEqual(seen, {"", address})

    def test_a_fresh_result(self):
        self._sweep(lambda text: _sanitize_tool_result(text).replace('..."}', ""), range(7960, 8010))

    def test_a_helpers_summary(self):
        def cut(text):
            return json.loads(_serialize_delegated_result({"status": "success", "summary": text + " " + "z" * 9000}))["summary"]
        empty = len(cut("z" * 9000))
        self._sweep(cut, range(empty - 40, empty + 10))

    def test_a_key_that_a_cut_would_split_is_hidden_whole(self):
        key = "sk-ant-api03-" + "Q7x" * 12
        for length in range(7930, 8010):
            for text in (_sanitize_tool_result(f"{'z' * length} {key} tail " + "z" * 9000),
                         _serialize_delegated_result({"status": "success", "summary": f"{'z' * (length - 150)} {key} " + "z" * 9000})):
                self.assertNotIn("sk-", text)
                self.assertNotIn("Q7x", text)
        # The part that is read ends in the middle of a key, and what stands before it became much shorter.
        many = _sanitize_tool_result((key * 4 + " ") * 400 + "z" * 40_000)
        self.assertNotIn("sk-", many)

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


class SecretTests(SimpleTestCase):
    """Every kind of secret the rules know, in each text that goes to the model."""

    SOURCES = {
        "a result": lambda text: _sanitize_tool_result(json.dumps({"status": "success", "stdout": text})),
        "a helper's answer": lambda text: _serialize_delegated_result({"status": "success", "summary": text}),
        "its own earlier call": lambda text: json.dumps(stored_input({"text": text})),
    }

    def test_no_secret_goes_to_the_model_and_the_address_beside_it_does(self):
        for sample in SECRET_SAMPLES:
            before, *_, after = redact_sensitive_text(sample).split("[REDACTED SECRET]")
            secret = json.dumps(sample[len(before):len(sample) - len(after)])[1:-1]
            self.assertGreater(len(secret), 8)
            for source, give in self.SOURCES.items():
                with self.subTest(source, sample=sample[:12]):
                    given = give(f"{ANN} {sample} {CLINIC}")
                    self.assertNotIn(secret, given)
                    self.assertIn("[REDACTED SECRET]", given)
                    self.assertIn(ANN, given)
                    self.assertIn(CLINIC, given)

    def test_lines_and_columns_without_spaces_are_read(self):
        table = f"name,site,mail\nClinic,https://c.example.com,{ANN}\nOpen:10:30\nben@example.com\n"
        for source, give in self.SOURCES.items():
            with self.subTest(source):
                self.assertNotIn("[REDACTED", give(table))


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

    def test_the_record_keeps_addresses_and_hides_secrets(self):
        given = {"to": ANN, "text": f"Call {CLINIC}. password: hunter2222 and {LOGIN}"}
        stored = self._read(self._call("send_email", given))
        self.assertEqual(stored["to"], ANN)
        self.assertIn(CLINIC, stored["text"])
        self.assertNotIn("hunter2222", json.dumps(stored))
        self.assertEqual(stored, stored_input(stored))
        # What is stored unencrypted, or shown to others, goes on hiding both.
        self.assertFalse([word for word in (ANN, CLINIC, "hunter2222") if word in json.dumps(tool_record_input(given))])

    def test_the_activity_page_shows_addresses_to_their_owner_and_hides_secrets(self):
        self.client.force_login(self.user)
        row = self._call("send_email", {"to": ANN, "text": LOGIN}, shown=f"Sent to {ANN}, {CLINIC}, {LOGIN}")
        url = f"/chatbot/api/rooms/{self.room.id}/activity/"
        listed, opened = (self.client.get(path).json() for path in (url, f"{url}{row.id}/"))
        self.assertIn(ANN, listed["actions"][0]["summary"])
        self.assertIn(ANN, opened["input"])
        self.assertIn(CLINIC, opened["output"])
        self.assertNotIn("hunter2222", json.dumps([listed, opened]))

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
                 for key, value in (("Email", ANN), ("phone_number", CLINIC), ("city", "Nairobi"),
                                    ("work_email", f"Ann <{ANN}>"), ("clinic", {"call": CLINIC}))]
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
            {"key": "phone_number", "value": "+254 733 999 888"}, {"key": "team", "value": "Blue"},
            {"key": "desk", "value": "0733 999 888"}, {"key": "boss", "value": "cy@example.com"}]}))
        with patch("chatbot.tasks.get_llm_client") as client:
            client.return_value.generate_text = told
            refresh_room_context_summary(self.room.id, message_delta=12)
        prompt = told.await_args.kwargs["user_prompt"]
        self.assertIn("Nairobi", prompt)
        self.assertFalse([address for address in (ANN, CLINIC) if address in prompt])
        self.assertEqual({fact["key"]: fact["value"] for fact in self._facts()},
                         {"Email": ANN, "phone_number": CLINIC, "city": "Nairobi", "team": "Blue",
                          "work_email": f"Ann <{ANN}>", "clinic": {"call": CLINIC}})

    def test_the_digest_goes_on_hiding_them(self):
        self.assertEqual(initiative._sanitize(f"Write to {ANN}"), "Write to [REDACTED EMAIL]")


class OldAndNewRowsTests(TransactionTestCase):
    """A send that may have gone out is known again, whichever form its row has."""

    GIVEN = {"to": ANN, "subject": "Hi", "text": "Hello"}

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="sender", password="pw")  # nosec B106 (fake)
        self.room = Chatroom.objects.get(participants__User=self.user)

    def _look(self, given):
        now = Turn.objects.create(room=self.room, user=self.user, state="running")
        call = {"id": "new", "name": "send_email", "input": given}
        context = {"room_id": self.room.id, "user_id": self.user.id, "turn_id": str(now.id)}
        async_to_sync(not_twice.look_back)([call], [], context)
        Turn.objects.filter(pk=now.pk).update(state="completed")
        return call.get(REASON)

    def test_it_is_known_across_the_change(self):
        other = {**self.GIVEN, "to": "ben@example.com"}
        for form, to_ann, to_ben in ((stored_input, not_twice.MAY_HAVE_GONE, None),
                                     (tool_record_input, not_twice.LIKE_THIS, not_twice.LIKE_THIS)):
            with self.subTest(form.__name__):
                TurnToolCall.objects.all().delete()
                turn = Turn.objects.create(room=self.room, user=self.user, state="failed")
                row = record_tool_calls(turn.id, self.room, [{
                    "call_id": "old", "name": "send_email", "input": self.GIVEN,
                    "result": {"status": "error", "outcome_unknown": True, "effect": "unknown"}}])[0]
                # Without a fingerprint only the record is left.
                TurnToolCall.objects.filter(pk=row.pk).update(
                    call_fingerprint="", input_enc=encrypt_body(self.room, form(self.GIVEN), turn_id=turn.id, seq=row.seq))
                self.assertEqual((self._look(self.GIVEN), self._look(other)), (to_ann, to_ben))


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

    def test_alone_with_kazi_they_show_the_address(self):
        lines = self._lines(self.user)
        self.assertIn(ANN, lines)
        self.assertIn(CLINIC, lines)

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


class UnencryptedTests(ScriptedChatCase):
    """What is written without the room's key: the card that waits for a yes, the logs and the telemetry."""

    def test_the_card_the_logs_and_the_telemetry_hold_no_address(self):
        self.execute_tool.return_value = {"status": "success", "stdout": f"The clinic: {ANN}, {CLINIC}."}
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, "events.jsonl")
        mail = _tool("m1", "send_email", {"to": ANN, "subject": "Hi", "text": f"Is {CLINIC} right?"})
        with self.settings(ORCHESTRATION_TELEMETRY_ENABLED=True, ORCHESTRATION_TELEMETRY_PATH=path), self.assertLogs(level="INFO") as logs:
            asked = self._ask("Find the clinic and email them", _uses(_tool("r1", "run_command", {"command": "cat page.txt"})), _uses(mail))
        self.assertEqual(asked.state, "paused")
        with open(path, encoding="utf-8") as file:
            events = file.read()
        card = str(WorkflowApprovalRecord.objects.values().get())
        self.assertIn("send_email", card)
        self.assertIn("run_command", events)
        for where, text in (("card", card), ("logs", "\n".join(logs.output)), ("telemetry", events)):
            with self.subTest(where):
                self.assertFalse([address for address in (ANN, CLINIC) if address in text])


class ModelReadsTests(ScriptedChatCase):
    """What the model is given, word for word."""

    PAGE = f"The clinic: {ANN}, {CLINIC}. password: hunter2222. {LOGIN}"

    def _told(self):
        return json.dumps(self.llm.calls[-1]["messages"])

    def _given(self):
        """What Kazi gave the model in the step that just ended: not the call, which the model wrote itself."""
        return json.dumps([block for message in self.llm.calls[-1]["messages"] if isinstance(message["content"], list)
                           for block in message["content"] if block.get("type") == "tool_result"])

    def _reads_all_but_secrets(self, told):
        self.assertIn(ANN, told)
        self.assertIn(CLINIC, told)
        self.assertNotIn("hunter2222", told)

    def _in_both_rooms(self):
        yield ""
        self.room.participants.add(self.other_member)
        yield "@kazi "

    def test_a_result_and_its_own_earlier_call(self):
        self.execute_tool.return_value = {"status": "success", "stdout": self.PAGE}
        for called in self._in_both_rooms():
            with self.subTest(called):
                command = {"command": f"grep {ANN} list.txt # {LOGIN}"}
                self._ask(f"{called}Find the clinic", _uses(_tool("r1", "run_command", command)), _response([_text("Found.")]))
                self._reads_all_but_secrets(self._given())
                self._ask(f"{called}Thanks", _response([_text("Sure.")]))
                told = self._told()
                self._reads_all_but_secrets(told)
                self.assertIn(f"grep {ANN}", told)

    def test_a_helper_and_what_it_answers(self):
        self.execute_tool.return_value = {"status": "success", "stdout": self.PAGE}
        self._ask("Let a helper find it", _uses(_tool("d1", "delegate_task", {"task": "find the clinic"})),
                  _uses(_tool("l1", "lookup_contact", {"name": "clinic"})), _response([_text(self.PAGE)]),
                  _response([_text("Found.")]))
        self._reads_all_but_secrets(json.dumps(self.llm.calls[2]["messages"]))
        self._reads_all_but_secrets(self._given())

    def test_another_persons_turn_gets_neither_the_record_nor_the_address(self):
        self.room.participants.add(self.other_member)
        self.execute_tool.return_value = {"status": "success", "stdout": self.PAGE}
        self._ask("@kazi Find the clinic", _uses(_tool("r1", "run_command", {"command": "cat page.txt"})),
                  _response([_text(f"It is {ANN}.")]))
        self._ask("@kazi Hello", _response([_text("Hello.")]), user=self.other)
        told = self._told()
        self.assertIn("It is [REDACTED EMAIL]", told)
        self.assertFalse([word for word in (ANN, CLINIC, "hunter2222", "cat page.txt") if word in told])
