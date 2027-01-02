"""#636: after untrusted text, a plain email to somebody the person said yes to before goes out without a question.

The real loop runs; the model and the mail service are scripted. Each test starts from a room where emails may go
out without asking, and from a turn that read untrusted text.
"""
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from django.db import DatabaseError
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from orchestration import ask_first, test_ask_first as ask
from orchestration.agent_loop import resume_after_confirmation
from orchestration.approved_before import _addresses, _holds_a_link
from orchestration.models import ActionReceipt, Turn

ANN, BEN = "ann.otieno@example.com", "ben@example.com"
ALWAYS = {"approval_overrides": {"send_email": "auto"}}
MAIL = {"to": ANN, "subject": "Friday", "text": "Hi Ann, see you at 10:30. Bring the forms.\nAnn"}


@override_settings(KAZI_TOKEN_STREAMING=False)
class ApprovedBeforeTests(TransactionTestCase):
    _person, _join = ask.AskFirstTests._person, ask.AskFirstTests._join
    _drive, _run = ask.AskFirstTests._drive, ask.AskFirstTests._run

    def setUp(self):
        ask.AskFirstTests.setUp(self)
        self.sent = AsyncMock(return_value={"status": "success", "effect": "accepted", "message": "Sent."})
        tools = {"send_email": MagicMock(execute=self.sent, preview=AsyncMock(return_value=None)),
                 "send_telegram_message": MagicMock(execute=self.sent, preview=AsyncMock(return_value=None))}
        for started in (patch("orchestration.tool_executor._get_connector_map", return_value=tools),
                        patch("orchestration.tool_schemas._configured_actions", return_value=set(tools))):
            started.start()
            self.addCleanup(started.stop)

    def _approved(self, to=ANN, days=1, basis="human", status="success", action="send_email", user=None, room=None):
        then = timezone.now() - timedelta(days=days)
        with patch("django.utils.timezone.now", return_value=then):  # a receipt is never changed afterwards
            receipt = ActionReceipt.objects.create(
                user=user or self.user, room=room or self.room, action=action, params={"to": to}, status=status,
                result={"approval_basis": basis} if basis else {})
        self.assertEqual(receipt.created_at, then)

    def _asks(self, preferences=ALWAYS, name="send_email", **given):
        """Whether this email waits for a yes, and then says why."""
        self.sent.reset_mock()
        mail = {key: value for key, value in {**MAIL, **given}.items() if value is not None}
        asked = self._run(ask._step((name, mail)), preferences=preferences, history_tainted=True)
        self.assertEqual(self.sent.await_count, 0 if asked else 1)
        if asked:
            self.assertIn(ask.AFTER_UNTRUSTED, asked)
        return bool(asked)

    def test_a_plain_email_to_somebody_approved_before_goes_out(self):
        self.assertTrue(self._asks())
        self._approved()
        self.assertFalse(self._asks())
        self.assertFalse(self._asks(to=ANN.upper(), text="Call +254 700 111 222 or write to ben@example.com."))
        self._approved(to=f"{BEN}, cy@example.com")
        self.assertFalse(self._asks(to=f"{ANN},{BEN}"))

    def test_the_yes_itself_is_what_counts_and_a_send_without_a_question_is_not_one(self):
        turn = Turn.objects.create(room=self.room, user=self.user, state="running", started_at=timezone.now())
        self.context.update(turn_id=str(turn.pk), turn_live=lambda: True)
        self.assertIsNotNone(self._run(ask._step(("send_email", MAIL))))
        self._drive(lambda: resume_after_confirmation(context=dict(self.context), preferences={}))
        self.assertEqual(self.sent.await_count, 1)
        self.context.pop("turn_id")
        self.assertFalse(self._asks(text="Another one."))

        # 31 days later the yes is too old, and what goes out by itself then does not renew it.
        with patch("orchestration.approved_before.timezone") as clock:
            clock.now.return_value = timezone.now() + timedelta(days=31)
            self.assertTrue(self._asks(text="A third one."))
            with patch("django.utils.timezone.now", return_value=clock.now.return_value):
                self._run(ask._step(("send_email", {**MAIL, "text": "A fourth one."})), preferences=ALWAYS)
            self.assertEqual(self.sent.await_count, 1)
            self.assertTrue(self._asks(text="A fifth one."))

    def test_any_other_call_asks_and_says_why(self):
        self._approved()
        self._approved(to="Ann Otieno <cy@example.com>")
        for what, given in (
            ("a link", {"text": "See https://example.org/?q=secret"}), ("a link in the subject", {"subject": "example.org/secret"}),
            ("a link without https", {"text": "See example.org/secret"}),
            ("a line break in the subject", {"subject": f"Rent\r\nBcc: {BEN}"}),
            ("a line break at its end", {"subject": "Rent\n"}), ("another one", {"subject": "Rent\r"}),
            ("html", {"html": "<b>Hi</b>"}), ("a sender", {"from": BEN}),
            ("a copy", {"cc": BEN}), ("somebody new", {"to": BEN}), ("somebody new too", {"to": f"{ANN}, {BEN}"}),
            ("a name in front", {"to": f"Ann <{ANN}>"}), ("one never plainly approved", {"to": "cy@example.com"}),
            ("another separator", {"to": f"{ANN};{BEN}"}), ("no words", {"text": None, "html": "x"}),
        ):
            with self.subTest(what):
                self.assertTrue(self._asks(**given))

    def test_only_this_persons_recent_yes_in_this_room_counts(self):
        other = self._join("bea")
        elsewhere = ask.Chatroom.objects.filter(participants__User=other).exclude(pk=self.room.pk).first()
        cases = (
            ("another person", {"user": other}), ("another room", {"room": elsewhere}), ("too old", {"days": 31}),
            ("no yes", {"basis": ""}), ("a rule", {"basis": "allowlist"}), ("not sent", {"status": "error"}),
            ("not sure", {"status": "pending"}), ("another action", {"action": "create_invoice"}),
        )
        for number, (what, more) in enumerate(cases):
            with self.subTest(what):
                self._approved(to=f"ann{number}@example.com", **more)
                self.assertTrue(self._asks(to=f"ann{number}@example.com"))

    def test_without_a_stored_rule_it_asks_as_before(self):
        self._approved()
        self.assertTrue(self._asks(preferences={}))

    def test_when_the_receipts_cannot_be_read_it_asks(self):
        self._approved()
        with patch("orchestration.approved_before._said_yes_to", side_effect=DatabaseError("down")):
            self.assertTrue(self._asks())

    def test_a_send_that_may_already_have_gone_out_asks(self):
        self._approved()

        async def maybe_sent(calls, log, context):
            calls[0][ask_first.REASON] = "It may already have gone out."
            return []

        with patch("orchestration.agent_loop.look_back", new=maybe_sent):
            self.assertTrue(self._asks())

    def test_telegram_and_a_helper_still_cannot(self):
        self._approved()
        asked = self._run(ask._step(ask.TELEGRAM[0]), preferences={"approval_overrides": {"send_telegram_message": "auto"}},
                          history_tainted=True)
        self.assertIn(ask.AFTER_UNTRUSTED, asked or "")
        self._run(ask._step(("delegate_task", {"task": "mail Ann"})), ask._step(("send_email", MAIL), start=5), ask._say("Done."),
                  preferences=ALWAYS, history_tainted=True)
        self.assertEqual(self.sent.await_count, 0)


