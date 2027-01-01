"""What Kazi remembers of an earlier send before it sends the same again (#220, step 4)."""
from __future__ import annotations

import base64
import os
from datetime import timedelta
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TransactionTestCase
from django.utils import timezone

from chatbot.models import Chatroom
from orchestration import not_twice
from orchestration.ask_first import REASON
from orchestration.connectors.telegram_bot_connector import TelegramBotConnector
from orchestration.models import Turn, TurnToolCall
from orchestration.tool_calls import encrypt_body, record_tool_calls
from orchestration.tool_record import tool_record_input
from users.encryption import TokenEncryption

SEND = "send_telegram_message"
HELLO = {"chat_id": "5", "message": "hi"}
UNKNOWN = {"status": "error", "outcome_unknown": True, "effect": "unknown", "message": "No clear answer came back."}
SENT = {"status": "success", "effect": "accepted", "data": {"message_id": 42}}
FAILED = {"status": "error", "effect": "failed", "message": "chat not found"}


class EarlierSendTests(TransactionTestCase):
    def setUp(self):
        entries = {entry["action"]: entry for entry in TelegramBotConnector().get_action_catalog_entries()}
        registered = patch.dict("orchestration.action_catalog._ACTION_INDEX", entries)
        registered.start()
        self.addCleanup(registered.stop)
        self.user = get_user_model().objects.create_user(username="sender", password="pw")  # nosec B106 (fake)
        self.room = Chatroom.objects.get(participants__User=self.user)
        self.now = self._turn("running")

    def _turn(self, state="failed", user=None, room=None):
        return Turn.objects.create(room=room or self.room, user=user or self.user, state=state)

    def _was(self, result, given=HELLO, turn=None, name=SEND, fingerprint=True, **more):
        turn = turn or self._turn()
        call = {"call_id": "old", "name": name, "input": given, "result": result, **more}
        row = record_tool_calls(turn.id, turn.room, [call])[0]
        if not fingerprint:  # a row from before fingerprints: its record hid addresses too
            TurnToolCall.objects.filter(pk=row.pk).update(call_fingerprint="", input_enc=encrypt_body(
                turn.room, tool_record_input(given), turn_id=turn.id, seq=row.seq))
        return row

    def _look(self, given=HELLO, name=SEND, log=(), **more):
        call = {"id": "new", "name": name, "input": given}
        context = {"room_id": self.room.id, "user_id": self.user.id, "turn_id": str(self.now.id), **more}
        done = async_to_sync(not_twice.look_back)([call], list(log), context)
        return call.get(REASON), [(tc["id"], result) for tc, result in done]

    def test_an_earlier_turns_unknown_send_asks(self):
        self._was(UNKNOWN)
        self.assertEqual(self._look(), (not_twice.MAY_HAVE_GONE, []))

    def test_a_helpers_unknown_send_asks_too(self):
        self._was(UNKNOWN, provenance="delegated")
        self.assertEqual(self._look(), (not_twice.MAY_HAVE_GONE, []))

    def test_another_name_of_the_same_action_asks_too(self):
        self._was(UNKNOWN, name="telegram_send")
        self.assertEqual(self._look(), (not_twice.MAY_HAVE_GONE, []))

    def test_a_failure_after_an_unknown_send_does_not_clear_it(self):
        self._was(UNKNOWN)
        self._was(FAILED)
        self.assertEqual(self._look(), (not_twice.MAY_HAVE_GONE, []))

    def test_a_later_accepted_send_clears_it(self):
        self._was(UNKNOWN)
        self._was(SENT)
        self.assertEqual(self._look(), (None, []))

    def test_what_was_sent_in_an_earlier_turn_can_be_sent_again(self):
        self._was(SENT)
        self.assertEqual(self._look(), (None, []))

    def test_what_a_helper_sent_in_this_turn_is_not_sent_again(self):
        self._was(SENT, turn=self.now, provenance="delegated")
        reason, done = self._look()
        self.assertIsNone(reason)
        self.assertEqual([call_id for call_id, _ in done], ["new"])
        self.assertEqual((done[0][1]["status"], done[0][1]["repeated"]), ("success", True))

    def test_this_runs_own_log_counts_before_anything_is_saved(self):
        entry = {"name": SEND, "input": HELLO, "output": UNKNOWN}
        self.assertEqual(self._look(log=[entry]), (not_twice.MAY_HAVE_GONE, []))
        reason, done = self._look(log=[entry, {**entry, "output": SENT}])
        self.assertIsNone(reason)
        self.assertEqual(done[0][1]["data"], {"message_id": 42})

    def test_other_sends_are_left_alone(self):
        other = get_user_model().objects.create_user(username="other", password="pw")  # nosec B106 (fake)
        self._was(UNKNOWN, given={**HELLO, "message": "bye"})
        self._was(UNKNOWN, turn=self._turn(user=other))
        self._was(UNKNOWN, turn=self._turn(room=Chatroom.objects.get(participants__User=other)))
        self._was({**UNKNOWN, "status": "skipped"}, not_run=True)
        self.assertEqual(self._look(), (None, []))

    def test_another_message_that_looks_the_same_in_the_record_is_never_answered_from_it(self):
        """The record hides an address or a number and shortens a long text, so two sends can look like one there.

        This is a row without a fingerprint: with one, the two are told apart (below)."""
        long = "x" * 300
        for hidden in ("ann@example.com|ben@example.com", "+254700111222|+254700333444", f"{long}one{long}|{long}two{long}"):
            first, second = ({**HELLO, "message": f"Tell {text}"} for text in hidden.split("|"))
            with self.subTest(hidden[:20]):
                entry = {"name": SEND, "input": first, "output": SENT}
                self._was(SENT, given=first, turn=self.now, fingerprint=False)
                self.assertEqual(self._look(given=second, log=[entry]), (None, []))
                self.assertEqual(self._look(given=first, log=[entry])[1][0][1]["data"], {"message_id": 42})
                self.assertEqual(self._look(given=second), (not_twice.LIKE_THIS, []))

    def test_a_message_that_reads_like_the_record_of_another_one_is_not_answered_from_it(self):
        """The record hides, shortens and leaves off. What it then holds can be the whole text of another message."""
        for what, name, first in (
            ("hidden", SEND, {**HELLO, "message": "Tell ann@example.com"}),
            ("shortened", SEND, {**HELLO, "message": "x" * 300}),
            ("left off", "send_telegram_keyboard", {**HELLO, "buttons": [f"Room {number}" for number in range(12)]}),
        ):
            copy = tool_record_input(first)
            self.assertNotEqual(copy, first)
            self.assertEqual(tool_record_input(copy), copy)
            for fingerprint in (True, False):
                for result, turn in ((SENT, self.now), (UNKNOWN, self._turn())):
                    with self.subTest(what, fingerprint=fingerprint, effect=result["effect"]):
                        TurnToolCall.objects.all().delete()
                        self._was(result, given=first, turn=turn, name=name, provenance="delegated", fingerprint=fingerprint)
                        self.assertEqual(self._look(given=copy, name=name), (not_twice.LIKE_THIS, []))

    def test_an_input_that_is_partly_a_copy_of_the_record_still_asks(self):
        """The model fills in the address it was told, and takes the rest from its record."""
        mail, keyboard = {"to": "ann@example.com", "subject": "Rent"}, "send_telegram_keyboard"

        def shown(text):
            return tool_record_input({"text": text})["text"]

        def rows(*texts):
            return {**HELLO, "buttons": [[{"text": text, "callback_data": "x"}] for text in texts]}

        call, long, rooms = "Call +254700111222", "x" * 300, [f"Room {number}" for number in range(12)]
        for what, name, first, copy in (
            ("hidden number", "send_email", {**mail, "text": call}, {**mail, "text": shown(call)}),
            ("shortened text", "send_email", {**mail, "text": long}, {**mail, "text": shown(long)}),
            ("first ten rows", keyboard, rows(*rooms), rows(*rooms[:10])),
            ("button with a hidden number", keyboard, rows(call), rows(shown(call))),
        ):
            self.assertNotEqual(copy, first)
            self.assertEqual(tool_record_input(copy), tool_record_input(first))
            self.assertNotEqual(tool_record_input(copy), copy)  # so it is not the whole record
            for result, turn in ((SENT, self.now), (UNKNOWN, self._turn())):
                with self.subTest(what, effect=result["effect"]):
                    TurnToolCall.objects.all().delete()
                    self._was(result, given=first, turn=turn, name=name, provenance="delegated")
                    self.assertEqual(self._look(given=copy, name=name), (not_twice.LIKE_THIS, []))

    def test_another_message_that_looks_the_same_does_not_clear_the_doubt(self):
        ann, ben = ({**HELLO, "message": f"Tell {name}@example.com"} for name in ("ann", "ben"))
        self._was(UNKNOWN, given=ann, fingerprint=False)
        self._was(SENT, given=ben, fingerprint=False)
        self.assertEqual(self._look(given=ann), (not_twice.LIKE_THIS, []))

    # --- rows with a fingerprint (#221) -------------------------------------------- #

    def test_a_send_that_only_looks_the_same_does_not_ask(self):
        long = "x" * 300
        for hidden in ("ann@example.com|ben@example.com", "+254700111222|+254700333444", f"{long}one{long}|{long}two{long}"):
            first, second = ({**HELLO, "message": f"Tell {text}"} for text in hidden.split("|"))
            with self.subTest(hidden[:20]):
                self._was(UNKNOWN, given=first)
                self.assertEqual(self._look(given=second), (None, []))
                self.assertEqual(self._look(given=first), (not_twice.MAY_HAVE_GONE, []))
                TurnToolCall.objects.all().delete()
                self._was(SENT, given=first, turn=self.now, provenance="delegated")
                self.assertEqual(self._look(given=second), (None, []))

    def test_a_later_send_of_the_same_hidden_text_clears_the_doubt(self):
        ann, ben = ({**HELLO, "message": f"Tell {name}@example.com"} for name in ("ann", "ben"))
        self._was(UNKNOWN, given=ann)
        self._was(SENT, given=ben)
        self.assertEqual(self._look(given=ann), (not_twice.MAY_HAVE_GONE, []))
        self._was(SENT, given=ann)
        self.assertEqual(self._look(given=ann), (None, []))

    def test_what_a_helper_sent_with_an_address_in_it_is_not_sent_again_in_this_turn(self):
        ann = {**HELLO, "message": "Tell ann@example.com"}
        self._was(SENT, given=ann, turn=self.now, provenance="delegated")
        reason, done = self._look(given=ann)
        self.assertEqual((reason, [call_id for call_id, _ in done]), (None, ["new"]))

    def test_what_a_helper_sent_with_a_password_in_it_is_not_sent_again_in_this_turn(self):
        ann = {**HELLO, "message": "The door password=hunter2hunter2"}
        row = self._was(SENT, given=ann, turn=self.now, provenance="delegated")
        self.assertNotIn("hunter2", str(not_twice._stored(row)))  # so only the fingerprint can tell
        reason, done = self._look(given=ann)
        self.assertEqual((reason, [call_id for call_id, _ in done]), (None, ["new"]))

    def test_a_number_written_as_text_or_an_empty_value_does_not_matter(self):
        mail = {"to": "ann@example.com", "subject": "Hi", "text": "Hello"}
        for name, first, again in ((SEND, {**HELLO, "chat_id": 5}, HELLO), ("send_email", mail, {**mail, "cc": ""})):
            with self.subTest(name, where="the record"):
                self._was(UNKNOWN, given=first, name=name)
                self.assertEqual(self._look(given=again, name=name), (not_twice.MAY_HAVE_GONE, []))
            TurnToolCall.objects.all().delete()
            with self.subTest(name, where="this run"):
                log = [{"name": name, "input": first, "output": SENT}]
                self.assertEqual(len(self._look(given=again, name=name, log=log)[1]), 1)

    def test_it_asks_after_the_room_got_another_key(self):
        self._was(UNKNOWN)
        raw = base64.b64encode(os.urandom(32)).decode()
        Chatroom.objects.filter(pk=self.room.pk).update(encryption_key=f"enc:{TokenEncryption.encrypt(raw)}")
        self.assertEqual(self._look(), (not_twice.MAY_HAVE_GONE, []))

    def test_a_tool_cannot_bring_its_own_fingerprint(self):
        theirs = "0" * 32
        row = self._was({**UNKNOWN, "call_fingerprint": theirs}, given={**HELLO, "call_fingerprint": theirs}, call_fingerprint=theirs)
        self.assertEqual((len(row.call_fingerprint), row.call_fingerprint == theirs), (32, False))

    def test_many_later_sends_do_not_hide_an_unknown_one(self):
        self._was(UNKNOWN)
        for number in range(55):
            self._was(SENT, given={**HELLO, "message": f"number {number}"})
        self.assertEqual(self._look(), (not_twice.MAY_HAVE_GONE, []))

    def test_a_send_on_its_way_counts_as_unknown_until_its_answer_is_in(self):
        context = {"room_id": self.room.id, "user_id": self.user.id, "turn_id": str(self.now.id), not_twice.SENDS: []}

        def look():
            call = {"id": "new", "name": SEND, "input": HELLO}
            done = async_to_sync(not_twice.look_back)([call], [], dict(context))
            return call.get(REASON), len(done)

        on_its_way = not_twice.note_send(dict(context), SEND, HELLO)
        self.assertEqual(look(), (not_twice.MAY_HAVE_GONE, 0))
        on_its_way["output"] = FAILED
        self.assertEqual(look(), (None, 0))
        on_its_way["output"] = SENT
        self.assertEqual(look(), (None, 1))

    def test_a_send_that_leaves_while_the_record_is_read_counts(self):
        context = {"room_id": self.room.id, "user_id": self.user.id, "turn_id": str(self.now.id), not_twice.SENDS: []}
        call = {"id": "new", "name": SEND, "input": HELLO}

        def rows(*_given):
            not_twice.note_send(context, SEND, HELLO)
            return []

        with patch.object(not_twice, "_rows", side_effect=rows):
            async_to_sync(not_twice.look_back)([call], [], context)
        self.assertEqual(call.get(REASON), not_twice.MAY_HAVE_GONE)

    def test_a_send_of_this_turn_that_cannot_be_read_asks(self):
        row = self._was(SENT, turn=self.now, provenance="delegated")
        TurnToolCall.objects.filter(pk=row.pk).update(input_enc=None)
        self.assertEqual(self._look(), (not_twice.LIKE_THIS, []))

    def test_a_row_that_cannot_be_read_does_not_ask_when_this_run_has_the_send_in_full(self):
        """The run's own log or list knows what was sent, so its unreadable row says nothing about another message."""
        log = [{"name": SEND, "input": HELLO, "output": SENT}]
        for provenance, more in (("main", {}), ("delegated", {not_twice.SINCE: self.now.created_at})):
            with self.subTest(provenance):
                TurnToolCall.objects.all().delete()
                row = self._was(SENT, turn=self.now, provenance=provenance)
                TurnToolCall.objects.filter(pk=row.pk).update(input_enc=None, call_fingerprint="")
                self.assertEqual(self._look(given={**HELLO, "message": "bye"}, log=log, **more), (None, []))

    def test_an_old_unknown_send_no_longer_asks(self):
        row = self._was(UNKNOWN)
        TurnToolCall.objects.filter(pk=row.pk).update(created_at=timezone.now() - not_twice.REMEMBERED - timedelta(minutes=1))
        self.assertEqual(self._look(), (None, []))

    def test_what_cannot_be_read_asks(self):
        row = self._was(UNKNOWN)
        TurnToolCall.objects.filter(pk=row.pk).update(input_enc=None)
        self.assertEqual(self._look(), (not_twice.MAY_HAVE_GONE, []))
        with patch.object(not_twice, "_rows", side_effect=RuntimeError("db down")), self.assertLogs(not_twice.logger, "ERROR"):
            self.assertEqual(self._look(given={**HELLO, "message": "new"}), (not_twice.NOT_READ, []))

    def test_a_tool_that_sends_nothing_is_never_looked_up(self):
        with patch.object(not_twice, "_rows", side_effect=AssertionError("looked")):
            self.assertEqual(self._look(name="get_weather", given={"city": "Nairobi"}), (None, []))


