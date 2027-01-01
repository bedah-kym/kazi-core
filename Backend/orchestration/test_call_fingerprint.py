"""What a call's fingerprint tells, and where it must never be (#221)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os

from django.apps import apps
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from chatbot.history import get_history_rows
from chatbot.message_steps import steps_for_messages
from chatbot.models import Chatroom, Member, Message
from chatbot.transcript import build_history_messages
from orchestration.call_fingerprint import fingerprint, one_form, room_key
from orchestration.models import ActionReceipt, Turn, TurnToolCall
from orchestration.tool_calls import decrypt_body, load_tool_calls_for_messages, record_tool_calls
from users.encryption import TokenEncryption

MAIL = {"to": "ann@example.com", "subject": "Rent", "text": "Hello"}
SENT = {"status": "success", "effect": "accepted", "id": "m1"}


class CallFingerprintTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        users = get_user_model().objects
        self.user = users.create_user(username="sender", password="pw")  # nosec B106 (fake)
        self.room = Chatroom.objects.get(participants__User=self.user)
        self.turn = Turn.objects.create(room=self.room, user=self.user, state="completed")

    def _row(self, name="send_email", given=MAIL, result=SENT, **more):
        return record_tool_calls(self.turn.id, self.room, [{"call_id": "c", "name": name, "input": given, "result": result, **more}])[0]

    def _new_key(self):
        raw = base64.b64encode(os.urandom(32)).decode()
        Chatroom.objects.filter(pk=self.room.pk).update(encryption_key=f"enc:{TokenEncryption.encrypt(raw)}")
        self.room.refresh_from_db()

    def test_what_the_record_hides_or_shortens_still_differs(self):
        long = "x" * 300
        for first, second in (
            (MAIL, {**MAIL, "to": "ben@example.com"}),
            ({**MAIL, "text": f"{long}one{long}"}, {**MAIL, "text": f"{long}two{long}"}),
            ({**MAIL, "text": "Call +254700111222"}, {**MAIL, "text": "Call +254700333444"}),
            (MAIL, {**MAIL, "text": "hello"}),
            (MAIL, {**MAIL, "cc": "ben@example.com"}),
        ):
            with self.subTest(second=str(second)[:60]):
                self.assertNotEqual(self._row(given=first).call_fingerprint, self._row(given=second).call_fingerprint)

    def test_the_same_call_written_in_another_way_is_the_same(self):
        mail = fingerprint(self.room, "send_email", MAIL)
        for same in (dict(reversed(MAIL.items())), {**MAIL, "html": "", "cc": None, "bcc": []}, {**MAIL, "user_id": 7}):
            with self.subTest(same=str(same)):
                self.assertEqual(fingerprint(self.room, "send_email", same), mail)
        self.assertEqual(fingerprint(self.room, "mailgun_send_email", MAIL), mail)
        for chat in (5, 5.0, "5"):
            self.assertEqual(one_form({"chat_id": chat, "silent": False}), '{"chat_id": "5", "silent": false}')

    def test_an_empty_option_that_the_connector_would_have_filled_in_is_another_call(self):
        for name, option in (("send_telegram_message", "parse_mode"), ("send_telegram_media", "media_type")):
            with self.subTest(option):
                given = {"chat_id": "5", "message": "hi"}
                self.assertNotEqual(fingerprint(self.room, name, given), fingerprint(self.room, name, {**given, option: ""}))

    def test_another_action_or_another_room_is_another_call(self):
        other = Chatroom.objects.get(participants__User=get_user_model().objects.create_user(username="other", password="pw"))  # nosec B106 (fake)
        prints = {fingerprint(self.room, "send_email", MAIL), fingerprint(self.room, "create_note", MAIL), fingerprint(other, "send_email", MAIL)}
        self.assertEqual(len(prints), 3)

    def test_it_is_made_with_a_key_of_its_own(self):
        made = self._row().call_fingerprint
        self.assertRegex(made, r"^[0-9a-f]{32}$")
        for text in (f"send_email\n{one_form(MAIL)}", one_form(MAIL)):
            self.assertNotEqual(made, hmac.new(room_key(self.room), text.encode(), hashlib.sha256).hexdigest()[:32])
            self.assertNotEqual(made, hashlib.sha256(text.encode()).hexdigest()[:32])

    def test_a_room_without_a_usable_key_has_none(self):
        for key in ("", "enc:broken", base64.b64encode(b"short").decode()):
            with self.subTest(key=key):
                self.room.encryption_key = key
                self.assertEqual(fingerprint(self.room, "send_email", MAIL), "")
                self.assertEqual(self._row().call_fingerprint, "")

    def test_it_never_fits_after_the_room_got_another_key(self):
        row = self._row()
        self.assertEqual(row.call_fingerprint, fingerprint(self.room, "send_email", MAIL))
        self._new_key()
        self.assertNotEqual(row.call_fingerprint, fingerprint(self.room, "send_email", MAIL))

    def test_only_saves_and_sends_keep_one(self):
        self.assertEqual(self._row(name="get_weather", given={"city": "Nairobi"}, result={"status": "success"}).call_fingerprint, "")
        self.assertEqual(self._row(result={"status": "declined"}, not_run=True).call_fingerprint, "")
        self.assertEqual(len(self._row(name="create_note", given={"content": "Rent"}, result={"status": "success", "effect": "missing"}).call_fingerprint), 32)

    def test_it_is_in_nothing_that_is_shown_sent_or_kept_elsewhere(self):
        kazi = Member.objects.get(User__username="kazi")
        self.room.participants.add(kazi)
        reply = Message.objects.create(member=kazi, content="Sent it.", timestamp=timezone.now(), turn=self.turn)
        self.room.chats.add(reply)
        receipt = ActionReceipt.objects.create(user=self.user, room=self.room, action="send_email", params=MAIL, result=SENT, status="success")
        made = self._row(receipt_id=receipt.id).call_fingerprint
        row = TurnToolCall.objects.get()
        TurnToolCall.objects.update(message=reply)
        self.assertEqual(len(made), 32)

        self.client.force_login(self.user)
        activity = f"/chatbot/api/rooms/{self.room.id}/activity/"
        exported = self.client.post(reverse("chatbot:export-chat", args=[self.room.id]), {"range": "all"})
        receipt.refresh_from_db()
        history = get_history_rows(self.room)
        seen = {
            "the saved steps": steps_for_messages(self.room, [reply.id], viewer_id=self.user.id),
            "Activity": self.client.get(activity).json(),
            "one action": self.client.get(f"{activity}{row.id}/").json(),
            "the export": b"".join(exported.streaming_content).decode(),
            "the replayed calls": load_tool_calls_for_messages(self.room, [reply.id]),
            "the model's messages": build_history_messages(history, viewer_user_id=self.user.id),
            "the receipt": [receipt.params, receipt.result],
            "the row's name": str(row),
        }
        for where, what in seen.items():
            with self.subTest(where):
                self.assertTrue(what)
                self.assertNotIn(made, json.dumps(what, default=str))
        self.assertNotIn(TurnToolCall, admin.site._registry)

    def test_it_goes_when_the_person_or_the_chat_goes(self):
        row = self._row()
        self.room.delete()
        row = TurnToolCall.objects.select_related("turn__room").get(pk=row.pk)
        self.assertIsNone(row.turn.room)  # the key went with the chat, so nobody can test a guess
        self.assertIsNone(decrypt_body(row.turn.room, row.input_enc, turn_id=row.turn_id, seq=row.seq))
        self.assertEqual(fingerprint(row.turn.room, "send_email", MAIL), "")
        self.user.delete()
        self.assertEqual(apps.get_model("orchestration", "TurnToolCall").objects.count(), 0)
