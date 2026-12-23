"""#362: the settings a real install gets for room-access answers, read from a fresh process."""
import json
import os
import subprocess  # nosec B404 — starts manage.py with a fixed argv
import sys
from pathlib import Path

from django.test import SimpleTestCase

from chatbot.test_access_cache_outage import OPTIONS

BACKEND_DIR = Path(__file__).resolve().parents[1]


class ProductionSettingsTests(SimpleTestCase):
    def _access_cache(self, **env):
        proc = subprocess.run(  # nosec B603 — fixed argv
            [sys.executable, "manage.py", "shell", "-c",
             "import json; from django.conf import settings; print('GOT' + json.dumps(settings.CACHES))"],
            cwd=BACKEND_DIR, capture_output=True, text=True, timeout=120, env={**os.environ, **env},
        )
        self.assertIn("GOT", proc.stdout, proc.stderr[-2000:])
        return json.loads(proc.stdout.split("GOT", 1)[1].splitlines()[0])

    def test_with_redis_the_access_cache_raises_and_shares_the_store(self):
        got = self._access_cache(
            REDIS_URL="redis://example.invalid:6379/0", KAZI_DEV_INMEMORY="0", KAZI_LITE_PROFILE="0",
            DATABASE_URL="sqlite:///:memory:")
        self.assertEqual(got["access"], {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": got["default"]["LOCATION"],
            "OPTIONS": OPTIONS,
        })
        self.assertTrue(got["default"]["OPTIONS"]["IGNORE_EXCEPTIONS"])
