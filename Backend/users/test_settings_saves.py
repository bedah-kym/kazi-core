"""#220: a settings save changes its own part only."""
import io
import tempfile
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.models import QuerySet
from django.db.models.signals import pre_save
from django.test import RequestFactory, TransactionTestCase, override_settings
from django.utils import timezone
from PIL import Image

from orchestration import initiative, preference_mining
from orchestration.shell.profile_store import profile, write_key
from users.auth_views import onboarding
from users.avatar_views import avatar_upload
from users.feature_views import settings as settings_page
from users.forms import UserProfileForm
from users.models import UserProfile, Workspace

User = get_user_model()
PROFILE = {"section": "profile", "first_name": "Jo", "last_name": "M", "email": "jo@example.com",
           "theme_preference": "dark", "assistant_tone": "", "digest_frequency": "daily"}
CAPABILITIES = {"section": "capabilities", "capability_mode": "custom", "allow_email": "on"}
NOTIFICATIONS = {"section": "notifications", "notif__reminder.due__email": "on"}


def _person():
    user = User.objects.create_user(username="settler", email="settler@example.com")
    Workspace.objects.create(user=user, onboarding_completed=True)
    return user


def _picture():
    sent = io.BytesIO()
    Image.new("RGB", (8, 8)).save(sent, "PNG")
    return SimpleUploadedFile("me.png", sent.getvalue(), "image/png")