class SameStepTests(SimpleTestCase):
    def _calls(self, *names):
        return [{"id": str(at), "name": name, "input": {"x": 1}} for at, name in enumerate(names)]

    def test_the_second_identical_call_gets_the_firsts_answer(self):
        calls = self._calls("a", "b", "a")
        first, answer = not_twice.once_each(calls, lambda name, given: name, ())
        self.assertEqual([tc["id"] for tc in first], ["0", "1"])

        result = {"status": "success", "_delegated_calls": [1], "_server_tool_uses": 2}
        failed = {"status": "error"}
        done = answer([(calls[0], result, 9, True), (calls[1], failed, None, True)])

        self.assertEqual([(tc["id"], ran) for tc, _, _, ran in done], [("0", True), ("1", True), ("2", False)])
        self.assertEqual(done[2][1], {"status": "success", "repeated": True, "note": not_twice.SAME_STEP})
        self.assertIsNone(done[2][2])
        self.assertNotIn("repeated", result)

    def test_the_repeat_of_a_call_that_did_not_run_did_not_run_either(self):
        calls = self._calls("a", "a")
        _first, answer = not_twice.once_each(calls, lambda name, given: name, ())
        refused = {"status": "error", "message": "The service is resting."}
        self.assertEqual(answer([(calls[0], refused, None, False)])[1], (calls[1], refused, None, False))

    def test_commands_each_run(self):
        calls = self._calls("run_command", "run_command")
        self.assertEqual(not_twice.once_each(calls, lambda name, given: name, {"run_command"})[0], calls)
