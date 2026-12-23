"""Static guards for FE-1 dead-weight removal."""
from __future__ import annotations

import shutil
import subprocess  # nosec B404 — test infra spawns fixed-argv git
from unittest import skipUnless
from pathlib import Path

from django.test import SimpleTestCase

from Backend.settings import build_content_security_policy

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
ROOT = BACKEND.parent

REMOVED_FILES = (
    "Backend/chatbot/static/css/app.css",
    "Backend/chatbot/templates/chatbot/chatbot.html",
    "Backend/chatbot/static/js/reconnecting-websocket.min.js",
    "Backend/tests/diagnose_features.py",
    "e2e/playwright.spec.js",
    "e2e/playwright.config.js",
    "e2e/fixtures/chat_fixture.html",
    "e2e/test-results/.last-run.json",
    "e2e/package.json",
    "e2e/package-lock.json",
    "Backend/orchestration/mcp_router.py",
    "Backend/orchestration/reference_resolver.py",
    "Backend/orchestration/tracing.py",
    "Backend/orchestration/views.py",
    "Backend/travel/safety_service.py",
    "Backend/travel/services.py",
    "Backend/travel/llm_composer.py",
    "Backend/travel/recommendation_service.py",
    "Backend/travel/practical_service.py",
    "Backend/travel/feedback_service.py",
    "Backend/travel/passport-index-tidy.csv",
    "Backend/travel/integration_tests.py",
    "docker-commands.sh",
)

REMOVED_REFERENCES = (
    "app.css",
    "chatbot.html",
    "reconnecting-websocket.min.js",
    "diagnose_features.py",
    "code.jquery.com",
    "jquery-1.10.2.min.js",
)

TEXT_SUFFIXES = {".html", ".css", ".js"}


def _scan_paths():
    paths = list(BACKEND.glob("**/templates/**/*.html"))
    paths += [
        path for path in BACKEND.glob("**/static/**/*")
        if path.is_file() and path.suffix in TEXT_SUFFIXES
    ]
    return sorted(paths)


class DeadWeightGuardTests(SimpleTestCase):
    def test_removed_files_are_absent(self):
        present = [rel for rel in REMOVED_FILES if (ROOT / rel).exists()]
        self.assertEqual(present, [], f"removed dead-weight files are back: {present}")

    def test_no_template_or_static_file_names_a_removed_file_or_host(self):
        offenders = []
        for path in _scan_paths():
            text = path.read_text(encoding="utf-8", errors="replace")
            for needle in REMOVED_REFERENCES:
                if needle in text:
                    offenders.append(f"{path.relative_to(ROOT)} names {needle}")
        self.assertEqual(offenders, [], f"removed files or hosts are still named: {offenders}")

    def test_csp_script_src_does_not_allow_code_jquery_com(self):
        policy = build_content_security_policy("/uploads/", [], [])
        self.assertNotIn("https://code.jquery.com", policy["script-src"])

    @skipUnless(shutil.which("git") and (ROOT / ".git").exists(), "needs a git checkout")
    def test_no_tracked_files_under_e2e_node_modules(self):
        proc = subprocess.run(  # nosec B603 B607 - fixed argv git query
            ["git", "ls-files", "e2e/node_modules"],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        tracked = proc.stdout.splitlines()
        self.assertEqual(tracked, [], f"tracked files under e2e/node_modules: {tracked[:5]}")
