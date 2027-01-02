"""#637: a "no" ends what Kazi learned not to ask about, and nothing else does."""
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone

from chatbot.models import Chatroom, Member
from chatbot.stream_v2_testkit import _response, _text, _tool
from chatbot.test_untrusted_history import READS, ScriptedChatCase, _uses
from orchestration.preference_mining import (
    LEARNED_OVERRIDES_KEY,
    _profile,
    ask_again,
    effective_approval_overrides,
    get_learned_overrides,
    merge_learned_overrides,
    mine_approval_overrides,
    mine_overrides,
)
from orchestration.shell.profile_store import change_preferences
from orchestration.tool_executor import get_tool_risk_info
from users.models import UserProfile, Workspace
from workflows.models import WorkflowApprovalRecord

MAIL = _tool("m1", "send_email", {"to": "ann@example.com", "subject": "Hi", "text": "Hello"})


class LearnedRuleCase:
    def _cards(self, *actions, status="approved", room=None, count=3, by=None, days_ago=1):
        for _ in range(count):
            row = WorkflowApprovalRecord.objects.create(
                requested_by=self.user, kind="agent_loop", room_id=(room or self.room).id, step_id="agent_loop:1",
                action=actions[0], status=status, reviewed_by=by,
                metadata={"calls": [{"tool_call_id": str(n), "tool": action} for n, action in enumerate(actions)]},
            )
            WorkflowApprovalRecord.objects.filter(pk=row.pk).update(created_at=timezone.now() - timedelta(days=days_ago))

    def _learn(self, *actions, **where):
        self._cards(*actions, **where)
        mine_approval_overrides()
        cache.clear()
        self.assertTrue(set(actions) <= set(self._learned(where.get("room"))))

    def _learned(self, room=None):
        cache.clear()
        return effective_approval_overrides(self.user.id, (room or self.room).id)

    def _stored(self):
        return UserProfile.objects.get(user=self.user).notification_preferences.get(LEARNED_OVERRIDES_KEY)


class ChatTests(LearnedRuleCase, ScriptedChatCase):
    """What the person does in the chat, through the real loop."""

    def _mail(self, *more):
        return self._ask("Email Ann", _uses(MAIL), *more).state

    def test_a_no_ends_the_rule_at_once(self):
        self._learn("send_email")
        self.assertEqual(self._mail(_response([_text("Sent.")])), "completed")
        # Untrusted text makes Kazi ask in spite of the rule.
        self._ask("Read the page", _uses(READS), _response([_text("Read.")]))
        self.assertEqual(self._mail(), "paused")
        self._ask("no")
        self._clock_runs_out()
        self.room.chats.all().delete()
        self.assertEqual(self._mail(), "paused")
        self.assertIsNone(self._stored())

    def test_a_yes_and_a_card_that_was_replaced_end_nothing(self):
        self._learn("send_email")
        self._ask("Read the page", _uses(READS), _response([_text("Read.")]))
        self.assertEqual(self._mail(), "paused")
        self.assertEqual(self._mail(), "paused")  # the first card is replaced
        self.assertEqual(WorkflowApprovalRecord.objects.filter(status="cancelled").count(), 1)
        self._ask("yes", _response([_text("Sent.")]))
        self.assertEqual(self._learned(), {"send_email": "auto"})

    def _nobody_answered(self):
        """The latest card was ended, no person is named for it, and the rule is still there, also after the nightly job."""
        card = WorkflowApprovalRecord.objects.latest("pk")
        self.assertEqual((card.status, card.reviewed_by_id), ("cancelled", None))
        self.assertEqual(self._learned(), {"send_email": "auto"})
        mine_approval_overrides()
        self.assertEqual(self._learned(), {"send_email": "auto"})

    def test_a_card_that_was_left_over_ends_nothing(self):
        self._learn("send_email")
        self._cards("send_email", status="pending", count=1)
        WorkflowApprovalRecord.objects.filter(status="pending").update(expires_at=timezone.now() + timedelta(minutes=5))
        self._ask("hello", _response([_text("Hello.")]))
        self._nobody_answered()

    def test_a_card_that_could_not_be_shown_ends_nothing(self):
        self._learn("send_email")
        self._ask("Read the page", _uses(READS), _response([_text("Read.")]))
        self.assertEqual(self._mail(), "paused")
        with patch("orchestration.coordinator.pending_approval_prompt", new=AsyncMock(return_value={})):
            self._ask("What is happening?", _response([_text("Nothing is running.")]))
        self._nobody_answered()

    def test_a_pause_that_could_not_be_saved_ends_nothing(self):
        self._learn("send_email")
        self._ask("Read the page", _uses(READS), _response([_text("Read.")]))
        with patch("orchestration.stream_seq.persist_run_seq", new=lambda *args, **kwargs: False):
            self.assertEqual(self._mail(), "cancelled")
        self._nobody_answered()


