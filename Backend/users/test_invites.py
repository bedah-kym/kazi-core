"""#381: inviting someone works with a mail server, without one, and when the server fails."""
from __future__ import annotations

import json
import smtplib
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from chatbot.test_today_page_v2 import _require_node
from tests.turn_store_node import run_node
from users.models import PlatformInvite, TrialApplication, Workspace

SMTP = "django.core.mail.backends.smtp.EmailBackend"
GUEST = "guest@example.com"
# What a fresh install has: Django's own default backend and no host.
no_mail_server = override_settings(EMAIL_BACKEND=SMTP, EMAIL_HOST="")


class PlatformInviteTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_user(
            username="inviter", password="pw", email="inviter@example.com",  # nosec B106 — fake test credential
        )
        self.admin.profile.invite_depth = 0
        self.admin.profile.save()
        Workspace.objects.create(user=self.admin, onboarding_completed=True)
        self.client.force_login(self.admin)

    def _invite(self, email=GUEST):
        return self.client.post(reverse("users:send_platform_invite"), {"email": email})

    @no_mail_server
    def test_without_a_mail_server_the_invite_is_kept_and_its_link_works(self):
        with patch("users.views.send_mail") as send:
            response = self._invite()
        send.assert_not_called()
        self.assertEqual(response.status_code, 200)
        data, invite = response.json(), PlatformInvite.objects.get(email=GUEST)
        self.assertEqual((data["emailed"], data["remaining"]), (False, 2))
        self.assertEqual(data["link"], f"http://testserver/accounts/register/?invite={invite.token}")
        self.client.logout()
        self.assertContains(self.client.get(data["link"]), invite.token)

    @no_mail_server
    def test_the_link_can_be_copied_again_from_settings_until_the_invite_is_used(self):
        link = self._invite().json()["link"]
        settings_page = reverse("users:settings")
        page = self.client.get(settings_page)
        self.assertContains(page, f'data-copy-link="{link}"')
        self.assertContains(page, 'id="invitesLeft"')  # page-settings.js keeps this count up to date
        PlatformInvite.objects.update(status="activated")
        self.assertNotContains(self.client.get(settings_page), "data-copy-link")

    @no_mail_server
    def test_an_expired_invite_frees_its_place_and_its_link_is_gone(self):
        self._invite()
        PlatformInvite.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        page = self.client.get(reverse("users:settings"))
        self.assertNotContains(page, "data-copy-link")
        self.assertEqual(page.context["invites_remaining"], 3)
        again = self._invite()
        self.assertEqual((again.status_code, again.json()["remaining"]), (200, 2))
        self.assertEqual(self._invite().status_code, 400)  # the new one is still good

    @override_settings(EMAIL_BACKEND=SMTP, EMAIL_HOST="mail.example.com")
    def test_a_mail_server_that_fails_is_a_502_that_says_so_and_saves_nothing(self):
        refused = smtplib.SMTPRecipientsRefused({GUEST: (550, b"no such user")})
        with patch("users.views.send_mail", side_effect=refused), self.assertLogs("users.views", "ERROR") as logs:
            response = self._invite()
        self.assertEqual(response.status_code, 502)
        self.assertIn("mail server did not accept the invite, so it was not saved", response.json()["error"])
        self.assertFalse(PlatformInvite.objects.exists())
        self.assertIn("SMTPRecipientsRefused", "\n".join(logs.output))
        self.assertNotIn(GUEST, "\n".join(logs.output))

    def test_with_a_mail_server_the_invite_is_emailed_and_no_link_is_shown(self):
        response = self._invite()  # the test runner's backend stands for a working server
        data, invite = response.json(), PlatformInvite.objects.get(email=GUEST)
        self.assertEqual((response.status_code, data["emailed"], data["link"]), (200, True, None))
        self.assertEqual(mail.outbox[0].to, [GUEST])
        self.assertIn(invite.token, mail.outbox[0].body)

    @no_mail_server
    def test_a_trial_invite_says_email_is_not_set_up_instead_of_failing(self):
        self.admin.is_superuser = True
        self.admin.save()
        application = TrialApplication.objects.create(name="Guest", email=GUEST)
        with patch("users.views.send_mail") as send:
            response = self.client.post(reverse("users:send_trial_invite", args=[application.pk]), follow=True)
        send.assert_not_called()
        said = [str(message) for message in response.context["messages"]]
        self.assertIn("Email is not set up on this install. Copy the link and send it yourself.", said)
        self.assertTrue(any(message.startswith("Invite link: http") for message in said), said)


