"""Guards for FE-2: vendored, pinned and self-hosted chat libraries."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.core.management import call_command
from django.templatetags.static import static
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils.html import escapejs
from whitenoise.storage import MissingFileError

from Backend.settings import build_content_security_policy
from chatbot.models import Chatroom, Member

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
ROOT = BACKEND.parent
VENDOR = BACKEND / "chatbot" / "static" / "vendor"
MANIFEST = VENDOR / "MANIFEST.json"
COMPRESSED_STORAGE = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

EXEMPT_EXTERNAL_HOSTS = {"fonts.googleapis.com", "assets.calendly.com"}
ALLOWED_CDN_URLS = (
    re.compile(r"^https://cdn\.jsdelivr\.net/npm/bootstrap@5\.3\.0/"),
    re.compile(r"^https://cdnjs\.cloudflare\.com/ajax/libs/font-awesome/6\.4\.0/"),
)
VENDORED_ASSETS = (
    "vendor/wavesurfer-7.12.12/wavesurfer.min.js",
    "vendor/highlight.js-11.9.0/atom-one-dark.min.css",
    "vendor/driver.js-1.0.1/driver.css",
    "vendor/marked-15.0.12/marked.min.js",
    "vendor/dompurify-3.4.17/purify.min.js",
    "vendor/highlight.js-11.9.0/highlight.min.js",
    "vendor/emoji-mart-5.6.0/browser.js",
    "vendor/driver.js-1.0.1/driver.js.iife.js",
)
EMOJI_DATA_FILE = "vendor/emoji-mart-data-1.2.1/native.json"


def _attr(tag, name):
    match = re.search(r'\b' + name + r'\s*=\s*["\']([^"\']*)["\']', tag, re.I)
    return match.group(1) if match else None


def _asset_urls(html):
    items = []
    for tag in re.findall(r"<script\b[^>]*>", html, re.I | re.S):
        src = _attr(tag, "src")
        if src:
            items.append(("script", src))
    for tag in re.findall(r"<link\b[^>]*>", html, re.I | re.S):
        rel = (_attr(tag, "rel") or "").lower()
        href = _attr(tag, "href")
        if href and "stylesheet" in rel:
            items.append(("stylesheet", href))
    return items


def _is_license(path):
    return path.name.lower().startswith(("license", "licence", "copying"))


def _manifest_entries():
    payload = json.loads(MANIFEST.read_text(encoding="utf-8"))
    return payload["files"]


def _names_exact_version(url):
    parsed = urlparse(url)
    path = parsed.path
    if parsed.hostname in {"cdn.jsdelivr.net", "unpkg.com"}:
        prefix = "/npm/" if parsed.hostname == "cdn.jsdelivr.net" else "/"
        if not path.startswith(prefix):
            return False
        rest = path[len(prefix):]
        return re.match(r"^(?:@[^/]+/)?[^/@]+@(\d+\.\d+\.\d+)(?:/|$)", rest) is not None
    if parsed.hostname == "cdnjs.cloudflare.com":
        return re.match(
            r"^/ajax/libs/[^/]+/(\d+\.\d+\.\d+)(?:/|$)", path,
        ) is not None
    return re.search(r"(?:^|[@/])(\d+\.\d+\.\d+)(?:/|$)", path) is not None


class VendorManifestTests(SimpleTestCase):
    def test_every_vendor_file_is_listed_with_a_matching_sha384(self):
        self.assertTrue(MANIFEST.is_file(), "vendor MANIFEST.json is missing")
        entries = {entry["name"]: entry for entry in _manifest_entries()}
        actual = {
            path.relative_to(VENDOR).as_posix()
            for path in VENDOR.rglob("*")
            if path.is_file() and path != MANIFEST and not _is_license(path)
        }
        self.assertEqual(sorted(entries), sorted(actual))
        for rel, entry in sorted(entries.items()):
            with self.subTest(file=rel):
                path = VENDOR / rel
                self.assertTrue(path.is_file(), f"manifest names missing file {rel}")
                digest = base64.b64encode(hashlib.sha384(path.read_bytes()).digest()).decode()
                self.assertEqual(entry["sha384"], digest, f"sha384 mismatch for {rel}")
                self.assertRegex(entry["version"], r"^\d+\.\d+\.\d+$")
                self.assertTrue(entry["package"])
                self.assertTrue(entry["source_url"].startswith("https://"))
                self.assertTrue(entry["license"])

    def test_every_vendored_library_folder_has_a_licence_text(self):
        self.assertTrue(MANIFEST.is_file(), "vendor MANIFEST.json is missing")
        expected_licenses = {}
        for entry in _manifest_entries():
            folder = Path(entry["name"]).parent.as_posix()
            expected_licenses.setdefault(folder, entry["license"])
        self.assertTrue(expected_licenses)
        for folder, license_name in sorted(expected_licenses.items()):
            with self.subTest(folder=folder):
                licence_files = sorted(
                    path for path in (VENDOR / folder).iterdir()
                    if path.is_file() and _is_license(path)
                )
                self.assertEqual(len(licence_files), 1)
                text = licence_files[0].read_text(encoding="utf-8")
                token = license_name.split("-", 1)[0]
                self.assertRegex(text, rf"\b{re.escape(token)}\b")


class OutsideAssetVersionTests(SimpleTestCase):
    def test_every_outside_script_and_stylesheet_names_an_exact_version(self):
        offenders = []
        for template in sorted(BACKEND.glob("**/templates/**/*.html")):
            text = re.sub(r"<!--.*?-->", "", template.read_text(encoding="utf-8"), flags=re.S)
            for kind, url in _asset_urls(text):
                if not url.startswith(("http://", "https://")):
                    continue
                host = urlparse(url).hostname
                if host in EXEMPT_EXTERNAL_HOSTS:
                    continue
                if not _names_exact_version(url):
                    offenders.append(f"{template.relative_to(BACKEND)} {kind} {url}")
        self.assertEqual(offenders, [], f"outside assets without an exact version: {offenders}")


class LocalAssetIntegrityTests(SimpleTestCase):
    def test_no_local_asset_carries_an_integrity_hash(self):
        # The hashed static build rewrites source-map lines, so a hash of the
        # source file makes the browser block the served one.
        offenders = [
            f"{template.relative_to(BACKEND).as_posix()} {tag}"
            for template in sorted(BACKEND.glob("**/templates/**/*.html"))
            for tag in re.findall(
                r"<(?:script|link)\b[^>]*>", template.read_text(encoding="utf-8"), re.I | re.S,
            )
            if "{% static" in tag and re.search(r"\bintegrity\s*=", tag, re.I)
        ]
        self.assertEqual(offenders, [])


class ChatPageTestCase(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(
            username="vendor-user", email="example@example.com",
            password="fake-password",  # nosec B106 - test fixture, not a real credential
        )
        member = Member.objects.create(User=user)
        self.room = Chatroom.objects.create()
        self.room.participants.add(member)
        self.client.force_login(user)
        self.response = self.client.get(reverse("chatbot:bot-home", args=[self.room.id]))
        self.assertEqual(self.response.status_code, 200)

    def html(self):
        return self.response.content.decode("utf-8")


class RenderedChatAssetsTests(ChatPageTestCase):
    def test_chat_page_loads_vendored_assets_and_no_forbidden_cdn_hosts(self):
        html = self.html()
        for rel in VENDORED_ASSETS:
            with self.subTest(asset=rel):
                self.assertIn(static(rel), html)
        offenders = []
        for kind, url in _asset_urls(html):
            if not url.startswith(("http://", "https://")):
                continue
            host = urlparse(url).hostname
            if host == "unpkg.com":
                offenders.append(f"{kind} {url}")
            elif host in {"cdn.jsdelivr.net", "cdnjs.cloudflare.com"}:
                if not any(pattern.search(url) for pattern in ALLOWED_CDN_URLS):
                    offenders.append(f"{kind} {url}")
        self.assertEqual(offenders, [], f"chat page still loads outside assets: {offenders}")

    def test_chat_page_gives_the_emoji_picker_a_static_data_url(self):
        template = (BACKEND / "chatbot" / "templates" / "chatbot" / "chatbase.html").read_text(
            encoding="utf-8",
        )
        self.assertRegex(
            template,
            r"{%\s*static\s+'vendor/emoji-mart-data-1\.2\.1/native\.json'\s+as\s+kazi_emoji_data_url\s*%}",
        )
        html = self.html()
        expected_url = static(EMOJI_DATA_FILE)
        expected_assignment = (
            f'window.KAZI_EMOJI_DATA_URL = "{escapejs(expected_url)}"'
        )
        self.assertIn(expected_assignment, html)
        relative = expected_url[len(settings.STATIC_URL):]
        found = finders.find(relative)
        self.assertIsNotNone(found, f"static finders cannot find {relative}")
        self.assertTrue(Path(found).is_file())
        main_js = (BACKEND / "chatbot" / "static" / "js" / "main.js").read_text(
            encoding="utf-8",
        )
        picker_options = re.search(r"const pickerOptions = \{(.*?)\n    \};", main_js, re.S)
        self.assertIsNotNone(picker_options)
        self.assertRegex(
            picker_options.group(1),
            r"\bdata\s*:\s*function\s*\(\)\s*\{\s*return fetch\(window\.KAZI_EMOJI_DATA_URL\)"
            r"\.then\(function \(response\) \{ return response\.json\(\); \}\);\s*\},",
        )
        self.assertIn("new EmojiMart.Picker(pickerOptions)", main_js)


class VendoredCSPTests(SimpleTestCase):
    def test_csp_has_no_emoji_mart_source(self):
        policy = build_content_security_policy(
            "/uploads/", ["https://app.example.test"], ["app.example.test"],
        )
        offenders = [
            f"{directive} {source}"
            for directive, sources in policy.items()
            for source in sources
            if "@emoji-mart" in source
        ]
        self.assertEqual(offenders, [])


class CollectStaticTests(SimpleTestCase):
    def test_collectstatic_succeeds_with_compressed_manifest_storage(self):
        map_path = VENDOR / "emoji-mart-5.6.0" / "browser.js.map"
        self.assertTrue(map_path.is_file(), f"source map is not vendored: {map_path}")
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(
                STATIC_ROOT=tmp,
                STORAGES=COMPRESSED_STORAGE,
            ):
                try:
                    call_command("collectstatic", interactive=False, verbosity=0, clear=True)
                except Exception as exc:  # pragma: no cover - the failure path is the assertion
                    self.fail(f"collectstatic failed with CompressedManifestStaticFilesStorage: {exc}")
            manifest_path = Path(tmp) / "staticfiles.json"
            self.assertTrue(manifest_path.is_file())

    def test_collectstatic_fails_when_a_referenced_source_map_is_missing(self):
        self.assertTrue(VENDOR.is_dir(), "vendor directory is missing")
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "static"
            shutil.copytree(VENDOR, source / "vendor")
            (source / "vendor" / "emoji-mart-5.6.0" / "browser.js.map").unlink()
            output = Path(tmp) / "collected"
            with override_settings(
                STATIC_ROOT=str(output),
                STATICFILES_DIRS=[str(source)],
                STATICFILES_FINDERS=["django.contrib.staticfiles.finders.FileSystemFinder"],
                STORAGES=COMPRESSED_STORAGE,
            ):
                with self.assertRaises(MissingFileError):
                    call_command("collectstatic", interactive=False, verbosity=0, clear=True)
            self.assertFalse((output / "staticfiles.json").exists())
