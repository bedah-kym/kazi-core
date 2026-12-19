"""Tests for scripts/check_vendored_libs.py, the vendored-library check."""
from __future__ import annotations

import http.client
import importlib.util
import io
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlparse

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "check_vendored_libs_under_test",
        SCRIPTS / "check_vendored_libs.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


V = _load_script()

CANARY = [
    {
        "ghsa_id": "GHSA-5v2h-r2cx-5xgj",
        "html_url": "https://github.com/advisories/GHSA-5v2h-r2cx-5xgj",
        "severity": "high",
        "summary": "canary",
        "withdrawn_at": None,
        "vulnerabilities": [
            {
                "package": {"ecosystem": "npm", "name": "marked"},
                "first_patched_version": "4.0.10",
            }
        ],
    }
]


def _advisory(
    ghsa_id,
    package="demo",
    severity="high",
    fixed="1.0.1",
    withdrawn=None,
    summary="summary",
    html_url=None,
    extra_vulns=(),
):
    return {
        "ghsa_id": ghsa_id,
        "html_url": html_url or f"https://github.com/advisories/{ghsa_id}",
        "severity": severity,
        "summary": summary,
        "withdrawn_at": withdrawn,
        "vulnerabilities": [
            {
                "package": {"ecosystem": "npm", "name": package},
                "first_patched_version": fixed,
            },
            *extra_vulns,
        ],
    }


def _http_error(code, headers=None, body=b""):
    return urllib.error.HTTPError(
        "https://api.github.com/advisories",
        code,
        "error",
        headers or {},
        io.BytesIO(body),
    )


class FakeResponse:
    def __init__(self, body, status=200, headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        elif not isinstance(body, bytes):
            body = json.dumps(body).encode("utf-8")
        self._body = body
        self.status = status
        self.headers = headers or {}

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def close(self):
        pass


class FakeNetwork:
    def __init__(self):
        self.advisories = {}
        self.latest = {}
        self.canary = CANARY
        self.requests = []
        self.timeouts = []

    def _answer(self, value):
        if isinstance(value, BaseException):
            raise value
        if isinstance(value, FakeResponse):
            return value
        return FakeResponse(value)

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        self.timeouts.append(timeout)
        url = request.full_url
        parsed = urlparse(url)
        if parsed.netloc == "api.github.com":
            query = parse_qs(parsed.query, keep_blank_values=True)
            affects = (query.get("affects") or [""])[0]
            if affects == "marked@1.0.0":
                value = self.canary
            else:
                value = self.advisories.get(affects, [])
        elif parsed.netloc == "registry.npmjs.org":
            prefix = "/-/package/"
            suffix = "/dist-tags"
            if parsed.path.startswith(prefix) and parsed.path.endswith(suffix):
                encoded = parsed.path[len(prefix):-len(suffix)]
                package = unquote(encoded)
                value = self.latest.get(package, {"latest": "0.0.0"})
            else:
                value = FakeResponse({}, status=404)
        else:
            value = FakeResponse({}, status=404)
        if callable(value) and not isinstance(value, FakeResponse):
            value = value(request)
        return self._answer(value)


class VendorCheckTestCase(unittest.TestCase):
    def setUp(self):
        self.network = FakeNetwork()
        self.tmp = tempfile.TemporaryDirectory(prefix="vendor-check-test-")
        self.addCleanup(self.tmp.cleanup)
        self._manifest_count = 0

    def write_manifest(self, entries=None, raw=None):
        path = Path(self.tmp.name) / f"manifest-{self._manifest_count}.json"
        self._manifest_count += 1
        if raw is not None:
            path.write_text(raw, encoding="utf-8")
        else:
            path.write_text(
                json.dumps({"files": entries or []}),
                encoding="utf-8",
            )
        return path

    def run_check(self, manifest_path):
        out = io.StringIO()
        with patch("urllib.request.urlopen", side_effect=self.network):
            with redirect_stdout(out):
                code = V.main([str(manifest_path)])
        return code, out.getvalue()


class AdvisoryTests(VendorCheckTestCase):
    def test_published_advisory_exits_one_and_withdrawn_is_skipped(self):
        self.network.advisories["demo@1.0.0"] = [
            _advisory(
                "GHSA-pub1-pub1-pub1",
                package="demo",
                severity="high",
                fixed="1.0.1",
            ),
            _advisory(
                "GHSA-with-with-with",
                package="demo",
                severity="low",
                fixed=None,
                withdrawn="2026-01-01T00:00:00Z",
            ),
            _advisory(
                "GHSA-nofi-nofi-nofi",
                package="demo",
                severity="medium",
                fixed=None,
                summary="no fix here",
            ),
        ]
        self.network.latest["demo"] = {"latest": "1.0.0"}
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 1)
        self.assertIn(
            "advisory: demo 1.0.0 GHSA-pub1-pub1-pub1 severity=high "
            "fixed=1.0.1 https://github.com/advisories/GHSA-pub1-pub1-pub1",
            out,
        )
        self.assertIn(
            "advisory: demo 1.0.0 GHSA-nofi-nofi-nofi severity=medium "
            "fixed=no fix yet https://github.com/advisories/GHSA-nofi-nofi-nofi",
            out,
        )
        self.assertNotIn("GHSA-with-with-with", out)

    def test_only_a_withdrawn_advisory_exits_zero(self):
        self.network.advisories["demo@1.0.0"] = [
            _advisory(
                "GHSA-with-with-with",
                withdrawn="2026-01-01T00:00:00Z",
            )
        ]
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 0)
        self.assertNotIn("GHSA-with-with-with", out)

    def test_only_vulnerability_rows_for_our_package_are_reported(self):
        other = {
            "package": {"ecosystem": "npm", "name": "other-package"},
            "first_patched_version": "9.9.9",
        }
        self.network.advisories["demo@1.0.0"] = [
            _advisory(
                "GHSA-both-both-both",
                package="demo",
                fixed="1.0.1",
                extra_vulns=[other],
            )
        ]
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 1)
        self.assertIn("advisory: demo 1.0.0 GHSA-both-both-both", out)
        self.assertIn("fixed=1.0.1", out)
        self.assertNotIn("other-package", out)
        self.assertNotIn("9.9.9", out)