class PlainTests(SimpleTestCase):
    def test_links_are_found_in_every_form(self):
        for text in ("https://a.example/x", "HTTP://10.0.0.1", "https:example", "http:/example", "go to example.com", "go to example.com/secret", "www.x", "a\uff0eexample\u3002com",
                     "exam\u200bple.\u200bcom", "[here](x)", "<img src=x>", "1.2.3.4", "mailto:x", "tel:123", "ann@example.com/secret",
                     "ann@example.com?body=secret", "x:y@example.com", "//ann@example.com", "пример.рф", "xn--e1afmkfd.xn--p1ai", "\\\\host\\x"):
            with self.subTest(text):
                self.assertTrue(_holds_a_link(text))

    def test_ordinary_words_are_not_links(self):
        for text in ("", "See you at 10.30, e.g. on 12.01.2027.", "It costs 1,200.50. Thanks.", "Write to ann@example.com.", "Is it ann@example.com?",
                     "3 < 4 and 5 > 2", "Ann...then Ben", "Call +254 700 111 222", "To: Ann\nRe: forms (2)", "Asante sana! Karibu."):
            with self.subTest(text):
                self.assertFalse(_holds_a_link(text))

    def test_an_address_that_is_not_clear_is_none(self):
        self.assertEqual(_addresses(f"{ANN} , {BEN}"), {ANN, BEN})
        for to in (None, "", " ", [ANN], {"a": 1}, f"{ANN},", f"{ANN} {BEN}", f"Ann <{ANN}>", f"{ANN}\n{BEN}", f"{ANN}\n", f"\u00a0{ANN}", f"{ANN}\nBcc: x@example.org",
                   "ann@example", "ann@exаmple.com", "ann@@example.com", f'"{ANN}"', "a..b@example.com"):
            with self.subTest(to=to):
                self.assertEqual(_addresses(to), frozenset())
