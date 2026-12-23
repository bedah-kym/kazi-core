"""The pages outside the app shell: sign in (also where signing out ends), sign up, setup and chat export."""
from __future__ import annotations

import re

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from chatbot.models import Chatroom, Member

from .models import PlatformInvite, Workspace

User = get_user_model()


def _form_fields(html: str) -> dict[str, list[str]]:
    """Each named field of the page's form, with the values a person can choose or would send."""
    form = re.search(r"<form.*?</form>", html, re.S).group(0)
    fields: dict[str, list[str]] = {}
    for tag in re.findall(r"<(?:input|select|textarea)\b[^>]*>", form):
        if name := re.search(r'\bname="([^"]+)"', tag):
            value = re.search(r'\bvalue="([^"]*)"', tag)
            fields.setdefault(name.group(1), []).append(value.group(1) if value else "")
    return fields


class EntryPageTests(TestCase):
    def setUp(self):
        cache.clear()  # sign in counts wrong passwords there
        self.addCleanup(cache.clear)
        self.password = "Str0ng!Pass99"  # nosec B105 — test fixture — fake credential
        self.user = User.objects.create_user("entry-user", "entry@example.com", self.password)

    def _sign_in(self, username, password):
        return self.client.post(reverse("users:login"), {"username": username, "password": password})

    def _invite(self):
        return PlatformInvite.objects.create(invited_by=self.user, email="new@example.com", invite_depth=1)

    def _export_page(self, **query):
        room = Chatroom.objects.create()
        for account in (self.user, User.objects.create_user("amina", "amina@example.com", self.password)):
            room.participants.add(Member.objects.get_or_create(User=account)[0])
        return self.client.get(reverse("chatbot:export-chat", args=[room.id]), query)

    def test_every_entry_page_follows_the_theme_without_bootstrap(self):
        pages = {
            "sign in": self.client.get(reverse("users:login")),
            "sign up": self.client.get(reverse("users:register"), {"invite": self._invite().token}),
        }
        self.client.force_login(self.user)
        pages["setup"] = self.client.get(reverse("users:onboarding"))
        pages["export"] = self._export_page()
        self.assertRedirects(self.client.post(reverse("users:logout")), reverse("users:login"))
        for name, response in pages.items():
            with self.subTest(name):
                self.assertEqual(response.status_code, 200)
                links = re.findall(r'<link href="[^"]*/(?:css/)?([\w.-]+\.css)" rel="stylesheet">', response.content.decode())
                self.assertEqual((links[0].split(".")[0], links[-1].split(".")[0]), ("tokens", "page"))
                self.assertContains(response, 'id="darkModeToggle"', count=1)
                self.assertNotContains(response, "bootstrap")
                self.assertNotContains(response, "<style")
                self.assertNotContains(response, 'href="#"')
                self.assertEqual(len(_form_fields(response.content.decode())["csrfmiddlewaretoken"]), 1)

    @override_settings(AXES_ENABLED=False)
    def test_a_wrong_password_says_so_and_keeps_the_username(self):
        response = self._sign_in("entry-user", "not-it")
        self.assertContains(response, 'class="notice is-error" role="alert"', count=1)
        self.assertContains(response, "Please enter a correct username and password")
        self.assertEqual(_form_fields(response.content.decode())["username"], ["entry-user"])
        self.assertNotContains(response, "not-it")
        self.assertContains(self._sign_in("  ", "not-it"), "Username: This field is required")

    @override_settings(AXES_ENABLED=False)
    def test_a_typed_username_is_shown_as_text(self):
        response = self._sign_in('"><b>x', "not-it")
        self.assertEqual(_form_fields(response.content.decode())["username"], ["&quot;&gt;&lt;b&gt;x"])
        self.assertNotContains(response, "<b>x")

    @override_settings(AXES_ENABLED=False)
    def test_a_short_username_can_sign_in(self):
        """Sign up accepts it, so sign in must too."""
        User.objects.create_user("ab", "ab@example.com", self.password)
        self.assertEqual(self._sign_in("ab", self.password).status_code, 302)

    def test_sign_in_links_to_each_social_provider(self):
        html = self.client.get(reverse("users:login")).content.decode()
        links = [re.search(r'href="([^"?]*)', tag).group(1) for tag in re.findall(r'<a [^>]*class="btn">', html)]
        self.assertEqual(links, [reverse(f"{name}_login") for name in ("google", "github", "linkedin_oauth2", "twitter")])

    def test_a_refused_sign_up_keeps_what_was_typed_but_no_password(self):
        invite = self._invite()
        response = self.client.post(reverse("users:register"), {
            "invite_token": invite.token, "full_name": 'Amina "A" Otieno', "email": "new@example.com",
            "username": "amina-new", "password1": self.password, "password2": "another-one",
        })
        self.assertContains(response, "Passwords do not match")
        fields = _form_fields(response.content.decode())
        self.assertEqual(fields["full_name"], ["Amina &quot;A&quot; Otieno"])
        self.assertEqual((fields["email"], fields["username"]), (["new@example.com"], ["amina-new"]))
        self.assertEqual((fields["password1"], fields["password2"], fields["invite_token"]), ([""], [""], [invite.token]))
        self.assertNotContains(response, self.password)

    def test_setup_offers_every_choice_as_a_real_field_and_saves_it(self):
        self.client.force_login(self.user)
        url = reverse("users:onboarding")
        answers = [
            {"account_type": "team"},
            {"first_name": "Entry", "last_name": "User", "role": "Founder", "industry": "Design", "avatar": ""},
            {"workspace_name": "Entry works"},
            {"plan": "pro"},
            {},
        ]
        offered = {"account_type": ["personal", "team", "business"], "plan": ["free", "pro"]}
        for step, answer in enumerate(answers, 1):
            page = self.client.get(url, {"step": step})
            html = page.content.decode()
            fields = _form_fields(html)
            fields.pop("csrfmiddlewaretoken")
            self.assertEqual(set(fields), set(answer), f"step {step}")
            for name in set(offered) & set(fields):
                self.assertEqual(fields[name], offered[name])
                self.assertEqual(re.findall(r'value="(\w+)" checked', html), offered[name][:1], "the default is the first, never a paid plan")
            self.assertIn('enctype="multipart/form-data"', html)  # without it a photo is dropped in silence
            self.assertEqual("js/setup" in html, step == 2)
            for field_id in re.findall(r'<(?:input|select)\b[^>]*\bid="([^"]+)"', html):
                self.assertIn(f'for="{field_id}"', html, f"step {step}: {field_id} has no label")
            self.assertEqual(re.findall(r'<li class="([\w-]*)"', html)[:5], ["is-done"] * (step - 1) + ["is-now"] + [""] * (5 - step))
            self.assertNotContains(page, "ui-avatars")
            done = self.client.post(f"{url}?step={step}", {k: v for k, v in answer.items() if k != "avatar"})
            self.assertEqual(done.status_code, 302)
        self.assertEqual(done.url, reverse("users:dashboard"))
        workspace = Workspace.objects.get(owner=self.user)
        self.assertEqual((workspace.name, workspace.account_type, workspace.plan, workspace.onboarding_completed),
                         ("Entry works", "team", "pro", True))
        person = User.objects.select_related("profile").get(pk=self.user.pk)
        self.assertEqual((person.first_name, person.last_name, person.profile.role, person.profile.industry),
                         ("Entry", "User", "Founder", "Design"))

    def test_the_photo_starts_as_the_first_letter_of_the_name(self):
        self.client.force_login(self.user)
        url = reverse("users:onboarding")
        self.assertContains(self.client.get(url, {"step": 2}), 'data-initial="E"')
        User.objects.filter(pk=self.user.pk).update(first_name="amina")
        self.assertContains(self.client.get(url, {"step": 2}), 'data-initial="A"')

    def test_export_names_the_chat_and_keeps_the_chosen_dates(self):
        self.client.force_login(self.user)
        response = self._export_page(range="custom", start_date="2026-12-01", end_date="2026-12-02")
        self.assertContains(response, "<strong>amina</strong>")
        self.assertNotContains(response, "Room ID")
        self.assertContains(response, 'value="custom" checked')
        fields = _form_fields(response.content.decode())
        self.assertEqual((fields["start_date"], fields["end_date"]), (["2026-12-01"], ["2026-12-02"]))
        refused = self.client.post(response.request["PATH_INFO"], {"range": "custom", "start_date": "2026-12-03", "end_date": "2026-12-02"})
        self.assertContains(refused, "End date must be on or after the start date.")
        self.assertEqual(_form_fields(refused.content.decode())["start_date"], ["2026-12-03"])
