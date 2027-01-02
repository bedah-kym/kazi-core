"""Regression tests for settings env handling (Phase 4 e1/e2).

- CELERY_RESULT_BACKEND was hardcoded to 'django-db', silently ignoring the
  env var CI and deploy platforms set.
- DEBUG fallback generated a fresh SECRET_KEY per process and printed it to
  stdout; now it persists to a gitignored file and is never logged.
"""
import io
import os
import subprocess  # nosec B404 — test infra spawns manage.py with fixed argv
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import TestCase, skipIf

from django.conf import settings

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
HAS_DOTENV = (REPO_ROOT / ".env").exists()


class ResultBackendEnvTests(TestCase):
    def test_result_backend_follows_env_precedence(self):
        expected = os.environ.get("CELERY_RESULT_BACKEND", "django-db")
        self.assertEqual(settings.CELERY_RESULT_BACKEND, expected)

    def test_result_backend_honors_explicit_env(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("CELERY_")}
        env["CELERY_RESULT_BACKEND"] = "redis://fake-host:6379/2"
        proc = subprocess.run(  # nosec B603 — test infra spawns manage.py with fixed argv
            [sys.executable, str(BACKEND_DIR / "manage.py"), "shell", "-c",
             "from django.conf import settings; print('RB=' + settings.CELERY_RESULT_BACKEND)"],
            env=env, capture_output=True, text=True, cwd=str(BACKEND_DIR), timeout=300,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RB=redis://fake-host:6379/2", proc.stdout)


@skipIf(HAS_DOTENV, "the repo's env file may name the models")
class DefaultModelTests(TestCase):
    """What a new install asks for. A name that is not in the catalog gets short replies and no pictures (#644)."""

    def _models(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.endswith("_MODEL")}
        script = (
            "from django.conf import settings; from orchestration.llm_client import LLMClient; "
            "from orchestration.model_catalog import find_model\n"
            "def show(when):\n"
            "    c = LLMClient()\n"
            "    for p, m in (('deepseek', c.deepseek_model), ('openai', c.openai_model), "
            "('anthropic', c.claude_model), ('huggingface', c.hf_model)):\n"
            "        print('MODEL', when, p, m, find_model(p, m) is not None)\n"
            "show('settings')\n"
            "del settings.DEEPSEEK_MODEL, settings.OPENAI_MODEL\n"
            "show('client')\n"
        )
        proc = subprocess.run(  # nosec B603 — test infra spawns manage.py with fixed argv
            [sys.executable, str(BACKEND_DIR / "manage.py"), "shell", "-c", script],
            env={**env, **extra}, capture_output=True, text=True, cwd=str(BACKEND_DIR), timeout=300,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [line.split()[1:] for line in proc.stdout.splitlines() if line.startswith("MODEL ")]

    def test_every_default_model_is_in_the_catalog(self):
        models = self._models()
        self.assertEqual(len(models), 8)
        self.assertEqual([row for row in models if row[3] != "True"], [])

    def test_a_deepseek_model_that_the_operator_named_stays(self):
        names = [row[2] for row in self._models(DEEPSEEK_MODEL="my-own-model") if row[1] == "deepseek"]
        self.assertEqual(names, ["my-own-model", "my-own-model"])


@skipIf(HAS_DOTENV, "repo .env provides DJANGO_SECRET_KEY; no-key scenarios need a bare env")
class ProductionSecretRequiredTests(TestCase):
    def test_prod_boot_without_secret_fails_loudly(self):
        env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("DJANGO_", "CELERY_"))
        }
        env.pop("DJANGO_SECRET_KEY", None)
        proc = subprocess.run(  # nosec B603 — test infra spawns manage.py with fixed argv
            [sys.executable, str(BACKEND_DIR / "manage.py"), "check"],
            env=env, capture_output=True, text=True, cwd=str(BACKEND_DIR), timeout=300,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CRITICAL SECURITY ERROR", proc.stdout + proc.stderr)


class DevSecretKeyFallbackTests(TestCase):
    def _call(self, key_file):
        from Backend.settings import _load_or_create_dev_secret_key
        return _load_or_create_dev_secret_key(key_file)

    def test_generates_persists_and_reuses_stable_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "k"
            key1, persisted1 = self._call(key_file)
            self.assertTrue(key1)
            self.assertTrue(persisted1)
            self.assertTrue(key_file.exists())
            self.assertEqual(key_file.read_text().strip(), key1)
            key2, persisted2 = self._call(key_file)
            self.assertEqual(key1, key2)
            self.assertTrue(persisted2)

    def test_unwritable_path_yields_key_with_warning_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "nope" / "k"
            key, persisted = self._call(missing_dir)
            self.assertTrue(key)
            self.assertFalse(persisted)

    def test_function_never_writes_key_to_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                key, _note = self._call(Path(tmp) / "k")
            self.assertNotIn(key, buffer.getvalue())


class EncryptionKeyFallbackTests(TestCase):
    """The room-encryption key must be stable across restarts (a fresh key per
    process made existing rooms undecryptable — WebSocket 403). Mirrors the
    DJANGO_SECRET_KEY dev fallback."""

    def _call(self, key_file):
        from users.encryption import TokenEncryption
        return TokenEncryption._load_or_create_dev_key(key_file)

    def test_generates_persists_and_reuses_stable_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / ".encryption.key"
            key1 = self._call(key_file)
            self.assertTrue(key1)
            self.assertTrue(key_file.exists())
            self.assertEqual(key_file.read_text().strip(), key1.decode("utf-8"))
            key2 = self._call(key_file)
            self.assertEqual(key1, key2)

    def test_a_damaged_key_is_refused_and_left_alone(self):
        from users.encryption import EncryptionKeyError

        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / ".encryption.key"
            key_file.write_text("not-a-valid-key")
            with self.assertRaisesRegex(EncryptionKeyError, "is damaged"):
                self._call(key_file)
            self.assertEqual(key_file.read_text(), "not-a-valid-key")

    def test_unwritable_path_is_refused(self):
        from users.encryption import EncryptionKeyError

        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "nope" / ".encryption.key"
            with self.assertRaises(EncryptionKeyError):
                self._call(missing_dir)


class ChannelLayerSocketTimeoutTests(TestCase):
    """redis-py 8.0.0 defaults socket_timeout to 5s, which collides with
    channels_redis's 5s bzpopmin poll and drops idle WebSockets in a
    reconnect loop. The host config must disable the socket timeout so
    bzpopmin returns cleanly on its own poll interval."""

    def test_channel_layer_host_socket_timeout_is_none(self):
        channel_layer = settings.CHANNEL_LAYERS["default"]
        self.assertEqual(channel_layer["BACKEND"], "channels_redis.core.RedisChannelLayer")
        hosts = channel_layer["CONFIG"]["hosts"]
        self.assertTrue(hosts, "channel layer must declare at least one Redis host")
        self.assertIsNone(hosts[0]["socket_timeout"])

    def test_channel_layer_host_keeps_redis_address(self):
        host = settings.CHANNEL_LAYERS["default"]["CONFIG"]["hosts"][0]
        self.assertTrue(host["address"])
        self.assertTrue(host["address"].startswith(("redis://", "rediss://")))
