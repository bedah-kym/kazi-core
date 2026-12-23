"""#362: the settings a real install gets for room-access answers, read from a fresh process."""
import json
import os
import subprocess  # nosec B404 — starts Python with a fixed argv
import sys
from pathlib import Path

from django.test import SimpleTestCase

BACKEND_DIR = Path(__file__).resolve().parents[1]


class ProductionSettingsTests(SimpleTestCase):
    def _access_cache(self, **env):
        # The parent may have loaded this one from an env file already; the test asks for its default.
        inherited = {key: value for key, value in os.environ.items() if key != "REDIS_CACHE_IGNORE_EXCEPTIONS"}
        proc = subprocess.run(  # nosec B603 — fixed argv
            # Without dotenv: a developer's env file would win over the values given here.
            [sys.executable, "-c", "import sys; sys.modules['dotenv'] = None; import json; "
             "from django.conf import settings; print('GOT' + json.dumps(settings.CACHES))"],
            cwd=BACKEND_DIR, capture_output=True, text=True, timeout=120,
            env={**inherited, **env, "DJANGO_SETTINGS_MODULE": "Backend.settings"},
        )
        self.assertIn("GOT", proc.stdout, proc.stderr[-2000:])
        return json.loads(proc.stdout.split("GOT", 1)[1].splitlines()[0])

    def test_with_redis_the_access_cache_raises_and_shares_the_store(self):
        got = self._access_cache(
            REDIS_URL="redis://example.invalid:6379/0", KAZI_DEV_INMEMORY="0", KAZI_LITE_PROFILE="0",
            DATABASE_URL="sqlite:///:memory:")
        self.assertEqual(got["access"], {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": got["default"]["LOCATION"] + "?socket_timeout=2&socket_connect_timeout=2",
            "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient", "IGNORE_EXCEPTIONS": False},
        })
        self.assertTrue(got["default"]["OPTIONS"]["IGNORE_EXCEPTIONS"])

    def test_an_address_with_its_own_settings_keeps_them(self):
        got = self._access_cache(
            REDIS_URL="rediss://example.invalid:6379/0?ssl_cert_reqs=required", KAZI_DEV_INMEMORY="0",
            KAZI_LITE_PROFILE="0", DATABASE_URL="sqlite:///:memory:")
        address = got["access"]["LOCATION"]
        self.assertEqual(address.count("?"), 1, address)
        self.assertIn("ssl_cert_reqs=", address)
        self.assertTrue(address.endswith("&socket_timeout=2&socket_connect_timeout=2"), address)
