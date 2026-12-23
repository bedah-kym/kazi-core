"""#489: files sent in a chat open for the people in the room, and for nobody else."""
from __future__ import annotations

import base64
import json
import os
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from chatbot.consumers import ChatConsumer
from chatbot.history import DECRYPT_FAILED
from chatbot.kazi_messages import encrypt_for_room
from chatbot.models import Chatroom, DocumentUpload, Member, Message
from chatbot.tasks import _get_room_cipher
from chatbot.uploads import open_upload
from workflows.models import Persona

BODY = b"0123456789"


class OpenUploadTests(TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        here = override_settings(MEDIA_ROOT=str(self.root), DEBUG=False)
        here.enable()
        self.addCleanup(here.disable)
        people = get_user_model().objects
        self.ann = people.create_user(username="ann", password="pw")  # nosec B106 — fake test credential
        self.eve = people.create_user(username="eve", password="pw")  # nosec B106 — fake test credential
        self.room = Chatroom.objects.get(participants__User=self.ann)
        self.eves_room = Chatroom.objects.get(participants__User=self.eve)

    def _keep(self, name, body=BODY):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return f"/uploads/{name}"

    def _open(self, url, user=None, **headers):
        """The answer and its whole body, read the way the ASGI server reads it."""
        self.async_client.logout()
        self.async_client.force_login(user or self.ann)

        async def ask():
            response = await self.async_client.get(url, headers=headers)
            body = b"".join([part async for part in response]) if response.streaming else response.content
            return response, body

        return async_to_sync(ask)()

    def _status(self, url, user=None):
        return self._open(url, user)[0].status_code

    def _say(self, room, user, text, when=None):
        message = Message.objects.create(
            member=Member.objects.get(User=user), content=json.dumps(encrypt_for_room(room, {"content": text})),
            timestamp=when or timezone.now(),
        )
        room.chats.add(message)
        return message

    # --- who may open ---------------------------------------------------

    def test_every_kind_of_room_file_opens_for_the_room_and_only_for_the_room(self):
        for folder in ("chat_uploads", "documents", "voice", "voice_notes", "ai_speech"):
            with self.subTest(folder):
                url = self._keep(f"{folder}/{self.room.id}/a.png")
                response, body = self._open(url)
                self.assertEqual((response.status_code, body), (200, BODY))
                self.assertEqual(self._status(url, self.eve), 404)

    def test_someone_who_left_the_room_loses_its_files_at_once(self):
        url = self._keep(f"documents/{self.room.id}/a.pdf")
        self.assertEqual(self._status(url), 200)
        self.room.participants.remove(Member.objects.get(User=self.ann))
        self.assertEqual(self._status(url), 404)

    def test_a_signed_out_browser_is_sent_to_the_login_page(self):
        response = self.client.get(self._keep(f"documents/{self.room.id}/a.pdf"))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/accounts/login/"), response["Location"])

    def test_a_check_that_fails_opens_nothing(self):
        url = self._keep(f"documents/{self.room.id}/a.pdf")
        with patch("chatbot.uploads.Chatroom.objects.filter", side_effect=RuntimeError("database down")):
            with self.assertRaisesMessage(RuntimeError, "database down"):  # a 500 for the browser, and no file
                self._open(url)

    def test_no_address_leads_out_of_the_room_or_the_uploads_folder(self):
        self._keep(f"documents/{self.eves_room.id}/secret.txt")
        self._keep(f"documents/{self.room.id}/mine.txt")
        self._keep("other/secret.txt")
        self._keep("loose.txt")
        mine, eves = self.room.id, self.eves_room.id
        self.assertEqual(self._status(f"/uploads/documents/{mine}/mine.txt"), 200)
        (self.root.parent / "outside-kazi.txt").write_bytes(b"outside")
        self.addCleanup((self.root.parent / "outside-kazi.txt").unlink)
        for name in (
            f"documents/{mine}/../{eves}/secret.txt", f"documents/{mine}/..%5C{eves}%5Csecret.txt",
            f"documents/{mine}/%2e%2e/{eves}/secret.txt", f"documents/{mine}//mine.txt", f"documents/{mine}/x/mine.txt",
            "../outside-kazi.txt", "%2e%2e/outside-kazi.txt", "documents/../../outside-kazi.txt",
            f"documents/{mine}/mine.txt%00.png", "other/secret.txt", "loose.txt", f"documents/{mine}", "documents/",
            f"documents/{mine}/{'x' * 300}",
        ):
            with self.subTest(name):
                self.assertEqual(self._status(f"/uploads/{name}"), 404)

    def test_faces_open_for_the_people_who_see_them(self):
        face = self._keep("avatars/avatar_1.webp")
        self.assertEqual((self._status(face), self._status(face, self.eve)), (200, 200))
        helper = self._keep("persona_avatars/helper.png")
        persona = Persona.objects.create(user=self.ann, name="Helper", avatar="persona_avatars/helper.png")
        self.assertEqual((self._status(helper), self._status(helper, self.eve)), (200, 404))
        persona.room = self.eves_room
        persona.save()
        self.assertEqual(self._status(helper, self.eve), 200)

    # --- files from before the room was part of the address -------------

    def test_an_older_file_belongs_to_the_room_it_was_sent_in(self):
        url = self._keep("chat_uploads/abc123.pdf")
        self.assertEqual(self._status(url), 404)  # sent nowhere
        self._say(self.room, self.ann, f"[report](<{url}>)")
        self.assertEqual((self._status(url), self._status(url, self.eve)), (200, 404))
        # Repeating a link does not move the file: not soon after, and not much later.
        self._say(self.eves_room, self.eve, url)
        self.assertEqual(self._status(url, self.eve), 404)

    def test_an_older_file_cannot_be_claimed_by_posting_its_link_later(self):
        url = self._keep("documents/abc123.pdf")
        saved = timezone.now() - timedelta(days=30)
        os.utime(self.root / "documents/abc123.pdf", (saved.timestamp(), saved.timestamp()))
        self._say(self.eves_room, self.eve, url)
        self.assertEqual(self._status(url, self.eve), 404)
        self._say(self.room, self.ann, url, when=saved + timedelta(seconds=20))
        self.assertEqual((self._status(url), self._status(url, self.eve)), (200, 404))

    def test_an_older_file_stays_closed_when_an_earlier_message_cannot_be_read(self):
        """The unreadable one may be the one that sent the file, so a later one proves nothing."""
        url = self._keep("documents/abc123.pdf")
        sent = self._say(self.room, self.ann, url)
        readable = sent.content
        Message.objects.filter(pk=sent.pk).update(content=json.dumps({"data": "AAAA", "nonce": "AAAA"}))
        self._say(self.eves_room, self.eve, url)
        self.assertEqual((self._status(url), self._status(url, self.eve)), (404, 404))
        Message.objects.filter(pk=sent.pk).update(content=readable)
        self.assertEqual((self._status(url), self._status(url, self.eve)), (200, 404))

    def test_nobody_can_close_an_older_file_by_typing_the_error_text(self):
        url = self._keep("documents/abc123.pdf")
        self._say(self.eves_room, self.eve, DECRYPT_FAILED)
        self._say(self.room, self.ann, url)
        self.assertEqual((self._status(url), self._status(url, self.eve)), (200, 404))

    def test_an_older_voice_note_belongs_to_its_message(self):
        url = self._keep("voice/abc123.webm")
        note = self._say(self.room, self.ann, "[Voice Message]")
        Message.objects.filter(pk=note.pk).update(audio_url=url, is_voice=True)
        self._say(self.eves_room, self.eve, url)
        self.assertEqual((self._status(url), self._status(url, self.eve)), (200, 404))

    # --- how it is sent -------------------------------------------------

    def test_only_harmless_kinds_are_shown_and_the_rest_are_downloads(self):
        shown = {"a.png": "image/png", "a.PDF": "application/pdf", "a.webm": "audio/webm", "a.txt": "text/plain; charset=utf-8"}
        for name, kind in shown.items():
            with self.subTest(name):
                response, _body = self._open(self._keep(f"documents/{self.room.id}/{name}"))
                self.assertEqual((response["Content-Type"], response.get("Content-Disposition")), (kind, None))
                self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        for name in ("a.html", "a.svg", "a.xml", "a.js", "a.docx", "a"):
            with self.subTest(name):
                response, _body = self._open(self._keep(f"documents/{self.room.id}/{name}"))
                self.assertEqual((response["Content-Type"], response["Content-Disposition"]),
                                 ("application/octet-stream", "attachment"))
                self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_a_player_can_ask_for_a_part(self):
        url = self._keep(f"voice/{self.room.id}/a.webm")
        for asked, body, sent in (
            ("bytes=0-1", b"01", "bytes 0-1/10"), ("bytes=4-", b"456789", "bytes 4-9/10"),
            ("bytes=8-99", b"89", "bytes 8-9/10"), ("bytes=-3", b"789", "bytes 7-9/10"),
        ):
            with self.subTest(asked):
                response, got = self._open(url, range=asked)
                self.assertEqual((response.status_code, got, response["Content-Range"]), (206, body, sent))
                self.assertEqual(response["Content-Length"], str(len(body)))
        response, _body = self._open(url, range="bytes=10-")
        self.assertEqual((response.status_code, response["Content-Range"]), (416, "bytes */10"))
        for odd in ("bytes=-", "bytes=a-b", "bytes=0-1,4-5", "lines=1-2"):
            with self.subTest(odd):
                self.assertEqual(self._open(url, range=odd)[1], BODY)

    def test_an_empty_file_and_a_question_without_a_body(self):
        response, body = self._open(self._keep(f"documents/{self.room.id}/empty.txt", b""))
        self.assertEqual((response.status_code, response["Content-Length"], body), (200, "0", b""))
        self.client.force_login(self.ann)
        url = self._keep(f"documents/{self.room.id}/a.txt")
        self.assertEqual((self.client.head(url)["Content-Length"], self.client.post(url).status_code), ("10", 405))

    def test_a_question_about_a_file_does_not_read_it(self):
        name = f"documents/{self.room.id}/a.txt"
        self._keep(name)
        # Asked of the view itself: the test client drops a HEAD body, the real server reads it all first.
        request = RequestFactory().head(f"/uploads/{name}")
        request.user = self.ann
        response = open_upload(request, name)

        async def sent():
            return b"".join([part async for part in response])

        self.assertEqual((response.status_code, response["Content-Length"], async_to_sync(sent)()), (200, "10", b""))

    def test_a_file_longer_than_one_read_arrives_whole(self):
        body = os.urandom(600_001)
        response, got = self._open(self._keep(f"documents/{self.room.id}/big.pdf", body))
        self.assertEqual((response["Content-Length"], got == body), ("600001", True))

    def test_the_browser_asks_again_each_time_and_a_removed_member_gets_nothing_from_its_copy(self):
        url = self._keep(f"documents/{self.room.id}/a.png")
        first, _body = self._open(url)
        self.assertEqual(first["Cache-Control"], "private, no-cache")
        seen = {"if-modified-since": first["Last-Modified"]}
        self.assertEqual(self._open(url, **seen)[0].status_code, 304)
        self.assertEqual(self._open(url, self.eve, **seen)[0].status_code, 404)

    # --- sending a file puts it in its room -----------------------------

    def _upload(self, **extra):
        self.client.force_login(self.ann)
        return self.client.post("/uploads/", {"file": SimpleUploadedFile("cat.png", BODY), **extra})

    def test_an_upload_from_the_page_belongs_to_the_room(self):
        url = self._upload(room_id=self.room.id).json()["fileUrl"]
        self.assertRegex(url, rf"^/uploads/documents/{self.room.id}/[0-9a-f-]{{36}}\.png$")
        self.assertEqual((self._open(url)[1], self._status(url, self.eve)), (BODY, 404))

    def test_the_storage_is_not_told_the_type_the_browser_claimed(self):
        """A bucket serves a file as the type it was given: a "note.txt" must not become a web page there."""
        self.client.force_login(self.ann)
        note = SimpleUploadedFile("note.txt", b"<script>", content_type="text/html")
        kept = []
        with patch("chatbot.views.default_storage") as bucket:
            bucket.save.side_effect = lambda name, file: kept.append((name, file.read(), getattr(file, "content_type", None)))
            bucket.url.return_value = "https://files.example/note.txt"
            answer = self.client.post("/uploads/", {"file": note, "room_id": self.room.id})
        self.assertEqual(answer.json()["fileUrl"], "https://files.example/note.txt")
        [(name, body, told)] = kept
        self.assertRegex(name, rf"^documents/{self.room.id}/[0-9a-f-]{{36}}\.txt$")
        self.assertEqual((body, told), (b"<script>", None))

    def test_a_document_for_the_assistant_gets_a_name_nobody_can_guess(self):
        self.client.force_login(self.ann)
        with patch("chatbot.tasks.process_document_task.delay"):
            answer = self.client.post(
                reverse("chatbot:upload-document", args=[self.room.id]), {"file": SimpleUploadedFile("Payslip.PDF", BODY)},
            )
        self.assertEqual((answer.status_code, answer.json()["file_name"]), (201, "Payslip.PDF"))
        stored = DocumentUpload.objects.get(user=self.ann).file_path
        self.assertRegex(stored, rf"^documents/{self.room.id}/[0-9a-f-]{{36}}\.pdf$")
        self.assertEqual((self._open(f"/uploads/{stored}")[1], self._status(f"/uploads/{stored}", self.eve)), (BODY, 404))

    def test_nobody_can_upload_into_a_room_they_are_not_in(self):
        for room_id in (self.eves_room.id, 999_999, "../1", "x"):
            with self.subTest(room_id):
                self.assertEqual(self._upload(room_id=room_id).status_code, 403)
        self.assertEqual(list(self.root.rglob("*.png")), [])

    def test_files_and_voice_notes_sent_through_the_socket_belong_to_the_room(self):
        consumer = ChatConsumer()
        consumer.scope = {"user": self.ann}
        consumer.room_name = str(self.room.id)
        consumer.room_group_name = f"chat_{self.room.id}"
        consumer.aes_gcm = _get_room_cipher(self.room)
        consumer.channel_layer = MagicMock(group_send=AsyncMock())
        consumer.send_chat_message = AsyncMock()
        for send, name, folder in ((consumer.file_message, "a.pdf", "chat_uploads"), (consumer.voice_message, "a.webm", "voice")):
            with self.subTest(folder), patch("notifications.services.NotificationService.notify_room_message"):
                async_to_sync(send)({
                    "from": "ann", "chatid": str(self.room.id), "file_name": name,
                    "file_data": base64.b64encode(BODY).decode(),
                })
                [path] = (self.root / folder).rglob("*.*")
                self.assertEqual(path.parent.name, str(self.room.id))
                url = f"/uploads/{folder}/{self.room.id}/{path.name}"
                self.assertEqual((self._open(url)[1], self._status(url, self.eve)), (BODY, 404))
