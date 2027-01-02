"""#613: a value that Kazi hides or shortens for the model never goes out in place of the real one.

The real loop, connectors and records run here. Only the model is a fake, and the HTTP call.
"""
import json
import re
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase

from chatbot.models import Contact, RoomNote
from chatbot.transcript import _shorten, build_history_messages
from orchestration.agent_loop import META_TOOL_DEFINITIONS
from orchestration.hidden_values import COPIED_MARK_REASON, IN_THE_RECORD, copies_a_mark
from orchestration.models import TurnToolCall
from orchestration.tool_calls import shorten_for_record
from orchestration.test_not_twice import HELLO, MAIL, SendLoopCase, _say, _step
from orchestration.tool_executor import execute_tool
from orchestration.tool_record import tool_record_input

ALWAYS = {"approval_overrides": {MAIL[0]: "auto", "create_note": "auto"}, "allow_email": True}
REAL = {"to": "ann@example.com", "phone": "+254 712 345 678", "login": "password: hunter2hunter2", "text": "The gate is open. " * 40}
# What the record makes of each, so the tests follow the real marks.
COPIED = {key: tool_record_input({"value": value})["value"] for key, value in REAL.items()}


def _mail(**changed):
    return MAIL[0], {**MAIL[1], **changed}


class CopiedMarkTests(SendLoopCase):
    def _statuses(self):
        return list(TurnToolCall.objects.filter(turn=self.turn).order_by("seq").values_list("name", "status"))

    def test_a_send_with_a_mark_does_not_run_and_nobody_is_asked(self):
        """Each mark the record makes, with and without a question due for this send."""
        for key, copied in COPIED.items():
            for preferences in ({}, ALWAYS):
                with self.subTest(key, always=bool(preferences)):
                    self._next_turn()
                    self.sent.clear()
                    call = _mail(to=copied) if key == "to" else _mail(text=f"Hello. {copied}")
                    self.assertNotEqual(copied, REAL[key])
                    self.assertIsNone(self._run(_step(call), preferences=preferences))
                    self.assertEqual(self.sent, [])
                    self.assertEqual(self._statuses(), [(MAIL[0], "skipped")])
                    self.assertIn(json.dumps(COPIED_MARK_REASON)[1:-1], self._told())

    def test_a_long_result_or_message_that_was_cut_does_not_go_out(self):
        for cut in (shorten_for_record("The gate is open. " * 300, 2000)[0], _shorten("The gate is open. " * 300, 2000)):
            with self.subTest(cut[990:1060]):
                self._next_turn()
                self._run(_step(_mail(text=cut)), preferences=ALWAYS)
                self.assertEqual(self.sent, [])
                self.assertEqual(self._statuses(), [(MAIL[0], "skipped")])

    def test_the_real_address_then_goes_out_once_in_the_same_turn(self):
        asked = self._run(_step(_mail(to=COPIED["to"])), _step(MAIL, start=1), preferences=ALWAYS)
        self.assertIsNone(asked)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self._statuses(), [(MAIL[0], "skipped"), (MAIL[0], "ok")])

    def test_the_question_that_is_due_then_shows_the_real_address(self):
        asked = self._run(_step(_mail(to=COPIED["to"])), _step(MAIL, start=1))
        self.assertIn(MAIL[1]["to"], asked or "")
        self.assertNotIn(COPIED["to"], asked)
        self.assertEqual(self.sent, [])

    def test_only_the_copied_call_of_a_step_is_refused(self):
        self._run(_step(_mail(to=COPIED["to"]), MAIL), preferences=ALWAYS)
        self.assertEqual(len(self.sent), 1)
        self.assertCountEqual(self._statuses(), [(MAIL[0], "skipped"), (MAIL[0], "ok")])

    def test_a_note_or_a_command_with_a_mark_does_not_run(self):
        note = ("create_note", {"content": f"Ann: {COPIED['to']}", "note_type": "reference"})
        command = ("run_command", {"command": f"echo '{COPIED['to']}' > ann.txt"})
        with patch("orchestration.agent_loop.execute_tool", new=AsyncMock(return_value={"status": "success"})) as ran:
            self.assertIsNone(self._run(_step(note, command), preferences=ALWAYS))
        ran.assert_not_awaited()
        self.assertEqual(self._statuses(), [("create_note", "skipped"), ("run_command", "skipped")])

    def test_a_mark_from_a_fresh_result_is_left_out_of_a_note(self):
        """Not only the record hides: here a tool result does. The model can go on without the value."""
        self._run(_step(("create_note", {"content": f"Ann works in Nakuru, {REAL['to']}, password: hunter2222"})),
                  preferences=ALWAYS)
        self._next_turn()
        self._run(_step(("search_notes", {"query": "Ann works"})),
                  _step(("create_note", {"content": "Ann: Nakuru, password [REDACTED SECRET]"}), start=1),
                  _step(("create_note", {"content": "Ann: Nakuru"}), start=2), preferences=ALWAYS)
        told = self._told()
        self.assertIn(f"Ann works in Nakuru, {REAL['to']}, password: [REDACTED SECRET]", told)
        self.assertIn(json.dumps(COPIED_MARK_REASON)[1:-1], told)
        self.assertEqual(self._statuses(), [("search_notes", "ok"), ("create_note", "skipped"), ("create_note", "ok")])
        saved = RoomNote.objects.filter(content__startswith="Ann:").values_list("content", flat=True)
        self.assertEqual(list(saved), ["Ann: Nakuru"])

    def test_a_helper_does_not_send_a_mark_either(self):
        self._run(_step(("delegate_task", {"task": "tell her"})), _step(_mail(to=COPIED["to"]), start=1),
                  _step(MAIL, start=2), _say("Told her."), preferences=ALWAYS)
        self.assertEqual(len(self.sent), 1)
        self.assertIn(json.dumps(COPIED_MARK_REASON)[1:-1], self._told())

    def test_a_contact_is_not_saved_with_a_mark_outside_the_loop_either(self):
        for key, copied in (("email", COPIED["to"]), ("phone", COPIED["phone"])):
            with self.subTest(key):
                result = async_to_sync(execute_tool)("save_contact", {"name": "Ann", key: copied}, self.context)
                self.assertEqual(result["status"], "error")
                self.assertFalse(Contact.objects.filter(user=self.user).exists())

    def test_a_person_who_wrote_the_mark_themselves_gets_their_mail(self):
        self.context["user_message"] = f"Email support: why does the page show {COPIED['to']}?"
        self.assertIsNone(self._run(_step(_mail(text=f"Why does the page show {COPIED['to']}?")), preferences=ALWAYS))
        self.assertEqual(len(self.sent), 1)

    def test_so_does_a_helper_that_writes_it_for_them(self):
        self.context["user_message"] = f"Email support: why does the page show {COPIED['to']}?"
        self._run(_step(("delegate_task", {"task": "ask support"})),
                  _step(_mail(text=f"Why does the page show {COPIED['to']}?"), start=1), _say("Asked."), preferences=ALWAYS)
        self.assertEqual(len(self.sent), 1)

    def test_a_mark_they_wrote_is_still_no_address(self):
        """The one who says what went wrong writes the mark, and it must not become the recipient again."""
        for to in (COPIED["to"], f"Ann <{COPIED['to']}>"):
            with self.subTest(to):
                self._next_turn()
                self.context["user_message"] = f"You sent that to {COPIED['to']}. Send it again to the right address."
                self._run(_step(_mail(to=to)), preferences=ALWAYS)
                self.assertEqual(self.sent, [])
                self.assertEqual(self._statuses(), [(MAIL[0], "skipped")])

    def test_a_mark_they_wrote_is_not_saved_as_the_whole_note(self):
        """The note would be stripped and saved with only the mark in it."""
        cuts = [re.search(r"\[record shortened.*?\]", text).group() for text in (COPIED["text"], shorten_for_record("a b " * 999, 2000)[0])]
        for alone in (f"\n{COPIED['to']}\n", *(f" ... {cut} ... " for cut in cuts)):
            with self.subTest(alone):
                self._next_turn()
                self.context["user_message"] = f"Why did it say {alone}?"
                self._run(_step(("create_note", {"content": alone})), preferences=ALWAYS)
                self.assertEqual(self._statuses(), [("create_note", "skipped")])
                self.assertFalse(RoomNote.objects.exists())

    def test_another_mark_than_the_one_they_wrote_is_still_refused(self):
        self.context["user_message"] = f"Email support: why does the page show {COPIED['to']}?"
        self._run(_step(_mail(text=f"The page shows {COPIED['to']} and {COPIED['phone']}.")), preferences=ALWAYS)
        self.assertEqual(self.sent, [])
        self.assertEqual(self._statuses(), [(MAIL[0], "skipped")])

    def test_after_a_yes_a_copied_mark_is_refused_too(self):
        self.assertIsNotNone(self._run(_step(MAIL)))
        self._yes(_step(_mail(to=COPIED["to"]), start=1))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self._statuses(), [(MAIL[0], "ok"), (MAIL[0], "skipped")])