class OwnPartTests(TransactionTestCase):
    def setUp(self):
        self.user = _person()

    def _stored(self):
        return UserProfile.objects.get(user=self.user).notification_preferences

    def _save_from_an_open_page(self, data):
        """The request read the profile, then something else in Kazi changed it, then the request saves."""
        opened = User.objects.get(id=self.user.id)
        self.assertIsNotNone(opened.profile)
        write_key(profile(self.user.id), "elsewhere", {"on": False})
        UserProfile.objects.filter(user=self.user).update(ai_personalization_enabled=False, timezone="Africa/Nairobi")
        request = RequestFactory().post("/accounts/settings/", data)
        request.user, request.session = opened, {}
        request._messages = FallbackStorage(request)
        self.assertEqual(settings_page(request).status_code, 302)

    def test_a_choice_made_meanwhile_stays(self):
        for data, key, value in ((PROFILE, "digest_frequency", "daily"), (CAPABILITIES, "allow_email", True),
                                 (NOTIFICATIONS, "whatsapp_opt_in", True)):
            with self.subTest(data["section"]):
                UserProfile.objects.filter(user=self.user).update(
                    notification_preferences={"elsewhere": {"on": True}}, ai_personalization_enabled=True, timezone="UTC")
                self._save_from_an_open_page(data)
                stored = UserProfile.objects.get(user=self.user)
                self.assertEqual(stored.notification_preferences["elsewhere"], {"on": False})
                self.assertEqual(stored.notification_preferences[key], value)
                self.assertEqual((stored.ai_personalization_enabled, stored.timezone), (False, "Africa/Nairobi"))

        self.user.refresh_from_db()
        self.assertEqual((self.user.first_name, UserProfile.objects.get(user=self.user).theme_preference), ("Jo", "dark"))

    def test_a_whatsapp_tick_saved_meanwhile_stays_with_its_number(self):
        for data in (PROFILE, CAPABILITIES):
            with self.subTest(data["section"]):
                UserProfile.objects.filter(user=self.user).update(notification_preferences={"phone_number": "+254700000000"})
                opened = User.objects.get(id=self.user.id)
                self.assertIsNotNone(opened.profile)
                self.client.force_login(self.user)
                self.client.post("/accounts/settings/", {"section": "notifications", "notif__reminder.due__whatsapp": "on"})
                request = RequestFactory().post("/accounts/settings/", data)
                request.user, request.session = opened, {}
                request._messages = FallbackStorage(request)
                self.assertEqual(settings_page(request).status_code, 302)

                stored = self._stored()
                self.assertIs(stored.get("whatsapp_opt_in"), True)
                self.assertIs(stored["notify_matrix"]["reminder.due"]["whatsapp"], True)
                self.assertEqual(stored["phone_number"], "+254700000000")

    def test_saving_the_account_leaves_the_profile_alone(self):
        opened = User.objects.get(id=self.user.id)
        self.assertIsNotNone(opened.profile)
        write_key(profile(self.user.id), "elsewhere", {"on": False})
        opened.save()

        self.assertEqual(self._stored(), {"elsewhere": {"on": False}})

    def test_the_first_steps_change_their_own_fields_only(self):
        Workspace.objects.filter(user=self.user).delete()
        opened = User.objects.get(id=self.user.id)
        self.assertIsNotNone(opened.profile)
        write_key(profile(self.user.id), "elsewhere", {"on": False})
        request = RequestFactory().post("/accounts/onboarding/?step=2", {"role": "Founder", "industry": "Farming"})
        request.user, request.session = opened, {}
        self.assertEqual(onboarding(request).status_code, 302)

        stored = UserProfile.objects.get(user=self.user)
        self.assertEqual((stored.role, stored.industry), ("Founder", "Farming"))
        self.assertEqual(stored.notification_preferences, {"elsewhere": {"on": False}})

    def _second_step(self, data):
        """The first steps read the profile, then it changed elsewhere, then they save. Returns the stored row."""
        Workspace.objects.filter(user=self.user).delete()
        row = UserProfile.objects.filter(user=self.user)
        row.update(role="old", industry="old", avatar="avatars/old.webp")
        opened = User.objects.get(id=self.user.id)
        self.assertEqual(opened.profile.role, "old")
        row.update(role="new", industry="new", avatar="avatars/new.webp")
        request = RequestFactory().post("/accounts/onboarding/?step=2", data)
        request.user, request.session = opened, {}
        with tempfile.TemporaryDirectory() as folder, override_settings(MEDIA_ROOT=folder):
            self.assertEqual(onboarding(request).status_code, 302)
        return row.get()

    def test_the_first_steps_leave_what_was_not_filled_in(self):
        for data, expected in (({}, ("new", "new")), ({"role": "Founder"}, ("Founder", "new")),
                               ({"industry": "Farming"}, ("new", "Farming"))):
            with self.subTest(data):
                stored = self._second_step(data)
                self.assertEqual((stored.role, stored.industry, stored.avatar.name), (*expected, "avatars/new.webp"))

        stored = self._second_step({"avatar": _picture()})
        self.assertEqual((stored.role, stored.industry), ("new", "new"))
        self.assertIn(f"avatar_{self.user.id}_", stored.avatar.name)

    def test_a_picture_that_could_not_be_kept_leaves_no_link_to_the_deleted_one(self):
        with patch("django.db.models.fields.files.FieldFile.save", side_effect=OSError("disk full")):
            self.assertFalse(self._second_step({"avatar": _picture()}).avatar)

    def test_the_profile_form_gives_back_what_it_saved(self):
        row = UserProfile.objects.filter(user=self.user)
        for commit, stored in ((True, "warm"), (False, "formal")):
            with self.subTest(commit=commit):
                row.update(notification_preferences={"assistant_tone": "formal", "elsewhere": 1})
                form = UserProfileForm({**PROFILE, "assistant_tone": "warm"}, instance=row.get())
                self.assertTrue(form.is_valid(), form.errors)
                row.update(notification_preferences={"assistant_tone": "formal", "elsewhere": 2})
                given = form.save(commit=commit).notification_preferences
                self.assertEqual((given["assistant_tone"], given["elsewhere"]), ("warm", 2 if commit else 1))
                self.assertEqual((self._stored()["assistant_tone"], self._stored()["elsewhere"]), (stored, 2))

    def test_a_new_picture_changes_the_picture_only(self):
        opened = User.objects.get(id=self.user.id)
        self.assertIsNotNone(opened.profile)
        write_key(profile(self.user.id), "elsewhere", {"on": False})
        request = RequestFactory().post("/accounts/avatar/upload/", {"avatar": _picture()})
        request.user = opened
        with tempfile.TemporaryDirectory() as folder, override_settings(MEDIA_ROOT=folder):
            self.assertEqual(avatar_upload(request).status_code, 200)

        stored = UserProfile.objects.get(user=self.user)
        self.assertIn(f"avatar_{self.user.id}_", stored.avatar.name)
        self.assertEqual(stored.notification_preferences, {"elsewhere": {"on": False}})

    def test_saving_the_profile_section_keeps_a_picture_changed_meanwhile(self):
        change = UserProfile.objects.filter(user=self.user)

        def new_picture(sender, **kwargs):
            pre_save.disconnect(new_picture, sender=UserProfile)
            change.update(avatar="avatars/new.webp")

        pre_save.connect(new_picture, sender=UserProfile)
        self.client.force_login(self.user)
        self.client.post("/accounts/settings/", PROFILE)

        self.assertEqual(change.get().avatar.name, "avatars/new.webp")
        self.assertEqual(change.get().theme_preference, "dark")

    def test_every_change_of_the_preferences_holds_the_lock(self):
        held = []
        locks = patch.object(QuerySet, "select_for_update", autospec=True, side_effect=QuerySet.select_for_update).start()
        self.addCleanup(patch.stopall)

        def note(sender, update_fields, **kwargs):
            if update_fields is None or "notification_preferences" in update_fields:
                held.append(connection.in_atomic_block and locks.call_count == 1)

        pre_save.connect(note, sender=UserProfile)
        self.addCleanup(pre_save.disconnect, note, sender=UserProfile)
        self.client.force_login(self.user)
        locks.reset_mock()
        for name, change in (
            ("profile", lambda: self.client.post("/accounts/settings/", PROFILE)),
            ("capabilities", lambda: self.client.post("/accounts/settings/", CAPABILITIES)),
            ("notifications", lambda: self.client.post("/accounts/settings/", NOTIFICATIONS)),
            ("rule", lambda: initiative.promote_rule(self.user.id, {"action": "send_email", "room_id": 1})),
            ("rules off", lambda: initiative.clear_approved_rules(self.user.id)),
            ("learned", lambda: self._learn()),
            ("learned off", lambda: preference_mining.clear_learned_overrides(self.user.id)),
        ):
            with self.subTest(name):
                held.clear()
                locks.reset_mock()
                change()
                self.assertEqual(held, [True])

    def _learn(self):
        """What the nightly job writes."""
        now = timezone.now()
        preference_mining._relearn(self.user.id, {"1": {"send_email": "auto"}}, now - timedelta(days=30), now)

    def test_rules_and_learned_choices_still_come_and_go(self):
        initiative.promote_rule(self.user.id, {"action": "send_email", "room_id": 1})
        self.assertEqual([r["action"] for r in initiative.approved_rules(self.user.id)], ["send_email"])
        self._learn()
        self.assertEqual(preference_mining.get_learned_overrides(self.user.id), {"1": {"send_email": "auto"}})

        self.assertEqual((initiative.clear_approved_rules(self.user.id), initiative.clear_approved_rules(self.user.id)), (True, False))
        self.assertEqual([preference_mining.clear_learned_overrides(self.user.id) for _ in range(2)], [True, False])
        self.assertEqual(self._stored(), {})
        self.assertEqual((initiative.promote_rule(0, {"action": "x"}), initiative.clear_approved_rules(0)), ([], False))