class UpdateTests(VendorCheckTestCase):
    def test_newer_release_is_listed_and_exits_zero(self):
        self.network.latest["highlight.js"] = {"latest": "11.13.0"}
        self.network.latest["marked"] = {"latest": "14.0.0"}
        code, out = self.run_check(
            self.write_manifest(
                [
                    {"package": "highlight.js", "version": "11.9.0"},
                    {"package": "marked", "version": "15.0.12"},
                ]
            )
        )
        self.assertEqual(code, 0)
        self.assertIn("newer: highlight.js 11.9.0 -> 11.13.0", out)
        self.assertNotIn("newer: marked", out)
        self.assertNotIn("advisory:", out)
        self.assertNotIn("error:", out)

    def test_latest_older_than_ours_is_not_an_update(self):
        self.network.latest["demo"] = {"latest": "11.9.0"}
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "11.13.0"}])
        )
        self.assertEqual(code, 0)
        self.assertNotIn("newer:", out)


class FailureTests(VendorCheckTestCase):
    def _run_failure(self, configure):
        configure()
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 2)
        return out

    def test_a_network_error_exits_two_and_names_the_lookup(self):
        def configure():
            self.network.advisories["demo@1.0.0"] = urllib.error.URLError(
                "connection refused"
            )

        out = self._run_failure(configure)
        self.assertIn("advisory lookup failed for demo@1.0.0", out)
        self.assertIn("network error", out)

    def test_a_timeout_exits_two_and_names_the_lookup(self):
        def configure():
            self.network.advisories["demo@1.0.0"] = TimeoutError("timed out")

        out = self._run_failure(configure)
        self.assertIn("advisory lookup failed for demo@1.0.0", out)
        self.assertIn("timeout", out)

    def test_a_transport_error_exits_two_and_names_the_lookup(self):
        def configure():
            self.network.advisories["demo@1.0.0"] = http.client.BadStatusLine(
                "garbage"
            )

        out = self._run_failure(configure)
        self.assertIn("advisory lookup failed for demo@1.0.0", out)
        self.assertIn("network error", out)
        self.assertIn("garbage", out)

    def test_a_non_200_answer_exits_two_for_both_lookups(self):
        for target in ("advisories", "latest"):
            with self.subTest(target=target):
                self.network = FakeNetwork()
                if target == "advisories":
                    self.network.advisories["demo@1.0.0"] = FakeResponse(
                        {}, status=503
                    )
                else:
                    self.network.latest["demo"] = FakeResponse({}, status=503)
                out = self._run_failure(lambda: None)
                self.assertIn("lookup failed for demo", out)
                self.assertIn("HTTP 503", out)

    def test_a_rate_limit_exits_two_and_names_the_lookup(self):
        def configure():
            self.network.advisories["demo@1.0.0"] = _http_error(
                403,
                headers={"x-ratelimit-remaining": "0"},
                body=b'{"message": "API rate limit exceeded"}',
            )

        out = self._run_failure(configure)
        self.assertIn("advisory lookup failed for demo@1.0.0", out)
        self.assertIn("rate limited (HTTP 403)", out)

    def test_json_of_the_wrong_shape_exits_two(self):
        cases = (
            ("advisories", {"message": "not a list"}, "advisory lookup failed"),
            ("latest", ["not", "an", "object"], "latest lookup failed"),
            ("latest", {"no": "latest"}, "latest lookup failed"),
        )
        for target, value, expected in cases:
            with self.subTest(target=target, value=value):
                self.network = FakeNetwork()
                if target == "advisories":
                    self.network.advisories["demo@1.0.0"] = value
                else:
                    self.network.latest["demo"] = value
                out = self._run_failure(lambda: None)
                self.assertIn(expected, out)

    def test_failures_exit_two_and_an_advisory_with_a_failure_exits_one(self):
        self.network.advisories["demo@1.0.0"] = urllib.error.URLError("down")
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 2)
        self.assertIn("advisory lookup failed for demo@1.0.0", out)
        self.network = FakeNetwork()
        self.network.advisories["demo@1.0.0"] = [
            _advisory("GHSA-mixd-mixd-mixd", package="demo", fixed="1.0.1")
        ]
        self.network.latest["other"] = _http_error(500)
        code, out = self.run_check(
            self.write_manifest(
                [
                    {"package": "demo", "version": "1.0.0"},
                    {"package": "other", "version": "2.0.0"},
                ]
            )
        )
        self.assertEqual(code, 1)
        self.assertIn("advisory: demo 1.0.0 GHSA-mixd-mixd-mixd", out)
        self.assertIn("latest lookup failed for other", out)

    def test_an_advisory_alongside_a_failed_lookup_prints_it_and_exits_one(self):
        self.network.advisories["demo@1.0.0"] = [
            _advisory("GHSA-mixd-mixd-mixd", package="demo", fixed="1.0.1")
        ]
        self.network.latest["other"] = _http_error(500)
        code, out = self.run_check(
            self.write_manifest(
                [
                    {"package": "demo", "version": "1.0.0"},
                    {"package": "other", "version": "2.0.0"},
                ]
            )
        )
        self.assertEqual(code, 1)
        self.assertIn("advisory: demo 1.0.0 GHSA-mixd-mixd-mixd", out)
        self.assertIn("latest lookup failed for other", out)