PAGE = r"""
const fs = require('fs'), vm = require('vm');
const [file, answer, clipboard] = process.argv.slice(1);
const node = () => ({ classList: { add() {}, remove() {} }, dataset: { inviteUrl: '/invite/' }, children: [],
    setAttribute() {}, append(...items) { this.children.push(...items); } });
const ids = { sendInviteBtn: node(), inviteEmail: node(), inviteAlert: node(), invitesLeft: node() }, on = {}, copied = [], asked = [];
let area = null;
let reloads = 0;
ids.inviteEmail.value = 'guest@example.com';
ids.sendInviteBtn.addEventListener = (name, fn) => { ids.sendInviteBtn[name] = fn; };
const window = { location: { hash: '', reload: () => { reloads += 1; } }, addEventListener() {},
    prompt: (text, link) => asked.push(link) };
vm.runInNewContext(fs.readFileSync(file, 'utf8'), {
    window, navigator: clipboard === 'yes'
        ? { clipboard: { writeText: (text) => { copied.push(text); return Promise.resolve(); } } } : {},
    setTimeout: (fn) => fn(), encodeURIComponent,
    fetch: () => Promise.resolve({ json: () => Promise.resolve(JSON.parse(answer)) }),
    document: { readyState: 'complete', getElementById: (id) => ids[id], querySelectorAll: () => [],
        body: { appendChild(item) { area = item; } },
        execCommand: () => { if (clipboard === 'refused') return false; copied.push(area.value); return true; },
        createElement: () => ({ ...node(), select() {}, remove() {} }), addEventListener: (name, fn) => { on[name] = fn; } },
});
(async () => {
    ids.sendInviteBtn.click();
    await new Promise((r) => setImmediate(r));
    const [field, button] = ids.inviteAlert.children;
    if (button) { on.click({ target: { closest: () => button } }); await new Promise((r) => setImmediate(r)); }
    console.log(JSON.stringify({ text: ids.inviteAlert.textContent, reloads, shown: field ? field.value : null,
        copied, asked, button: button ? button.textContent : null, left: ids.invitesLeft.textContent, closed: ids.sendInviteBtn.disabled }));
})();
"""


class SettingsPageScriptTests(SimpleTestCase):
    def _send(self, answer, clipboard="yes"):
        script = Path(settings.BASE_DIR) / "chatbot" / "static" / "js" / "page-settings.js"
        proc = run_node([_require_node(), "-e", PAGE, str(script), json.dumps(answer), clipboard], "", 30)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        return json.loads(proc.stdout)

    def test_an_invite_that_was_not_emailed_shows_its_link_and_copies_it(self):
        page = self._send({"ok": True, "remaining": 2, "link": "http://kazi/r?invite=t"})
        self.assertIn("nothing was sent", page["text"])
        self.assertEqual((page["shown"], page["copied"], page["button"], page["reloads"]),
                         ("http://kazi/r?invite=t", ["http://kazi/r?invite=t"], "Copied", 0))

    def test_a_kept_invite_counts_down_and_the_last_one_closes_the_form(self):
        """The page does not reload over the link, so it has to bring these up to date itself."""
        for remaining, closed in ((1, False), (0, True)):
            with self.subTest(remaining):
                page = self._send({"ok": True, "remaining": remaining, "link": "http://kazi/r?invite=t"})
                self.assertEqual((page.get("left"), page["closed"]), (f"{remaining} of 3 invites remaining", closed))

    def test_the_link_can_be_copied_on_a_plain_http_page(self):
        """Browsers give the clipboard only to https pages, and many installs start on plain http."""
        link = "http://kazi/r?invite=t"
        page = self._send({"ok": True, "remaining": 2, "link": link}, clipboard="missing")
        self.assertEqual((page["copied"], page["button"], page["asked"]), ([link], "Copied", []))
        page = self._send({"ok": True, "remaining": 2, "link": link}, clipboard="refused")
        self.assertEqual((page["copied"], page["button"], page["asked"]), ([], "Copy link", [link]))

    def test_an_emailed_invite_says_sent_and_refreshes_the_list(self):
        page = self._send({"ok": True, "remaining": 2, "link": None})
        self.assertEqual((page["text"], page["shown"], page["reloads"]),
                         ("Invite sent to guest@example.com! 2 remaining.", None, 1))
