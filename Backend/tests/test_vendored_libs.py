"""Guards for FE-2: vendored, pinned and self-hosted chat libraries."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import tempfile
import unittest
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
from tests.turn_store_node import run_node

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

EXEMPT_EXTERNAL_HOSTS = {"assets.calendly.com"}
VENDORED_ASSETS = (
    "vendor/bootstrap-5.3.0/bootstrap.min.css",
    "vendor/fontawesome-6.4.0/css/all.min.css",
    "vendor/wavesurfer-7.12.12/wavesurfer.min.js",
    "vendor/highlight.js-11.9.0/atom-one-dark.min.css",
    "vendor/driver.js-1.0.1/driver.css",
    "vendor/marked-15.0.12/marked.min.js",
    "vendor/dompurify-3.5.1/purify.min.js",
    "vendor/highlight.js-11.9.0/highlight.min.js",
    "vendor/emoji-mart-5.6.0/browser.js",
    "vendor/driver.js-1.0.1/driver.js.iife.js",
)
EMOJI_DATA_FILE = "vendor/emoji-mart-data-1.2.1/native.json"
MAIN_JS = BACKEND / "chatbot" / "static" / "js" / "main.js"
THEME_JS = BACKEND / "chatbot" / "static" / "js" / "theme.js"
LICENSE_BASENAMES = {"license", "licence", "copying"}
LICENSE_SUFFIXES = ("", ".md", ".txt")
PICKER_OPTIONS_NODE_RUNNER = r"""
const fs = require('fs');
const vm = require('vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const source = fs.readFileSync(input.main_js, 'utf8');
const themeSource = fs.readFileSync(input.theme_js, 'utf8');
const out = {fetches: []};
function makeElement() {
    const el = {
        style: {},
        dataset: {},
        classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
        childNodes: [],
        firstChild: null,
        textContent: '',
        innerHTML: '',
        value: '',
        className: '',
        appendChild(child) {
            this.childNodes.push(child);
            if (!this.firstChild) this.firstChild = child;
            return child;
        },
        insertBefore(child) {
            this.childNodes.unshift(child);
            this.firstChild = child;
            return child;
        },
        removeChild(child) {
            const i = this.childNodes.indexOf(child);
            if (i >= 0) this.childNodes.splice(i, 1);
            return child;
        },
        remove() {},
        addEventListener() {},
        removeEventListener() {},
        setAttribute() {},
        getAttribute() { return null; },
        querySelector() { return makeElement(); },
        querySelectorAll() { return []; },
        getContext() { return {}; },
        getBoundingClientRect() {
            return {top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0};
        },
        focus() {},
        click() {},
        scrollIntoView() {},
        insertAdjacentHTML() {},
        contains() { return false; },
    };
    return el;
}
const listeners = {};
const documentStub = {
    addEventListener(type, fn) {
        (listeners[type] = listeners[type] || []).push(fn);
    },
    removeEventListener() {},
    querySelector() { return makeElement(); },
    querySelectorAll() { return []; },
    getElementById() { return makeElement(); },
    createElement() { return makeElement(); },
    createTextNode(text) { return {nodeType: 3, textContent: String(text)}; },
    createDocumentFragment() { return makeElement(); },
    body: makeElement(),
    documentElement: makeElement(),
    cookie: '',
    readyState: 'complete',
};
const rootAttrs = {};
documentStub.documentElement.setAttribute = (key, value) => { rootAttrs[key] = value; };
documentStub.documentElement.getAttribute = (key) => rootAttrs[key] || null;
const storage = {'kazi-theme': 'dark'};
let capturedOptions = null;
const sandbox = {
    console: {log() {}, warn() {}, error() {}, debug() {}, info() {}},
    document: documentStub,
    localStorage: {
        getItem(key) {
            return Object.prototype.hasOwnProperty.call(storage, key) ? storage[key] : null;
        },
        setItem(key, value) { storage[key] = String(value); },
        removeItem(key) { delete storage[key]; },
    },
    EmojiMart: {
        Picker: function (options) {
            capturedOptions = options;
            this.style = {};
        },
    },
    fetch: function (url) {
        out.fetches.push(url);
        return Promise.resolve({
            json: function () { return Promise.resolve(input.payload); },
        });
    },
    setTimeout: function () { return 1; },
    clearTimeout: function () {},
    requestAnimationFrame: function () { return 1; },
    cancelAnimationFrame: function () {},
    WebSocket: {OPEN: 1, CLOSED: 3, CONNECTING: 0, CLOSING: 2},
    Node: {TEXT_NODE: 3, ELEMENT_NODE: 1},
    URL: URL,
    FormData: function () {},
    File: function () {},
    Blob: function () {},
    location: {href: 'http://localhost/'},
    navigator: {userAgent: ''},
    alert: function () {},
    confirm: function () { return false; },
    prompt: function () { return null; },
    io: function () {
        return {on() {}, emit() {}, disconnect() {}};
    },
    getComputedStyle: function () {
        return {getPropertyValue() { return ''; }};
    },
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
sandbox.self = sandbox;
sandbox.window.addEventListener = function () {};
sandbox.window.removeEventListener = function () {};
sandbox.window.KAZI_EMOJI_DATA_URL = input.data_url;
try {
    vm.createContext(sandbox);
    vm.runInContext(themeSource, sandbox, {filename: input.theme_js});
    vm.runInContext(source, sandbox, {filename: input.main_js});
    vm.runInContext('initEmojiPicker()', sandbox);
    if (!capturedOptions) {
        out.error = 'EmojiMart.Picker was not constructed';
        process.stdout.write(JSON.stringify(out));
    } else if (typeof capturedOptions.data !== 'function') {
        out.error = 'pickerOptions.data is not a function';
        process.stdout.write(JSON.stringify(out));
    } else {
        out.theme = capturedOptions.theme;
        Promise.resolve(capturedOptions.data()).then(function (value) {
            out.result = value;
            process.stdout.write(JSON.stringify(out));
        }, function (err) {
            out.error = err && err.stack ? err.stack : String(err);
            process.stdout.write(JSON.stringify(out));
        });
    }
} catch (err) {
    out.error = err && err.stack ? err.stack : String(err);
    process.stdout.write(JSON.stringify(out));
}
"""


def _ci_is_set(environ):
    value = environ.get("CI")
    if value is None:
        return False
    value = str(value).strip().lower()
    return bool(value) and value not in ("false", "0")


def _require_node(which=None, environ=None):
    which = which or shutil.which
    env = os.environ if environ is None else environ
    node = which("node")
    if node:
        return node
    if _ci_is_set(env):
        raise AssertionError(
            "node is required to run the vendored-libs JS test when CI is set; "
            "GitHub's ubuntu-latest runner provides Node 20+."
        )
    raise unittest.SkipTest("node is not installed and CI is not set")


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


def _is_outside_url(url):
    return url.startswith(("http://", "https://", "//"))


def _is_license(path):
    name = path.name.lower()
    for suffix in LICENSE_SUFFIXES:
        if suffix and not name.endswith(suffix):
            continue
        stem = name[: -len(suffix)] if suffix else name
        if stem in LICENSE_BASENAMES:
            return True
    return False


def _outside_version_offenders(html, label):
    text = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    offenders = []
    for kind, url in _asset_urls(text):
        if not _is_outside_url(url):
            continue
        host = urlparse(url).hostname
        if host in EXEMPT_EXTERNAL_HOSTS:
            continue
        if not _names_exact_version(url):
            offenders.append(f"{label} {kind} {url}")
    return offenders


def _rendered_outside_offenders(html):
    offenders = []
    for kind, url in _asset_urls(html):
        if not _is_outside_url(url):
            continue
        host = urlparse(url).hostname
        if host in {"unpkg.com", "cdn.jsdelivr.net", "cdnjs.cloudflare.com"}:
            offenders.append(f"{kind} {url}")
    return offenders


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

    def test_license_detection_accepts_only_exact_license_text_names(self):
        for name in (
            "LICENSE", "LICENSE.md", "license", "licence", "licence.txt", "COPYING",
        ):
            with self.subTest(name=name):
                self.assertTrue(_is_license(Path(name)))
        for name in (
            "license-x.js", "licence-extra.txt", "license.md.bak", "copying.js", "notlicense",
        ):
            with self.subTest(name=name):
                self.assertFalse(_is_license(Path(name)))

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
            offenders.extend(
                _outside_version_offenders(
                    template.read_text(encoding="utf-8"),
                    template.relative_to(BACKEND),
                )
            )
        self.assertEqual(offenders, [], f"outside assets without an exact version: {offenders}")

    def test_protocol_relative_urls_without_a_scheme_are_outside_assets(self):
        html = '<script src="//host/lib.js"></script>'
        self.assertEqual(
            _outside_version_offenders(html, "template.html"),
            ["template.html script //host/lib.js"],
        )
        unpkg = '<script src="//unpkg.com/wavesurfer.js@7/wavesurfer.min.js"></script>'
        self.assertEqual(
            _rendered_outside_offenders(unpkg),
            ["script //unpkg.com/wavesurfer.js@7/wavesurfer.min.js"],
        )


class OwnStyleFileTests(SimpleTestCase):
    def test_no_page_asks_another_site_for_bootstrap_or_font_awesome(self):
        offenders = [
            f"{template.relative_to(BACKEND).as_posix()} {url}"
            for template in sorted(BACKEND.glob("**/templates/**/*.html"))
            for _, url in _asset_urls(template.read_text(encoding="utf-8"))
            if _is_outside_url(url) and re.search(r"bootstrap|font-?awesome", url, re.I)
        ]
        self.assertEqual(offenders, [])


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
        offenders = _rendered_outside_offenders(html)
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


class NodeAvailabilityTests(SimpleTestCase):
    def test_missing_node_skips_locally_and_fails_clearly_in_ci(self):
        for env in ({}, {"CI": ""}, {"CI": "false"}, {"CI": "FALSE"}, {"CI": "0"}):
            with self.subTest(ci=env.get("CI")):
                with self.assertRaises(unittest.SkipTest):
                    _require_node(which=lambda _name: None, environ=env)
        for env in ({"CI": "true"}, {"CI": "1"}):
            with self.subTest(ci=env["CI"]):
                with self.assertRaises(AssertionError) as caught:
                    _require_node(which=lambda _name: None, environ=env)
                self.assertIn("node", str(caught.exception).lower())


class EmojiPickerDataOptionTests(SimpleTestCase):
    def test_emoji_picker_data_option_fetches_the_static_url_and_parses_the_json(self):
        node = _require_node()
        data_url = static(EMOJI_DATA_FILE)
        payload = {"categories": [{"id": "smileys"}], "aliases": {"a": "b"}}
        proc = run_node(
            [node, "-e", PICKER_OPTIONS_NODE_RUNNER],
            json.dumps(
                {
                    "main_js": str(MAIN_JS),
                    "theme_js": str(THEME_JS),
                    "data_url": data_url,
                    "payload": payload,
                }
            ),
            60,
        )
        self.assertEqual(
            proc.returncode, 0, f"node exited {proc.returncode}: {proc.stderr[-2000:]}"
        )
        result = json.loads(proc.stdout)
        self.assertNotIn("error", result, result.get("error"))
        self.assertEqual(result["fetches"], [data_url])
        self.assertEqual(result["result"], payload)
        self.assertEqual(result["theme"], "dark")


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
