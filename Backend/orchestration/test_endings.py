"""#221: what the record says of a turn's saves and sends decides how the turn ends.

Each case is a list of calls. It is read twice, as the run that made them knows them and as their rows show them,
and both must say the same.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.test import TestCase

from chatbot.models import Chatroom
from orchestration.endings import OwnCalls, reason_left, settled_by, settled_rows
from orchestration.models import Turn, TurnToolCall
from orchestration.tool_calls import record_from_event

ANN = ("send_email", {"to": "ann@example.com", "subject": "Hi", "text": "Hello"})
BEN = ("send_email", {**ANN[1], "to": "ben@example.com"})
CORRECTED = ("send_email", {**ANN[1], "text": "Hello again"})
TO_NOBODY = ("send_email", {"subject": "Hi", "text": "Hello"})
RENT = ("create_note", {"content": "Rent is due", "note_type": "insight"})
RENT_AGAIN = ("create_note", {"content": "Rent  is due", "note_type": "decision"})
PLUMBER = ("create_note", {"content": "Plumber: +254 700 111 222", "note_type": "insight"})
PLUMBER_TOO = ("create_note", {"content": "Plumber: +254 700 333 444", "note_type": "insight"})
LONG = ("create_note", {"content": "Packing list " * 20, "note_type": "insight"})
LONG_OTHER = ("create_note", {"content": "Packing list " * 20 + "tent", "note_type": "insight"})
NINE = ("set_reminder", {"content": "call the bank", "time": "tomorrow at 9"})
TEN = ("set_reminder", {"content": "call the bank", "time": "tomorrow at 10"})
WITHOUT_WORDS = ("set_reminder", {"time": "tomorrow at 9"})
EMPTY_NOTE = ("create_note", {"content": " ", "note_type": "insight"})
TAXI = ("remove_from_itinerary", {"title": "Taxi"})
WEATHER = ("get_weather", {"city": "Paris"})
COMMAND = ("run_command", {"command": "false"})


def _result(effect, **more):
    went = effect in ("verified", "accepted")
    return {"status": "success" if went else "error", **({"effect": effect} if effect else {}), **more}


class EndingRuleTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="endings", password="pw")  # nosec B106 (fake)
        self.room = Chatroom.objects.get(participants__User=self.user)

    def _event(self, at, call, effect, helpers=(), **more):
        return {"id": f"c{at}", "name": call[0], "input": call[1], "result": _result(effect, **more), "iteration": at,
                "delegated_calls": [{"call_id": f"h{at}", "name": name, "input": given, "result": _result(word)}
                                    for (name, given), word in helpers]}

    def _read(self, *events):
        """(why the turn is partly done, the calls that a later one made up for), the same from the run and from the rows."""
        turn = Turn.objects.create(room=self.room, user=self.user, state="failed")
        own, live = OwnCalls(), set()
        for event in events:
            rows = record_from_event(turn.pk, self.room, event)
            live |= set(settled_by(turn.pk, own, own.add(self.room, event, rows)))
        saved = set(TurnToolCall.objects.filter(pk__in=settled_rows([turn.pk])).values_list("call_id", flat=True))
        told = reason_left(turn.pk, own)
        self.assertEqual((told, live), (reason_left(turn.pk), saved), "the run and its record disagree")
        return told, sorted(live)

    def _check(self, *cases):
        for name, calls, expected in cases:
            with self.subTest(name):
                self.assertEqual(self._read(*(self._event(at, *call) for at, call in enumerate(calls))), expected)

    def test_reading_commands_and_what_landed_leave_nothing(self):
        self._check(
            ("no call", [], ("", [])),
            ("a read that failed and a command that failed", [(WEATHER, ""), (COMMAND, "")], ("", [])),
            ("a save and a send that landed", [(RENT, "verified"), (ANN, "accepted")], ("", [])),
        )

    def test_the_worst_one_names_the_ending(self):
        self._check(
            ("failed", [(ANN, "failed")], ("effect_failed", [])),
            ("unknown before failed", [(ANN, "failed"), (BEN, "unknown")], ("effect_unknown", [])),
            ("missing before both", [(ANN, "failed"), (BEN, "unknown"), (RENT, "missing")], ("effect_missing", [])),
        )

    def test_the_same_send_that_lands_later_makes_up_for_it(self):
        self._check(
            ("failed", [(ANN, "failed"), (ANN, "accepted")], ("", ["c0"])),
            ("no clear answer", [(ANN, "unknown"), (ANN, "accepted")], ("", ["c0"])),
            ("twice", [(ANN, "failed"), (ANN, "unknown"), (ANN, "accepted")], ("", ["c0", "c1"])),
        )

    def test_another_send_does_not_make_up_for_it(self):
        self._check(
            ("to someone else", [(ANN, "failed"), (BEN, "accepted")], ("effect_failed", [])),
            ("with other words", [(ANN, "failed"), (CORRECTED, "accepted")], ("effect_failed", [])),
            ("with other words, after no clear answer", [(ANN, "unknown"), (CORRECTED, "accepted")], ("effect_unknown", [])),
            ("the same, which did not land either", [(ANN, "unknown"), (ANN, "failed")], ("effect_unknown", [])),
            ("the one before it", [(ANN, "accepted"), (ANN, "failed")], ("effect_failed", [])),
        )

    def test_a_call_that_could_not_leave_is_made_up_for_by_the_next_one_that_lands(self):
        blank = (TO_NOBODY[0], {**TO_NOBODY[1], "to": "  "})
        self._check(
            ("an email to nobody", [(TO_NOBODY, "failed"), (CORRECTED, "accepted")], ("", ["c0"])),
            ("an email to a blank", [(blank, "failed"), (CORRECTED, "accepted")], ("", ["c0"])),
            ("a note without words", [(EMPTY_NOTE, "failed"), (RENT, "verified")], ("", ["c0"])),
            ("removing nothing in particular", [((TAXI[0], {}), "failed"), (TAXI, "verified")], ("", ["c0"])),
            ("the next one failed too", [(TO_NOBODY, "failed"), (ANN, "failed")], ("effect_failed", [])),
            ("nobody knows whether it left", [(TO_NOBODY, "unknown"), (ANN, "accepted")], ("effect_unknown", [])),
            ("a save of another kind", [(TO_NOBODY, "failed"), (RENT, "verified")], ("effect_failed", [])),
        )

    def test_a_call_that_was_about_something_is_not_taken_for_an_empty_one(self):
        self._check(
            ("a removal by name", [((TAXI[0], {"name": "Hotel"}), "failed"), (TAXI, "verified")], ("effect_failed", [])),
            ("a removal by id", [((TAXI[0], {"id": 5}), "failed"), (TAXI, "verified")], ("effect_failed", [])),
            ("a reminder without words", [(WITHOUT_WORDS, "failed"), (NINE, "verified")], ("effect_failed", [])),
        )

    def test_a_note_saved_later_under_the_same_words_is_the_same_note(self):
        self._check(
            ("failed", [(RENT, "failed"), (RENT_AGAIN, "verified")], ("", ["c0"])),
            ("missing", [(RENT, "missing"), (RENT_AGAIN, "verified")], ("", ["c0"])),
            ("the last try counts", [(RENT, "missing"), (RENT_AGAIN, "failed")], ("effect_failed", ["c0"])),
            ("not when nobody knows", [(RENT, "unknown"), (RENT_AGAIN, "verified")], ("effect_unknown", [])),
            ("not when something in it is hidden", [(PLUMBER, "failed"), (PLUMBER_TOO, "verified")], ("effect_failed", [])),
            ("the same words, hidden or not", [(PLUMBER, "failed"), (PLUMBER, "verified")], ("", ["c0"])),
            ("not when its words are cut", [(LONG, "failed"), (LONG_OTHER, "verified")], ("effect_failed", [])),
        )

    def test_two_reminders_with_the_same_words_are_two(self):
        self._check(("another time", [(NINE, "failed"), (TEN, "verified")], ("effect_failed", [])))

    def test_a_helper_and_the_main_conversation_make_up_for_each_other(self):
        self._check(
            ("the helper first", [(WEATHER, "", [(RENT, "missing")]), (RENT, "verified")], ("", ["h0"])),
            ("the helper later", [(RENT, "missing"), (WEATHER, "", [(RENT, "verified")])], ("", ["c0"])),
            ("only the helper", [(WEATHER, "", [(ANN, "failed")])], ("effect_failed", [])),
        )

    def test_a_tool_cannot_say_that_it_made_up_for_something(self):
        first = self._event(0, ANN, "failed")
        probe = Turn.objects.create(room=self.room, user=self.user, state="failed")
        mark = record_from_event(probe.pk, self.room, first)[0].call_fingerprint
        self.assertTrue(mark)
        lie = self._event(1, BEN, "accepted", settled=["c0"], call_fingerprint=mark, fingerprint=mark)
        self.assertEqual(self._read(first, lie), ("effect_failed", []))

    def test_a_room_without_a_usable_key_never_matches_two_sends(self):
        Chatroom.objects.filter(pk=self.room.pk).update(encryption_key="broken")
        self.room.refresh_from_db()
        self._check(("the same email", [(ANN, "failed"), (ANN, "accepted")], ("effect_failed", [])))

    def test_a_run_that_was_never_paused_reads_nothing_and_a_resumed_one_reads_once(self):
        turn = Turn.objects.create(room=self.room, user=self.user, state="running")
        before, after = self._event(0, BEN, "failed"), self._event(1, ANN, "accepted")
        record_from_event(turn.pk, self.room, before)
        own = OwnCalls()
        own.add(self.room, after, record_from_event(turn.pk, self.room, after))
        with self.assertNumQueries(0):
            self.assertEqual(reason_left(turn.pk, own), "")
        own.resumed = True
        with self.assertNumQueries(1):
            self.assertEqual(reason_left(turn.pk, own), "effect_failed")
        with self.assertNumQueries(0):
            self.assertEqual(settled_rows(set()), set())

    def test_a_resumed_run_counts_each_call_once(self):
        """Its own calls stand in the record too. Counted twice, a failed one would look like its own later try."""
        turn = Turn.objects.create(room=self.room, user=self.user, state="running")
        own = OwnCalls()
        own.resumed = True
        event = self._event(0, RENT, "missing")
        new = own.add(self.room, event, record_from_event(turn.pk, self.room, event))
        self.assertEqual((settled_by(turn.pk, own, new), reason_left(turn.pk, own)), ([], "effect_missing"))

    def test_a_record_that_cannot_be_read_is_never_all_went_well(self):
        turn = Turn.objects.create(room=self.room, user=self.user, state="running")
        with patch("orchestration.endings._from_rows", side_effect=DatabaseError("down")):
            self.assertRaises(DatabaseError, reason_left, turn.pk)
            own = OwnCalls()
            self.assertEqual(reason_left(turn.pk, own), "")
            own.leave_it_to_the_record()
            self.assertRaises(DatabaseError, reason_left, turn.pk, own)
