"""Test runs hash passwords fast; every other run keeps Django's production hasher."""
import os
import subprocess  # nosec B404 - test infra spawns python with fixed argv
import sys
from pathlib import Path
from unittest import skipIf

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase

BACKEND_DIR = Path(__file__).resolve().parents[1]
MD5 = "django.contrib.auth.hashers.MD5PasswordHasher"

_PROBE = (
    "import sys\n"
    "sys.path.insert(0, '.')\n"
    "sys.argv = ['manage.py'] + sys.argv[1:]\n"
    "from Backend import settings\n"
    "print('HASHERS=' + repr(getattr(settings, 'PASSWORD_HASHERS', None)))\n"
)


class TestRunHasherTests(TestCase):
    def test_a_test_run_hashes_passwords_with_the_fast_hasher(self):
        self.assertEqual(settings.PASSWORD_HASHERS, [MD5])
        user = get_user_model().objects.create_user(
            username="hasher-probe", password="pw",  # nosec B106 - fake test credential
        )
        self.assertTrue(user.password.startswith("md5$"), user.password[:12])
        self.assertTrue(user.check_password("pw"))


@skipIf((BACKEND_DIR.parent / ".env").exists(), "a checkout .env overrides the probe's environment")
class OtherRunsKeepTheProductionHasherTests(TestCase):
    def _hashers(self, *argv):
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("DJANGO_", "REDIS_", "KAZI_", "CHANNEL_LAYER_", "DATABASE_"))
        }
        env.update({
            "DJANGO_DEBUG": "False",
            "DJANGO_SECRET_KEY": "fake-test-key",  # nosec B105 - fake test secret
            "DJANGO_ALLOWED_HOSTS": "example.com",
            "DJANGO_CSRF_TRUSTED_ORIGINS": "https://example.com",
            "KAZI_LITE_PROFILE": "1",
        })
        proc = subprocess.run(  # nosec B603 - fixed argv, no shell
            [sys.executable, "-c", _PROBE, *argv], env=env, capture_output=True, text=True,
            cwd=str(BACKEND_DIR), timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        return [line for line in proc.stdout.splitlines() if line.startswith("HASHERS=")]

    def test_a_server_run_leaves_the_hasher_to_django_and_a_test_run_does_not(self):
        self.assertEqual(self._hashers("runserver"), ["HASHERS=None"])
        self.assertEqual(self._hashers("test"), ["HASHERS=" + repr([MD5])])

    def test_a_command_that_only_names_something_test_keeps_the_production_hasher(self):
        # These write a real password hash; the fast one would lock the account out and sit at rest.
        for argv in (("createsuperuser", "--username", "test"), ("changepassword", "test")):
            with self.subTest(argv=argv):
                self.assertEqual(self._hashers(*argv), ["HASHERS=None"])