class RuleTests(LearnedRuleCase, TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = get_user_model().objects.create_user(username="learner", password="pw")  # nosec B106 test fixture
        self.room = Chatroom.objects.filter(participants__User=self.user).first()
        self.other_room = Chatroom.objects.create()
        self.other_room.participants.add(Member.objects.get(User=self.user))

    def _answer(self, *actions, status, by=None, room=None):
        """A card that waited and then got this ending, as the loop saves it."""
        self._cards(*actions, status="pending", count=1, room=room)
        row = WorkflowApprovalRecord.objects.get(status="pending")
        row.status, row.reviewed_by, row.reviewed_at = status, by, timezone.now()
        row.save(update_fields=["status", "reviewed_by", "reviewed_at", "review_comment"])

    def test_a_no_ends_the_rules_of_its_own_card_and_room_only(self):
        self._learn("send_email", "schedule_meeting", "set_reminder")
        self._learn("send_email", room=self.other_room)
        self._answer("send_email", "schedule_meeting", status="cancelled", by=self.user)
        self.assertEqual(self._learned(), {"set_reminder": "auto"})
        self.assertEqual(self._learned(self.other_room), {"send_email": "auto"})

    def test_what_is_not_a_no_ends_nothing_at_once_or_at_night(self):
        for status in ("timed_out", "cancelled", "rejected"):  # ran out; someone joined; its state was lost
            with self.subTest(status):
                WorkflowApprovalRecord.objects.all().delete()
                self._learn("send_email")
                self._answer("send_email", status=status)
                self.assertEqual(self._learned(), {"send_email": "auto"})
                mine_approval_overrides()
                self.assertEqual(self._learned(), {"send_email": "auto"})

    def test_what_is_not_a_no_still_stops_new_learning(self):
        self._cards("send_email")
        self._answer("send_email", status="timed_out")
        mine_approval_overrides()
        self.assertEqual(self._learned(), {})

    def test_time_alone_ends_nothing(self):
        self._learn("send_email")
        WorkflowApprovalRecord.objects.update(created_at=timezone.now() - timedelta(days=60))
        self._cards("schedule_meeting")
        mine_approval_overrides()
        self.assertEqual(self._learned(), {"send_email": "auto", "schedule_meeting": "auto"})

    def test_a_rule_read_while_it_was_taken_back_does_not_come_back(self):
        self._learn("send_email")
        cache.clear()

        def read_and_then_taken_back(user_id):
            profile = _profile(user_id)
            self.assertTrue(ask_again(user_id, self.room.id, "send_email"))
            return profile

        with patch("orchestration.preference_mining._profile", side_effect=read_and_then_taken_back) as read:
            get_learned_overrides(self.user.id)
        read.assert_called_once()
        self.assertEqual(effective_approval_overrides(self.user.id, self.room.id), {})

    def test_a_rule_read_before_a_no_was_saved_for_good_does_not_come_back(self):
        self._learn("send_email")
        cache.clear()
        before = _profile(self.user.id)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(ask_again(self.user.id, self.room.id, "send_email"))
            with patch("orchestration.preference_mining._profile", return_value=before):  # as another process still sees it
                get_learned_overrides(self.user.id)
        self.assertEqual(effective_approval_overrides(self.user.id, self.room.id), {})

    def test_when_the_answers_cannot_be_read_no_rule_is_used(self):
        self._learn("send_email")
        cache.clear()
        with patch("orchestration.preference_mining._refused", side_effect=DatabaseError("down")):
            with self.assertRaises(DatabaseError):  # a turn then goes on without learned rules
                merge_learned_overrides({}, self.user.id, self.room.id)

    def test_the_nightly_job_ends_what_a_no_could_not_end(self):
        self._learn("send_email")
        with patch("orchestration.preference_mining.change_preferences", side_effect=DatabaseError("down")), \
                self.assertLogs("orchestration.preference_mining", "ERROR"):
            self._answer("send_email", status="cancelled", by=self.user)
        self.assertEqual(self._stored(), {str(self.room.id): {"send_email": "auto"}})
        self.assertEqual(self._learned(), {})  # it is still stored, and not used
        mine_approval_overrides()
        self.assertEqual(self._learned(), {})
        self.assertIsNone(self._stored())

    def test_another_name_of_the_same_action_is_the_same_rule(self):
        self._learn("schedule_meeting")
        self._cards("book_meeting", status="cancelled", count=1, by=self.user)
        self.assertEqual(self._learned(), {})
        mine_approval_overrides()
        self.assertEqual(self._learned(), {})

    def test_money_is_never_learned(self):
        actions = ("withdraw", "create_invoice", "create_payment_link", "payment_link")
        self._cards(*actions)
        self._cards("send_email")
        mine_approval_overrides()
        self.assertEqual(self._stored(), {str(self.room.id): {"send_email": "auto"}})

    def test_a_rule_that_is_no_longer_learned_is_not_read_and_goes(self):
        change_preferences(self.user.id, lambda prefs: prefs.update(
            {LEARNED_OVERRIDES_KEY: {str(self.room.id): {"withdraw": "auto", "send_email": "auto"}}}))
        self.assertEqual(get_learned_overrides(self.user.id), {str(self.room.id): {"send_email": "auto"}})
        for action, asks in (("withdraw", True), ("send_email", False)):
            risk = get_tool_risk_info(action, merge_learned_overrides({}, self.user.id, self.room.id), {})
            self.assertEqual((action, risk["requires_confirmation"]), (action, asks))
        mine_approval_overrides()
        self.assertEqual(self._stored(), {str(self.room.id): {"send_email": "auto"}})

    def test_what_the_person_takes_back_is_not_learned_again_from_the_same_answers(self):
        self._learn("send_email")
        self.assertTrue(ask_again(self.user.id, self.room.id, "send_email"))
        self.assertEqual(self._learned(), {})
        mine_approval_overrides()
        self.assertEqual(self._learned(), {})
        self._cards("send_email", days_ago=-1)
        mine_approval_overrides()
        self.assertEqual(self._learned(), {"send_email": "auto"})

    def test_what_is_taken_back_while_the_nightly_job_runs_stays_taken_back(self):
        self._learn("send_email")

        def meanwhile(*given):
            self.assertTrue(ask_again(self.user.id, self.room.id, "send_email"))
            return mine_overrides(*given)

        with patch("orchestration.preference_mining.mine_overrides", side_effect=meanwhile) as mined:
            mine_approval_overrides()
        mined.assert_called_once()
        self.assertEqual(self._learned(), {})
        mine_approval_overrides()
        self.assertEqual(self._learned(), {})

    def test_taking_back_a_rule_that_is_not_there_changes_nothing(self):
        self._learn("send_email")
        before = UserProfile.objects.get(user=self.user).notification_preferences
        self.assertFalse(ask_again(self.user.id, self.room.id, "schedule_meeting"))
        self.assertFalse(ask_again(self.user.id, "x", "send_email"))
        self.assertEqual(UserProfile.objects.get(user=self.user).notification_preferences, before)


class SettingsPageTests(LearnedRuleCase, TestCase):
    """The person sees what Kazi no longer asks about, and can take it back."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = get_user_model().objects.create_user(username="learner", password="pw")  # nosec B106 test fixture
        Workspace.objects.get_or_create(user=self.user, defaults={"onboarding_completed": True})
        Workspace.objects.filter(user=self.user).update(onboarding_completed=True)
        self.room = Chatroom.objects.filter(participants__User=self.user).first()
        self.client.force_login(self.user)

    def _page(self):
        cache.clear()
        page = self.client.get("/accounts/settings/")
        self.assertEqual(page.status_code, 200)
        return page.content.decode()

    def test_a_learned_rule_is_listed_and_can_be_taken_back(self):
        self.assertIn("Kazi asks before everything that needs your yes", self._page())
        self._learn("send_email")
        page = self._page()
        self.assertIn("Send email", page)
        self.assertIn("General (AI)", page)
        reply = self.client.post("/accounts/settings/", {"section": "asks", "room": self.room.id, "action": "send_email"})
        self.assertRedirects(reply, "/accounts/settings/#asks", fetch_redirect_response=False)
        self.assertEqual(self._learned(), {})
        self.assertIn("Kazi asks before everything that needs your yes", self._page())

    def test_a_chat_the_person_left_has_no_name(self):
        gone = Chatroom.objects.create()
        gone.participants.add(Member.objects.get(User=get_user_model().objects.create_user(username="stranger")))
        self._learn("send_email", room=gone)
        page = self._page()
        self.assertIn("A chat you are not in any more", page)
        self.assertNotIn("stranger", page)

    def test_only_what_would_ask_is_listed(self):
        # A command is decided by what it does, so a rule about all commands has no effect.
        self._learn("run_command", "search_info", "send_email")
        page = self._page()
        self.assertEqual([name in page for name in ("Send email", "Run command", "Search info")], [True, False, False])

    def test_nobody_changes_the_rules_of_another_person(self):
        self._learn("send_email")
        other = get_user_model().objects.create_user(username="other")
        Workspace.objects.update_or_create(user=other, defaults={"onboarding_completed": True})
        self.client.force_login(other)
        reply = self.client.post("/accounts/settings/", {"section": "asks", "room": self.room.id, "action": "send_email"})
        self.assertRedirects(reply, "/accounts/settings/#asks", fetch_redirect_response=False)
        self.assertEqual(self._learned(), {"send_email": "auto"})
