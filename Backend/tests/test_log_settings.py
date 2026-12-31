"""Every process keeps request addresses out of its log, whoever set up its logging (#220)."""
import os
import subprocess  # nosec B404 - test infra, fixed argv only
import sys
from pathlib import Path

from django.test import SimpleTestCase

PROCESSES = {
    "worker": ("from Backend.celery import app\n"
               "app.loader.import_default_modules()\n"
               "app.log.setup(loglevel='INFO')\n"),
    "web": ("logging.basicConfig(level=logging.INFO)\n"
            "import Backend.asgi\n"),
}
SAYS = (
    "for name in ('httpx', 'httpx2'):\n"
    "    logging.getLogger(name).info('HTTP Request: GET address-of-%s', name)\n"
    "    logging.getLogger(name).warning('warning-of-%s', name)\n"
    "logging.getLogger('orchestration').info('a line of Kazi')\n"
)


class LogSettingsTests(SimpleTestCase):
    def test_a_process_that_logs_at_info_does_not_print_them(self):
        env = {**os.environ, "DJANGO_SETTINGS_MODULE": "Backend.settings", "KAZI_DEV_INMEMORY": "1", "DJANGO_DEBUG": "1"}
        for name, start in PROCESSES.items():
            with self.subTest(name):
                done = subprocess.run(  # nosec B603 - fixed argv, no shell
                    [sys.executable, "-c", "import logging\n" + start + SAYS], cwd=Path(__file__).parents[1], env=env,
                    capture_output=True, text=True, timeout=120)
                said = done.stdout + done.stderr
                self.assertEqual(done.returncode, 0, said)
                self.assertIn("a line of Kazi", said)
                for library in ("httpx", "httpx2"):
                    self.assertIn(f"warning-of-{library}", said)
                    self.assertNotIn(f"address-of-{library}", said)
