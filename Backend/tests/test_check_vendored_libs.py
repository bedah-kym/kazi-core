"""Tests for scripts/check_vendored_libs.py, the vendored-library check."""
from __future__ import annotations

import http.client
import importlib.util
import io
import json
import os
import subprocess  # nosec B404 - runs only this repo's script
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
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


MALWARE_CANARY = [
    {
        "ghsa_id": "GHSA-2v46-p5h4-248w",
        "type": "malware",
        "withdrawn_at": None,
        "vulnerabilities": [{"package": {"ecosystem": "npm", "name": "chalk"}}],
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


def _serve_once(testcase, answer):
    """Start a loopback HTTP server whose GET handler is answer(handler)."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            answer(self)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    testcase.addCleanup(server.server_close)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    testcase.addCleanup(thread.join, 5)
    testcase.addCleanup(server.shutdown)
    return f"http://127.0.0.1:{server.server_port}"


class FakeResponse:
    def __init__(self, body, status=200, headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        elif not isinstance(body, bytes):
            body = json.dumps(body).encode("utf-8")
        self._body = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}

    def read(self):
        return self._body.read()

    def read1(self, size=-1):
        return self._body.read1(size)

    def getcode(self):
        return self.status

    def close(self):
        pass


class EndlessResponse(FakeResponse):
    """A body that keeps coming; it gives up after 500 reads so a test can end."""

    def __init__(self, chunk):
        super().__init__(b"")
        self.chunk = chunk
        self.reads = 0

    def read1(self, size=-1):
        self.reads += 1
        return self.chunk if self.reads < 500 else b""

    def read(self):
        return b"".join(iter(self.read1, b""))


class FakeNetwork:
    def __init__(self):
        self.advisories = {}
        self.malware = {}
        self.latest = {}
        self.canary = CANARY
        self.malware_canary = MALWARE_CANARY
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
            if (query.get("type") or ["reviewed"])[0] == "malware":
                canary = {"chalk@5.6.1": self.malware_canary}
                value = canary.get(affects, self.malware.get(affects, []))
            elif affects == "marked@1.0.0":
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

    def test_a_malware_advisory_exits_one(self):
        self.network.malware["demo@1.0.0"] = [
            _advisory("GHSA-malw-malw-malw", severity="critical", fixed=None)
        ]
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 1)
        self.assertIn(
            "advisory: demo 1.0.0 GHSA-malw-malw-malw severity=critical "
            "fixed=no fix yet",
            out,
        )

    def test_a_failed_malware_lookup_exits_two_and_names_it(self):
        self.network.malware["demo@1.0.0"] = _http_error(500)
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 2)
        self.assertIn("malware advisory lookup failed for demo@1.0.0", out)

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

    def test_an_advisory_without_a_row_for_our_npm_package_exits_two(self):
        rows = {
            "no rows": [],
            "another package": [{"package": {"ecosystem": "npm", "name": "other"}}],
            "another ecosystem": [
                {"package": {"ecosystem": "rubygems", "name": "demo"}}
            ],
        }
        for label, vulnerabilities in rows.items():
            with self.subTest(label=label):
                self.network = FakeNetwork()
                advisory = _advisory("GHSA-none-none-none")
                advisory["vulnerabilities"] = vulnerabilities
                self.network.advisories["demo@1.0.0"] = [advisory]
                code, out = self.run_check(
                    self.write_manifest([{"package": "demo", "version": "1.0.0"}])
                )
                self.assertEqual(code, 2)
                self.assertIn("advisory lookup failed for demo@1.0.0", out)
                self.assertIn("GHSA-none-none-none", out)

    def test_the_fix_comes_from_the_range_that_covers_our_version(self):
        def row(version_range, fixed, ecosystem="npm"):
            return {
                "package": {"ecosystem": ecosystem, "name": "demo"},
                "vulnerable_version_range": version_range,
                "first_patched_version": fixed,
            }

        advisory = _advisory("GHSA-rang-rang-rang")
        advisory["vulnerabilities"] = [
            row(">= 4.0.0, < 4.1.2", "4.1.2"),
            row(">= 2.3.0, < 3.4.0", "3.4.0"),
            row(">= 2.3.0, < 3.4.0", "3.4.9", ecosystem="rubygems"),
        ]
        for version, fixed in (("3.3.0", "3.4.0"), ("4.1.1", "4.1.2")):
            with self.subTest(version=version):
                self.network.advisories[f"demo@{version}"] = [advisory]
                code, out = self.run_check(
                    self.write_manifest([{"package": "demo", "version": version}])
                )
                self.assertEqual(code, 1)
                reported = [
                    line for line in out.splitlines() if line.startswith("advisory:")
                ]
                self.assertEqual(len(reported), 1, out)
                self.assertIn(f"fixed={fixed} ", reported[0])

    def test_every_range_operator_is_understood(self):
        for covering, other in (
            ("<= 1.0.0", "<= 0.9.0"),
            ("> 0.9.0", "> 1.0.0"),
            ("= 1.0.0", "= 0.9.0"),
        ):
            with self.subTest(covering=covering):
                advisory = _advisory("GHSA-oper-oper-oper")
                advisory["vulnerabilities"] = [
                    {
                        "package": {"ecosystem": "npm", "name": "demo"},
                        "vulnerable_version_range": version_range,
                        "first_patched_version": fixed,
                    }
                    for version_range, fixed in ((other, "9.9.9"), (covering, "1.0.1"))
                ]
                self.network.advisories["demo@1.0.0"] = [advisory]
                code, out = self.run_check(
                    self.write_manifest([{"package": "demo", "version": "1.0.0"}])
                )
                self.assertEqual(code, 1)
                self.assertIn("fixed=1.0.1 ", out)
                self.assertNotIn("9.9.9", out)

    def test_an_advisory_is_kept_when_no_range_can_be_matched(self):
        for version_range in ("every version", "< 0.5.0", None, 7):
            with self.subTest(version_range=version_range):
                self.network = FakeNetwork()
                advisory = _advisory("GHSA-keep-keep-keep")
                advisory["vulnerabilities"][0]["vulnerable_version_range"] = version_range
                self.network.advisories["demo@1.0.0"] = [advisory]
                code, out = self.run_check(
                    self.write_manifest([{"package": "demo", "version": "1.0.0"}])
                )
                self.assertEqual(code, 1)
                self.assertIn("advisory: demo 1.0.0 GHSA-keep-keep-keep", out)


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

    def test_an_advisory_is_kept_when_the_same_lookup_then_fails(self):
        found = _advisory("GHSA-kept-kept-kept")
        broken = _advisory("GHSA-brok-brok-brok")
        broken["vulnerabilities"] = []

        def second_page_fails(request):
            if "page=2" in request.full_url:
                return _http_error(500)
            return FakeResponse(
                [found],
                headers={
                    "Link": (
                        "<https://api.github.com/advisories?"
                        'affects=demo%401.0.0&page=2>; rel="next"'
                    )
                },
            )

        for label, answer in (
            ("broken advisory first", [broken, found]),
            ("broken advisory last", [found, broken]),
            ("second page fails", second_page_fails),
        ):
            with self.subTest(label=label):
                self.network = FakeNetwork()
                self.network.advisories["demo@1.0.0"] = answer
                code, out = self.run_check(
                    self.write_manifest([{"package": "demo", "version": "1.0.0"}])
                )
                self.assertEqual(code, 1)
                self.assertIn("advisory: demo 1.0.0 GHSA-kept-kept-kept", out)
                self.assertIn("advisory lookup failed for demo@1.0.0", out)

    def test_an_unexpected_error_in_one_lookup_keeps_the_others(self):
        huge = "9" * 5000
        bad_range = _advisory("GHSA-huge-huge-huge")
        bad_range["vulnerabilities"][0]["vulnerable_version_range"] = f"< {huge}"
        cases = {
            "advisory": (
                RuntimeError("boom"),
                [bad_range],
                FakeResponse("[" * 200000),
                FakeResponse([], headers={"Link": '<https://[bad>; rel="next"'}),
            ),
            "latest": (RuntimeError("boom"), {"latest": huge}),
        }
        for lookup, answers in cases.items():
            for index, answer in enumerate(answers):
                with self.subTest(lookup=lookup, index=index):
                    self.network = FakeNetwork()
                    self.network.advisories["demo@1.0.0"] = [
                        _advisory("GHSA-kept-kept-kept")
                    ]
                    if lookup == "advisory":
                        self.network.advisories["other@2.0.0"] = answer
                    else:
                        self.network.latest["other"] = answer
                    code, out = self.run_check(
                        self.write_manifest(
                            [
                                {"package": "demo", "version": "1.0.0"},
                                {"package": "other", "version": "2.0.0"},
                            ]
                        )
                    )
                    self.assertEqual(code, 1)
                    self.assertIn("advisory: demo 1.0.0 GHSA-kept-kept-kept", out)
                    self.assertIn(f"{lookup} lookup failed for other", out)

    def _main_or_exception(self, stdout, manifest):
        with patch("urllib.request.urlopen", side_effect=self.network):
            with redirect_stdout(stdout):
                try:
                    return V.main([str(manifest)])
                except Exception as exc:
                    return type(exc).__name__

    def test_an_unexpected_crash_exits_two_not_one(self):
        out = io.StringIO()
        code = self._main_or_exception(out, self.write_manifest(raw="[" * 200000))
        self.assertEqual(code, 2)
        self.assertIn("check crashed", out.getvalue())

    def test_a_closed_output_exits_two_not_one(self):
        class Closed(io.StringIO):
            def write(self, text):
                raise BrokenPipeError("closed")

        manifest = self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        self.assertEqual(self._main_or_exception(Closed(), manifest), 2)

    def test_a_body_that_never_ends_stops_at_the_run_deadline(self):
        clock = iter(range(100000))
        body = EndlessResponse(b" ")
        self.network.advisories["demo@1.0.0"] = body
        with patch.object(V.time, "monotonic", lambda: next(clock)):
            out = self._run_failure(lambda: None)
        self.assertIn("timed out reading", out)
        self.assertLess(body.reads, V.TOTAL_TIMEOUT + 1)

    def test_a_body_cut_short_is_refused(self):
        def declare(handler, length):
            handler.send_response(200)
            handler.send_header("Content-Length", length)
            handler.end_headers()
            handler.wfile.write(b"[]")

        def read(length):
            url = _serve_once(self, lambda handler: declare(handler, length))
            with patch.dict("os.environ", {"no_proxy": "*"}):
                with V._urlopen(urllib.request.Request(url), timeout=5) as response:
                    return V._read_body(response, time.monotonic() + 5)

        self.assertEqual(read("2"), "[]")
        with self.assertRaises(V.CheckError) as caught:
            read("100")
        self.assertIn("cut short", str(caught.exception))

    def test_a_closed_pipe_exits_two_from_the_command_line(self):
        for flags in ([], ["-u"]):
            with self.subTest(flags=flags):
                reader, writer = os.pipe()
                os.close(reader)
                try:
                    done = subprocess.run(  # nosec B603 - fixed interpreter and argv, no shell
                        [
                            sys.executable,
                            *flags,
                            str(SCRIPTS / "check_vendored_libs.py"),
                            str(Path(self.tmp.name) / "missing.json"),
                        ],
                        stdout=writer,
                        stderr=subprocess.PIPE,
                        timeout=30,
                    )
                finally:
                    os.close(writer)
                self.assertEqual(done.returncode, 2, done.stderr)

    def test_a_huge_body_is_refused(self):
        body = EndlessResponse(b" " * 2**20)
        self.network.advisories["demo@1.0.0"] = body
        out = self._run_failure(lambda: None)
        self.assertIn("too large", out)
        self.assertLess(body.reads, 50)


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
        self.assertEqual(
            [
                parse_qs(urlparse(request.full_url).query)["type"]
                for request in advisory_requests
            ],
            [["reviewed"], ["malware"]],
        )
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

    def test_a_next_page_is_never_missed(self):
        page = "https://api.github.com/advisories?affects=demo%401.0.0&page=2"
        followed = (
            f'<{page}>; title="x"; rel="next"',
            f'<{page}>; rel = "next"',
            f"<{page}>; rel=next",
            f'<{page}&a=1,2>; rel="next"',
            f'<{page}&p=1>; rel="prev", <{page}>; rel="next"',
        )
        refused = ('page=2; rel="next"', "next")
        for link in followed + refused:
            with self.subTest(link=link):
                self.network = FakeNetwork()
                self.network.advisories["demo@1.0.0"] = lambda request, link=link: (
                    [_advisory("GHSA-page-page-page")]
                    if "page=2" in request.full_url
                    else FakeResponse([], headers={"Link": link})
                )
                code, out = self.run_check(
                    self.write_manifest([{"package": "demo", "version": "1.0.0"}])
                )
                self.assertEqual(code, 1 if link in followed else 2, out)
        last = FakeResponse([], headers={"Link": f'<{page}>; rel="prev"'})
        self.network.advisories["demo@1.0.0"] = last
        code, _ = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 0)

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

    def test_an_empty_malware_canary_answer_exits_two(self):
        self.network.malware_canary = []
        code, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertEqual(code, 2)
        self.assertIn("canary", out)
        self.assertIn("chalk@5.6.1", out)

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
            not in (["marked@1.0.0"], ["chalk@5.6.1"])
        ]
        self.assertEqual(len(advisory_urls), 2)
        for url in advisory_urls:
            query = parse_qs(urlparse(url).query)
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
    def test_a_real_redirect_is_not_followed(self):
        seen = []

        def redirect(handler):
            seen.append(handler.path)
            handler.send_response(302 if handler.path == "/start" else 200)
            handler.send_header("Location", "/elsewhere")
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        request = urllib.request.Request(_serve_once(self, redirect) + "/start")
        with patch.dict("os.environ", {"no_proxy": "*"}):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                V._urlopen(request, timeout=5).close()
        caught.exception.close()
        self.assertEqual(caught.exception.code, 302)
        self.assertEqual(seen, ["/start"])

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

    def test_a_title_cannot_start_a_new_line(self):
        self.network.advisories["demo@1.0.0"] = [
            _advisory("GHSA-line-line-line", summary="a\u2028result: b\u2029c\x85d")
        ]
        _, out = self.run_check(
            self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        )
        self.assertIn("title=aresult: bcd", out)
        self.assertEqual(len(out.splitlines()), 2, out)

    def test_a_title_the_console_cannot_encode_is_still_reported(self):
        self.network.advisories["demo@1.0.0"] = [
            _advisory("GHSA-arro-arro-arro", summary="before \u2192 after")
        ]
        manifest = self.write_manifest([{"package": "demo", "version": "1.0.0"}])
        raw = io.BytesIO()
        console = io.TextIOWrapper(raw, encoding="cp1252", newline="\n")
        with patch("urllib.request.urlopen", side_effect=self.network):
            with redirect_stdout(console):
                code = V.main([str(manifest)])
        console.flush()
        out = raw.getvalue().decode("cp1252")
        self.assertEqual(code, 1)
        self.assertIn("advisory: demo 1.0.0 GHSA-arro-arro-arro", out)
        self.assertIn("before \\u2192 after", out)