class ManifestTests(VendorCheckTestCase):
    def test_a_missing_manifest_exits_two(self):
        path = Path(self.tmp.name) / "missing.json"
        code, out = self.run_check(path)
        self.assertEqual(code, 2)
        self.assertIn("manifest not found", out)
        self.assertEqual(self.network.requests, [])

    def test_an_empty_manifest_exits_two(self):
        for raw in ("", "   ", "{}", '{"files": []}'):
            with self.subTest(raw=raw):
                code, out = self.run_check(self.write_manifest(raw=raw))
                self.assertEqual(code, 2)
                self.assertIn("manifest", out)
                self.assertEqual(self.network.requests, [])

    def test_an_entry_without_package_or_version_exits_two(self):
        cases = (
            ([{"version": "1.0.0"}], "missing package"),
            ([{"package": "demo"}], "missing version"),
        )
        for entries, expected in cases:
            with self.subTest(expected=expected):
                code, out = self.run_check(self.write_manifest(entries))
                self.assertEqual(code, 2)
                self.assertIn(expected, out)
                self.assertEqual(self.network.requests, [])

    def test_a_non_utf8_manifest_exits_two(self):
        path = Path(self.tmp.name) / "non-utf8.json"
        path.write_bytes(b'{"files": [{"package": "\xff"}]}')
        code, out = self.run_check(path)
        self.assertEqual(code, 2)
        self.assertIn("UTF-8", out)
        self.assertEqual(self.network.requests, [])

    def test_duplicate_package_and_version_are_checked_once(self):
        entries = [
            {"package": "demo", "version": "1.0.0"},
            {"package": "demo", "version": "1.0.0"},
        ]
        code, out = self.run_check(self.write_manifest(entries))
        self.assertEqual(code, 0)
        advisory_requests = [
            request
            for request in self.network.requests
            if "affects=demo%401.0.0" in request.full_url
        ]
        registry_requests = [
            request
            for request in self.network.requests
            if urlparse(request.full_url).hostname == "registry.npmjs.org"
        ]
        self.assertEqual(len(advisory_requests), 1)
        self.assertEqual(len(registry_requests), 1)
        self.assertNotIn("advisory:", out)


