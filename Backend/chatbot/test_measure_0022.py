"""Temporary, for one CI run: how long migration 0022 takes on Postgres, and how long a chat waits meanwhile."""
import sys
import threading
import time
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from chatbot.models import Chatroom, Member, Message


@skipUnless(connection.vendor == "postgresql", "measures Postgres")
class Measure(TransactionTestCase):
    def test_measure(self):
        User = get_user_model()
        User.objects.bulk_create(User(username=f"p{n}") for n in range(500))
        members = Member.objects.bulk_create(Member(User=user) for user in User.objects.all())
        rooms = Chatroom.objects.bulk_create(Chatroom(encryption_key="x") for _ in range(2000))
        Seat, Said = Chatroom.participants.through, Chatroom.chats.through
        Seat.objects.bulk_create(
            Seat(chatroom_id=room.pk, member_id=members[(at + more) % 500].pk) for at, room in enumerate(rooms) for more in range(1 + at % 3)
        )
        now = timezone.now()
        said = Message.objects.bulk_create(
            (Message(member=members[n % 500], content="x" * 300, timestamp=now) for n in range(100_000)), batch_size=5000,
        )
        Said.objects.bulk_create((Said(chatroom_id=rooms[n % 2000].pk, message_id=one.pk) for n, one in enumerate(said)), batch_size=5000)
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE chatbot_chatroom DROP COLUMN has_been_shared")
            cursor.execute("DELETE FROM django_migrations WHERE app = 'chatbot' AND name = '0022_chatroom_has_been_shared'")
            cursor.execute("ANALYZE")
        waits, done = [], threading.Event()

        def read():
            while not done.is_set():
                start = time.monotonic()
                Chatroom.objects.values_list("encryption_key").first()
                waits.append(time.monotonic() - start)
                time.sleep(0.002)
            connection.close()

        reader = threading.Thread(target=read)
        reader.start()
        start = time.monotonic()
        MigrationExecutor(connection).migrate([("chatbot", "0022_chatroom_has_been_shared")])
        took = time.monotonic() - start
        done.set()
        reader.join(30)
        shared = Chatroom.objects.filter(has_been_shared=True).count()
        sys.stderr.write(f"\nMEASURED 0022: 2000 rooms, 100000 messages, {took:.2f} s in all, longest wait {max(waits):.2f} s, {shared} marked\n")