class WhichCallTests(SimpleTestCase):
    def test_a_call_that_only_reads_may_hold_a_mark(self):
        for name in ("lookup_contact", "search_notes", "search_info", "check_payments", "load_skill", "list_skills"):
            with self.subTest(name):
                self.assertFalse(copies_a_mark(name, {"query": COPIED["to"]}, ""))

    def test_every_other_call_may_not(self):
        """Also the ones that nobody can say of what they change, under another name, and deep inside the input."""
        reads = {"list_skills", "load_skill", "request_more_budget"}
        loop = [tool["name"] for tool in META_TOOL_DEFINITIONS if tool["name"] not in reads]
        self.assertIn("handoff_to_workflow", loop)
        for name in (*loop, "send_email", "send_telegram_message", "save_contact", "create_note", "set_reminder",
                     "run_command", "run_shell", "no_such_tool"):
            with self.subTest(name):
                self.assertTrue(copies_a_mark(name, {"steps": [{"with": ["x", COPIED["to"]]}]}, None))
                self.assertFalse(copies_a_mark(name, {"steps": [{"with": ["x", REAL["to"]]}]}, None))

    def test_a_mark_the_person_wrote_may_be_in_a_text_but_not_be_the_value(self):
        mark = COPIED["to"]
        for given, refused in (({"steps": [{"text": f"It said {mark}."}]}, False), ({"steps": [{"to": ["Ann", mark]}]}, True),
                               ({"client": f"<{mark}>"}, True), ({"phone_number": f"Ann {mark}"}, True)):
            with self.subTest(given):
                self.assertEqual(copies_a_mark("no_such_tool", given, f"Why {mark.lower()}?"), refused)

    def test_an_address_in_the_steps_of_a_workflow_is_an_address(self):
        """They come as JSON text, so the whole list looks like one text."""
        mark = COPIED["to"]
        for params, refused in (({"to": f"Ann <{mark}>"}, True), ({"text": f"It said {mark}."}, False)):
            steps = json.dumps([{"action": "send_email", "params": params}])
            with self.subTest(steps):
                self.assertEqual(copies_a_mark("handoff_to_workflow", {"steps": steps}, f"Why {mark}?"), refused)
        self.assertTrue(copies_a_mark("handoff_to_workflow", {"steps": f"[{mark}"}, None))

    def test_small_letters_and_a_part_of_the_cut_are_marks_too(self):
        cut = COPIED["text"]
        for copied in (COPIED["to"].lower(), cut[cut.index("[record"):], f"<{COPIED['to']}>"):
            with self.subTest(copied):
                self.assertTrue(copies_a_mark("send_email", {"to": copied}, ""))


class RecordTests(SimpleTestCase):
    def _replayed(self, status="ok", **given):
        row = {"name": HELLO[0], "input": tool_record_input({"chat_id": "5", **given}), "shown": "Sent.", "status": status, "seq": 1}
        history = build_history_messages([(1, "ann", "send it"), (2, "kazi", "Done.", {"tool_calls": [row], "by": 7})],
                                         viewer_user_id=7)
        return next(m["content"][0]["content"] for m in history if isinstance(m["content"], list)
                    and m["content"][0]["type"] == "tool_result")

    def test_a_record_with_a_mark_says_that_it_is_only_a_mark(self):
        for key, real in REAL.items():
            with self.subTest(key):
                self.assertEqual(self._replayed(message=f"Hello. {real}"), f"Sent.\n{IN_THE_RECORD}")

    def test_so_does_a_call_that_the_person_declined(self):
        self.assertEqual(self._replayed("declined", message=REAL["to"]), f"not executed (declined): Sent.\n{IN_THE_RECORD}")

    def test_a_record_without_a_mark_is_as_it_was(self):
        self.assertEqual(self._replayed(message="hi"), "Sent.")