class PaginationTests(VendorCheckTestCase):
    def test_result_pages_are_followed_until_no_next_link(self):
        def pages(request):
            query = parse_qs(urlparse(request.full_url).query)
            if query.get("page") == ["2"]:
                return [_advisory("GHSA-page-page-page", fixed="1.0.1")]
            return FakeResponse(
                [],
                headers={
                    "Link": (
                        "<https://api.github.com/advisories?"
                        "ecosystem=npm&per_page=100&affects=demo%401.0.0&page=2>; "
                        'rel="next"'
                    )
                },
            )

        self.network.advisories["demo@1.0.0"] = pages
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 1)
        self.assertIn("advisory: demo 1.0.0 GHSA-page-page-page", out)

    def test_more_result_pages_than_read_exits_two(self):
        def endless(request):
            query = parse_qs(urlparse(request.full_url).query)
            page = int((query.get("page") or ["1"])[0])
            return FakeResponse(
                [],
                headers={
                    "Link": (
                        "<https://api.github.com/advisories?"
                        f"ecosystem=npm&per_page=100&affects=demo%401.0.0"
                        f'&page={page + 1}>; rel="next"'
                    )
                },
            )

        self.network.advisories["demo@1.0.0"] = endless
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 2)
        self.assertIn("advisory lookup failed for demo@1.0.0", out)
        self.assertIn("result pages", out)


class CanaryTests(VendorCheckTestCase):
    def test_an_empty_canary_answer_exits_two(self):
        self.network.canary = []
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 2)
        self.assertIn("canary", out)
        self.assertIn("marked@1.0.0", out)
        canary_requests = [
            request
            for request in self.network.requests
            if "affects=marked%401.0.0" in request.full_url
        ]
        self.assertEqual(len(canary_requests), 1)

    def test_a_withdrawn_only_canary_answer_exits_two(self):
        self.network.canary = [
            _advisory(
                "GHSA-5v2h-r2cx-5xgj",
                package="marked",
                withdrawn="2026-01-01T00:00:00Z",
            )
        ]
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 2)
        self.assertIn("canary", out)

    def test_a_canary_answer_without_a_known_advisory_exits_two(self):
        self.network.canary = [_advisory("GHSA-othr-othr-othr", package="marked")]
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 2)
        self.assertIn("canary", out)


