"""#365: a login lasts an hour from the last thing the person did, and nothing else renews it."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.test import Client, RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from chatbot.models import Chatroom
from chatbot.test_today_page_v2 import _require_node
from tests.turn_store_node import run_node
from users.views import active

BACKEND = Path(settings.BASE_DIR)
SCRIPT = BACKEND / "chatbot" / "static" / "js" / "activity.js"
ACTIVE = "/accounts/active/"


class LoginRenewalTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = get_user_model().objects.create_user(
            username="busy", password="pw",  # nosec B106 — fake test credential
        )
        self.client.force_login(self.user)
        self.key = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        # A login's first request stores a flag in the session, and that save alone renews it.
        self.client.get(reverse("users:dashboard"))

    def _minutes_left(self, minutes):
        Session.objects.filter(session_key=self.key).update(expire_date=timezone.now() + timedelta(minutes=minutes))

    def _left(self):
        """Whole minutes this login has left."""
        return round((Session.objects.get(session_key=self.key).expire_date - timezone.now()).total_seconds() / 60)

    def test_doing_something_gives_the_login_a_full_hour_again(self):
        self._minutes_left(5)
        self.assertEqual(self.client.post(ACTIVE).status_code, 204)
        self.assertEqual(self._left(), 60)

    def test_what_a_page_does_by_itself_renews_nothing(self):
        room = Chatroom.objects.get(participants__User=self.user)
        self._minutes_left(5)
        for url in ("/notifications/api/counts/", reverse("users:dashboard_overview"), "/notifications/api/?per_page=20",
                    reverse("chatbot:room-context", args=[room.id])):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertEqual(self.client.post(reverse("chatbot:mark-room-read", args=[room.id])).status_code, 200)
        self.assertEqual(self._left(), 5)

    def test_a_login_that_ended_cannot_be_renewed(self):
        def expire(client):
            Session.objects.update(expire_date=timezone.now() - timedelta(seconds=1))

        def change_password(client):
            self.user.set_password("another")  # nosec B106 — fake test credential
            self.user.save()

        def switch_off(client):
            get_user_model().objects.update(is_active=False)

        def sign_out(client):
            client.post(reverse("users:logout"))

        for end in (expire, sign_out, change_password, switch_off):
            with self.subTest(end.__name__):
                client = Client()
                self.user.refresh_from_db()
                client.force_login(self.user)
                key = client.cookies[settings.SESSION_COOKIE_NAME].value
                Session.objects.filter(session_key=key).update(expire_date=timezone.now() + timedelta(minutes=5))
                end(client)
                client.cookies[settings.SESSION_COOKIE_NAME] = key  # an old tab still sends it
                self.assertEqual(client.post(ACTIVE).status_code, 403)
                latest = Session.objects.filter(session_key=key).values_list("expire_date", flat=True).first()
                self.assertTrue(latest is None or latest < timezone.now() + timedelta(minutes=6))
                self.assertEqual(client.get(reverse("users:dashboard")).status_code, 302)

    def test_a_sign_out_or_a_change_during_the_renewal_is_kept(self):
        def renew(meanwhile):
            request = RequestFactory().post(ACTIVE)
            request.session = SessionStore(self.key)
            request.session.get("anything")  # loaded, as the middleware has done by now
            request.user = self.user
            meanwhile()
            return active(request).status_code

        def store():
            other = SessionStore(self.key)
            other["gmail_oauth_state"] = "kept"
            other.save()

        self.assertEqual(renew(store), 204)
        self.assertEqual(SessionStore(self.key).get("gmail_oauth_state"), "kept")
        self.assertEqual(renew(lambda: self.client.post(reverse("users:logout"))), 403)
        self.assertFalse(Session.objects.filter(session_key=self.key).exists())

    def test_a_login_that_runs_out_during_the_renewal_stays_ended(self):
        request = RequestFactory().post(ACTIVE)
        request.session, request.user = SessionStore(self.key), self.user
        request.session.get("anything")  # loaded while the login was still alive
        self._minutes_left(-1)
        self.assertEqual(active(request).status_code, 403)
        self.assertEqual(self._left(), -1)

    def test_another_site_cannot_renew_it(self):
        strict = Client(enforce_csrf_checks=True)
        strict.cookies[settings.SESSION_COOKIE_NAME] = self.key
        self._minutes_left(5)
        self.assertEqual(strict.post(ACTIVE).status_code, 403)
        self.assertEqual(self.client.get(ACTIVE).status_code, 405)
        self.assertEqual(self._left(), 5)

    def test_the_cookie_does_not_end_before_the_login(self):
        """The server's hour is renewed, not the cookie, so the cookie may carry no age of its own."""
        response = Client().post(reverse("users:login"), {"username": "busy", "password": "pw"})  # nosec B105 - fake test credential
        cookie = response.cookies[settings.SESSION_COOKIE_NAME]
        self.assertEqual((cookie["max-age"], cookie["expires"]), ("", ""))


