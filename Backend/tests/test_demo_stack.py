"""scripts/demo.sh: its settings reach every service that runs Kazi, and nothing else changes."""
from __future__ import annotations

from pathlib import Path

import yaml
from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[2]
SETTINGS_MOUNT = "./scripts/demo.settings:/app/.env:ro"


def _services(name):
    return yaml.safe_load((REPO_ROOT / name).read_text(encoding="utf-8"))["services"]


class DemoStackTests(SimpleTestCase):
    def test_every_service_that_runs_kazi_gets_the_demo_settings(self):
        runs_kazi = {name for name, service in _services("docker-compose.yml").items()
                     if ".:/app" in service.get("volumes", [])}
        self.assertIn("temporal_worker", runs_kazi)
        self.assertEqual(
            _services("scripts/demo.compose.yml"),
            {name: {"volumes": [SETTINGS_MOUNT]} for name in runs_kazi},
        )

    def test_the_demo_settings_point_at_the_temporal_the_script_starts(self):
        lines = (REPO_ROOT / "scripts/demo.settings").read_text(encoding="utf-8").splitlines()
        settings = dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))
        self.assertEqual(settings, {
            "KAZI_DEMO_MODE": "true", "KAZI_LITE_PROFILE": "0", "DJANGO_DEBUG": "1",
            "TEMPORAL_DISABLED": "0", "TEMPORAL_HOST": "temporal:7233",
        })
        self.assertIn("temporal", _services("docker-compose.temporal.yml"))
        script = (REPO_ROOT / "scripts/demo.sh").read_text(encoding="utf-8")
        self.assertRegex(script, r"-f docker-compose\.yml\s+-f docker-compose\.temporal\.yml\s+-f scripts/demo\.compose\.yml")

    def test_every_printed_request_logs_in(self):
        script = (REPO_ROOT / "scripts/demo.sh").read_text(encoding="utf-8")
        requests, open_request = [], False
        for line in script.splitlines():
            if open_request:
                requests[-1] += line
            elif line.strip().startswith("curl ") and "/api/workflows/" in line:
                requests.append(line)
            else:
                continue
            open_request = line.endswith("\\")
        self.assertEqual(len(requests), 4)
        for request in requests:
            self.assertIn("Authorization: Token", request)