class RequestHygieneTests(VendorCheckTestCase):
    def test_every_request_is_https_with_a_generic_user_agent_and_timeout(self):
        self.network.latest["@emoji-mart/data"] = {"latest": "1.2.1"}
        code, _ = self.run_check(
            self.write_manifest(
                [{"package": "@emoji-mart/data", "version": "1.2.1"}]
            )
        )
        self.assertEqual(code, 0)
        self.assertTrue(self.network.requests)
        self.assertLessEqual(V.TOTAL_TIMEOUT, 45)
        for request, timeout in zip(
            self.network.requests, self.network.timeouts
        ):
            headers = {
                name.lower(): value for name, value in request.header_items()
            }
            with self.subTest(url=request.full_url):
                self.assertTrue(request.full_url.startswith("https://"))
                self.assertEqual(headers.get("user-agent"), "vendor-check")
                self.assertNotIn("authorization", headers)
                self.assertNotIn("cookie", headers)
                self.assertIsNotNone(timeout)
                self.assertGreater(timeout, 0)
                self.assertLess(timeout, 60)

    def test_scoped_package_slash_is_encoded_in_both_lookups(self):
        self.network.latest["@emoji-mart/data"] = {"latest": "1.2.1"}
        code, _ = self.run_check(
            self.write_manifest(
                [{"package": "@emoji-mart/data", "version": "1.2.1"}]
            )
        )
        self.assertEqual(code, 0)
        registry_urls = [
            request.full_url
            for request in self.network.requests
            if urlparse(request.full_url).hostname == "registry.npmjs.org"
        ]
        self.assertEqual(
            registry_urls,
            [
                "https://registry.npmjs.org/-/package/"
                "@emoji-mart%2fdata/dist-tags"
            ],
        )
        advisory_urls = [
            request.full_url
            for request in self.network.requests
            if urlparse(request.full_url).hostname == "api.github.com"
            and parse_qs(urlparse(request.full_url).query).get("affects")
            != ["marked@1.0.0"]
        ]
        self.assertEqual(len(advisory_urls), 1)
        query = parse_qs(urlparse(advisory_urls[0]).query)
        self.assertEqual(query.get("affects"), ["@emoji-mart/data@1.2.1"])

    def test_no_request_url_repeats_affects(self):
        code, _ = self.run_check(
            self.write_manifest(
                [
                    {"package": "demo", "version": "1.0.0"},
                    {"package": "other", "version": "2.0.0"},
                ]
            )
        )
        self.assertEqual(code, 0)
        for request in self.network.requests:
            with self.subTest(url=request.full_url):
                query = urlparse(request.full_url).query
                self.assertLessEqual(query.count("affects="), 1)
                self.assertLessEqual(
                    len(parse_qs(query).get("affects", [])), 1
                )


class RedirectTests(unittest.TestCase):
    def test_redirects_are_refused_instead_of_contacting_another_url(self):
        handler = V._NoRedirectHandler()
        request = urllib.request.Request("https://api.github.com/advisories")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            handler.redirect_request(
                request,
                io.BytesIO(b""),
                302,
                "Found",
                {},
                "https://evil.example/",
            )
        self.assertIn("redirect", str(caught.exception).lower())


class NetworkTextTests(VendorCheckTestCase):
    def test_control_characters_in_a_title_are_stripped_before_printing(self):
        self.network.advisories["demo@1.0.0"] = [
            _advisory(
                "GHSA-ctrl-ctrl-ctrl",
                package="demo",
                summary="safe\x1b[2J\r\nforged title",
            )
        ]
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 1)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\r", out)
        self.assertIn("title=safe[2Jforged title", out)
