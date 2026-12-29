"""#220: a settings save changes its own part only, and WhatsApp gets a number that the person can fill in."""
import io
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.models import QuerySet
from django.db.models.signals import pre_save
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from PIL import Image
from twilio.base.exceptions import TwilioRestException

from notifications.models import Notification
from notifications.tasks import deliver_notification_whatsapp
from orchestration import initiative, preference_mining
from orchestration.shell.profile_store import profile, write_key
from orchestration.user_preferences import get_user_preferences
from users.auth_views import onboarding
from users.avatar_views import avatar_upload
from users.feature_views import settings as settings_page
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

    def test_a_new_picture_changes_the_picture_only(self):
        opened = User.objects.get(id=self.user.id)
        self.assertIsNotNone(opened.profile)
        write_key(profile(self.user.id), "elsewhere", {"on": False})
        sent = io.BytesIO()
        Image.new("RGB", (8, 8)).save(sent, "PNG")
        request = RequestFactory().post("/accounts/avatar/upload/", {
            "avatar": SimpleUploadedFile("me.png", sent.getvalue(), "image/png")})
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
            ("learned", lambda: preference_mining._write_learned(self.user.id, {"1": {"send_email": "auto"}})),
            ("learned off", lambda: preference_mining.clear_learned_overrides(self.user.id)),
        ):
            with self.subTest(name):
                held.clear()
                locks.reset_mock()
                change()
                self.assertEqual(held, [True])

    def test_rules_and_learned_choices_still_come_and_go(self):
        initiative.promote_rule(self.user.id, {"action": "send_email", "room_id": 1})
        self.assertEqual([r["action"] for r in initiative.approved_rules(self.user.id)], ["send_email"])
        preference_mining._write_learned(self.user.id, {"1": {"send_email": "auto"}})
        self.assertEqual(preference_mining.get_learned_overrides(self.user.id), {"1": {"send_email": "auto"}})

        self.assertEqual((initiative.clear_approved_rules(self.user.id), initiative.clear_approved_rules(self.user.id)), (True, False))
        self.assertEqual([preference_mining.clear_learned_overrides(self.user.id) for _ in range(2)], [True, False])
        self.assertEqual(self._stored(), {})
        self.assertEqual((initiative.promote_rule(0, {"action": "x"}), initiative.clear_approved_rules(0)), ([], False))


class WhatsAppNumberTests(TestCase):
    def setUp(self):
        self.user = _person()
        self.client.force_login(self.user)

    def _save(self, number, **ticks):
        answer = self.client.post(reverse("users:settings"), {"section": "notifications", "whatsapp_number": number, **ticks})
        self.assertRedirects(answer, "/accounts/settings/#notifications", fetch_redirect_response=False)
        page = self.client.get(reverse("users:settings")).content.decode()
        at = page.find('name="whatsapp_number"')
        field = page[page.rfind("<label", 0, at):page.find("</div>", at)]
        self.assertNotIn("field-error", self.client.get(reverse("users:settings")).content.decode())  # said once
        prefs = UserProfile.objects.get(user=self.user).notification_preferences
        return prefs.get("phone_number"), field, prefs

    def test_a_number_is_kept_in_one_form_and_shown_again(self):
        for typed in ("+254712345678", " +254 712-345 678 ", "+254 (712) 345.678", "+254 (0)712 345 678"):
            with self.subTest(typed):
                self.assertIsNone(self._save("")[0])
                self.assertEqual(self._save(typed)[0], "+254712345678")
        self.assertContains(self.client.get(reverse("users:settings")), 'value="+254712345678"')

    def test_a_number_that_cannot_work_is_refused_and_the_rest_is_saved(self):
        self._save("+254712345678")
        for typed in ("0712345678", "254712345678", "+0712345678", "+12345", "+2547123456789012", "whatsapp:+254712345678", "+25471234567x", "-"):
            with self.subTest(typed):
                number, said, prefs = self._save(typed, **{"notif__system.info__email": "on"})
                self.assertEqual(number, "+254712345678")
                self.assertIn("This number was not saved", said)
                self.assertIn(f'value="{typed}"', said)
                self.assertIn('aria-invalid="true" aria-describedby="whatsappNumber-error whatsappNumber-hint"', said)
                self.assertIs(prefs["notify_matrix"]["system.info"]["email"], True)
                self._save("+254712345678")

    def test_an_empty_field_takes_the_number_away(self):
        self._save("+254712345678")
        self.assertIsNone(self._save("")[0])

    def test_a_save_without_the_field_keeps_the_number(self):
        self._save("+254712345678")
        self.client.post(reverse("users:settings"), {"section": "notifications"})
        self.assertEqual(UserProfile.objects.get(user=self.user).notification_preferences.get("phone_number"), "+254712345678")

    def test_whatsapp_without_a_number_is_said(self):
        tick = {"notif__reminder.due__whatsapp": "on"}
        self.assertIn("WhatsApp is on below, but there is no number", self._save("", **tick)[1])
        self.assertNotIn("field-error", self._save("+254712345678", **tick)[1])
        self.assertNotIn("field-error", self._save("")[1])

        # A choice for payments is not on the page while they are off, so it is not talked about.
        UserProfile.objects.filter(user=self.user).update(notification_preferences={
            "whatsapp_opt_in": True, "notify_matrix": {"payment.deposit": {"in_app": True, "email": True, "whatsapp": True}}})
        self.assertNotIn("field-error", self._save("")[1])

    def test_a_notification_goes_to_the_number_and_the_model_never_sees_it(self):
        self._save("+254 712 345 678", **{"notif__reminder.due__whatsapp": "on"})
        note = Notification.objects.create(user=self.user, event_type="reminder.due", title="t")
        with patch("orchestration.connectors.whatsapp_connector.WhatsAppConnector.execute",
                   new=AsyncMock(return_value={"status": "sent"})) as sent:
            deliver_notification_whatsapp(note.id, self.user.id, "reminder.due", "")

        self.assertEqual(sent.await_args.args[0]["phone_number"], "+254712345678")
        self.assertNotIn("254712345678", str(get_user_preferences(self.user.id)))

    def test_a_number_twilio_refuses_is_not_in_the_logs(self):
        self._save("+254712345678", **{"notif__reminder.due__whatsapp": "on"})
        note = Notification.objects.create(user=self.user, event_type="reminder.due", title="t")
        refused = TwilioRestException(400, "/Messages", "The 'To' number whatsapp:+254712345678 is not valid", code=21211)
        client = MagicMock()
        client.messages.create.side_effect = refused
        with patch("orchestration.connectors.whatsapp_connector.WhatsAppConnector.__init__",
                   lambda connector: connector.__dict__.update(client=client, provider="twilio", from_number="whatsapp:+100")
                   ), self.assertLogs(level="INFO") as logs:
            deliver_notification_whatsapp(note.id, self.user.id, "reminder.due", "")

        said = "\n".join(logs.output)
        self.assertIn("21211", said)
        self.assertNotIn("254712345678", said)