PAGE = r"""
const fs = require('fs'), vm = require('vm');
const [file, answer, steps] = process.argv.slice(1);
const MIN = 60000, out = [], on = {};
let now = 1e12, calls = [];
vm.runInNewContext(fs.readFileSync(file, 'utf8'), {
    Date: { now: () => now }, document: { cookie: 'a=1; csrftoken=tok' },
    window: { addEventListener: (name, fn) => { on[name] = fn; } },
    fetch: (url, o) => { calls.push([url, o.method, o.headers['X-CSRFToken']]); return answer === 'down' ? Promise.reject(new Error()) : Promise.resolve({ ok: answer === 'ok' }); },
});
const step = async (minutes, name) => { now += minutes * MIN; if (name) on[name](); await new Promise((r) => setImmediate(r)); out.push(calls.length); };
(async () => {
    for (const [minutes, name] of JSON.parse(steps)) await step(minutes, name);
    console.log(JSON.stringify({ events: Object.keys(on).sort(), first: calls[0], out }));
})();
"""


# (minutes later, what the person does)
AN_HOUR = [[0, None], [0.4, "keydown"], [0.2, "keydown"], [6, None], [0, "keydown"], [0, "wheel"],
           [6, "pointerdown"], [6, "wheel"]]
# Full pages that are not part of using the app; the rest must report activity.
# reference.html shows the shared parts to developers, and is not there in production (#562).
# base_page.html is the frame of the sign-in pages (#501); the set-up page uses it too, and is looked at by name.
PUBLIC_PAGES = {
    "base_page.html", "chat_export.html", "how-it-works.html", "landing.html", "login.html", "logout.html", "playbooks.html",
    "pricing.html", "reference.html", "register.html", "trial_apply.html", "trust.html", "updates.html", "why-kazi.html",
    "workflows-library.html",
}


class ActivityScriptTests(SimpleTestCase):
    def _page(self, answer, steps=AN_HOUR):
        proc = run_node([_require_node(), "-e", PAGE, str(SCRIPT), answer, json.dumps(steps)], "", 30)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        return json.loads(proc.stdout)

    def test_opening_a_page_counts_then_one_call_in_five_minutes_and_only_when_someone_acts(self):
        page = self._page("ok")
        self.assertEqual(page["first"], [reverse("users:active"), "POST", "tok"])
        self.assertEqual(page["events"], ["keydown", "pointerdown", "wheel"])
        self.assertEqual(page["out"], [1, 1, 1, 1, 2, 2, 3, 4])

    def test_a_call_that_failed_is_tried_again_at_the_next_action_after_half_a_minute(self):
        for answer in ("down", "refused"):
            with self.subTest(answer):
                self.assertEqual(self._page(answer)["out"], [1, 1, 2, 2, 3, 3, 4, 5])

    def test_a_clock_set_back_does_not_silence_the_page(self):
        steps = [[0, None], [-120, "keydown"], [1, "keydown"], [5, "keydown"]]
        self.assertEqual(self._page("ok", steps)["out"], [1, 2, 2, 3])

    def test_every_signed_in_page_loads_it(self):
        pages = {}
        for path in BACKEND.glob("*/templates/**/*.html"):
            source = path.read_text(encoding="utf-8")
            if ("<html" in source or path.name == "onboarding.html") and path.name not in PUBLIC_PAGES:
                pages[path.name] = "js/activity.js" in source
        self.assertEqual(pages, {
            "chatbase.html": True, "base_app.html": True, "onboarding.html": True, "trial_applications_admin.html": True,
        })
