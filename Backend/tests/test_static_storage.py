"""#432: static files are compressed, kept long by the browser, and change address when they change."""
import os
import shutil
import subprocess  # nosec B404 - test infra spawns python with fixed argv
import sys
import tempfile
from pathlib import Path
from unittest import skipIf

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.templatetags.static import static
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from chatbot.models import Chatroom

BACKEND_DIR = Path(__file__).resolve().parents[1]
LIBRARY = BACKEND_DIR / "chatbot/static/vendor/marked-15.0.12/marked.min.js"
INSTALLED = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "Backend.static_storage.StaticStorage"},
}
_PROBE = (
    "import sys\n"
    "sys.path.insert(0, '.')\n"
    "sys.argv = ['manage.py', 'runserver']\n"
    "from Backend import settings\n"
    "from django.conf import global_settings\n"
    "used = getattr(settings, 'STORAGES', global_settings.STORAGES)\n"
    "print('STORAGES=' + '|'.join(used[name]['BACKEND'] for name in ('default', 'staticfiles')))\n"
)


@skipIf((BACKEND_DIR.parent / ".env").exists(), "a checkout .env overrides the probe's environment")
class InstalledStorageTests(SimpleTestCase):
    def _storages(self, **extra):
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("DJANGO_", "REDIS_", "KAZI_", "CHANNEL_LAYER_", "DATABASE_", "R2_"))
        }
        env.update({
            "DJANGO_DEBUG": "False",
            "DJANGO_SECRET_KEY": "fake-test-key",  # nosec B105 - fake test secret
            "DJANGO_ALLOWED_HOSTS": "example.com",
            "DJANGO_CSRF_TRUSTED_ORIGINS": "https://example.com",
            "KAZI_LITE_PROFILE": "1",
            **extra,
        })
        proc = subprocess.run(  # nosec B603 - fixed argv, no shell
            [sys.executable, "-c", _PROBE], env=env, capture_output=True, text=True, cwd=str(BACKEND_DIR), timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])
        [line] = [line for line in proc.stdout.splitlines() if line.startswith("STORAGES=")]
        return line.removeprefix("STORAGES=").split("|")

    def test_every_install_uses_the_compressed_hashed_storage(self):
        local, hashed = (INSTALLED[name]["BACKEND"] for name in ("default", "staticfiles"))
        self.assertEqual(self._storages(), [local, hashed])
        with_r2 = self._storages(
            R2_ENABLED="1", R2_ACCESS_KEY_ID="fake", R2_SECRET_ACCESS_KEY="fake", R2_BUCKET_NAME="fake",  # nosec B106
            R2_ENDPOINT_URL="https://r2.example.com",
        )
        self.assertEqual(with_r2, ["storages.backends.s3boto3.S3Boto3Storage", hashed])


class CollectedFilesTests(TestCase):
    def setUp(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        self.source = folder / "source"
        self.source.mkdir()
        shutil.copy(LIBRARY, self.source / "library.js")
        install = override_settings(
            DEBUG=False, STORAGES=INSTALLED, STATIC_ROOT=str(folder / "collected"), STATICFILES_DIRS=[str(self.source)],
            STATICFILES_FINDERS=["django.contrib.staticfiles.finders.FileSystemFinder"],
        )
        install.enable()
        self.addCleanup(install.disable)

    def _collect(self):
        call_command("collectstatic", interactive=False, verbosity=0)

    def test_a_library_arrives_compressed_and_is_kept_long(self):
        self._collect()
        address = static("library.js")
        self.assertRegex(address, r"^/static/library\.[0-9a-f]{12}\.js$")
        response = Client().get(address, headers={"accept-encoding": "gzip"})
        body = b"".join(response.streaming_content)
        self.assertEqual((response.status_code, response["Content-Encoding"]), (200, "gzip"))
        self.assertLess(len(body), LIBRARY.stat().st_size / 2)
        self.assertEqual(response["Cache-Control"], "max-age=315360000, public, immutable")

    def test_a_changed_file_has_a_new_address(self):
        self._collect()
        before = static("library.js")
        self._collect()
        self.assertEqual(static("library.js"), before)
        (self.source / "library.js").write_text("changed();", encoding="utf-8")
        self._collect()
        self.assertNotEqual(static("library.js"), before)
        self.assertEqual(b"".join(Client().get(static("library.js")).streaming_content), b"changed();")

    def test_an_install_that_did_not_collect_still_shows_its_pages(self):
        user = get_user_model().objects.create_user(username="static", password="pw")  # nosec B106 - fake test credential
        room = Chatroom.objects.get(participants__User=user)
        self.client.force_login(user)
        with self.assertLogs("Backend.static_storage", "WARNING") as logs:
            page = self.client.get(reverse("chatbot:bot-home", args=[room.id]))
        self.assertContains(page, "/static/js/main.js")
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn("run collectstatic", logs.output[0])
