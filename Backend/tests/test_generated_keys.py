"""#528: a generated key is saved once for every process, or Kazi does not start."""
from __future__ import annotations

import os
import subprocess  # nosec B404 — starts manage.py with a fixed argv
import sys
import tempfile
import threading
from pathlib import Path
from unittest import skipIf
from unittest.mock import patch

import yaml
from django.core.management import call_command
from django.core.management.base import SystemCheckError
from django.test import SimpleTestCase, override_settings

from Backend import dev_keys
from users.checks import encryption_key_is_kept
from users.encryption import EncryptionKeyError, TokenEncryption

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
HAS_DOTENV = (REPO_ROOT / ".env").exists()


class SharedKeyTests(SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "key"

    def test_processes_that_start_together_end_with_one_key(self):
        """Each has seen "no key yet" before any of them saves one."""
        together = threading.Barrier(4)
        first_look = threading.local()
        real_read, made, got = dev_keys._read, [], []

        def read(path):
            found = real_read(path)
            if not getattr(first_look, "done", False):
                first_look.done = True
                together.wait(timeout=10)
            return found

        def make():
            made.append(f"key-{len(made)}")
            return made[-1]

        with patch.object(dev_keys, "_read", read):
            threads = [threading.Thread(target=lambda: got.append(dev_keys.load_or_create(self.path, make)))
                       for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)
        self.assertEqual(got, ["key-0"] * 4)
        self.assertEqual(self.path.read_text(), "key-0")

    def test_a_key_that_cannot_be_read_is_never_replaced(self):
        self.path.mkdir()  # reading a folder fails on every system
        with self.assertRaises(OSError):
            dev_keys.load_or_create(self.path, lambda: "new")
        self.assertTrue(self.path.is_dir())

    def test_a_save_that_fails_leaves_no_empty_file(self):
        def broken():
            raise OSError("disk full")

        with self.assertRaisesMessage(OSError, "disk full"):
            dev_keys.load_or_create(self.path, broken)
        self.assertEqual(dev_keys.load_or_create(self.path, lambda: "new"), "new")

    @skipIf(os.name == "nt", "Windows has no owner-only mode bits")
    def test_only_the_owner_can_read_it(self):
        dev_keys.load_or_create(self.path, lambda: "new")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)


class RefuseToStartTests(SimpleTestCase):
    def setUp(self):
        for name in ("_key", "_cipher"):
            keep = patch.object(TokenEncryption, name, None)
            keep.start()
            self.addCleanup(keep.stop)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("ENCRYPTION_KEY", None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_a_key_that_cannot_be_saved_is_not_used(self):
        with override_settings(DEBUG=True, BASE_DIR=self.folder / "missing"):
            with self.assertRaisesMessage(EncryptionKeyError, "KAZI_RUN_AS"):
                TokenEncryption.get_key()
        self.assertIsNone(TokenEncryption._key)

    def test_the_containers_first_step_refuses_and_says_what_to_do(self):
        with override_settings(DEBUG=True, BASE_DIR=self.folder / "missing"):
            with self.assertRaises(SystemCheckError) as refused:
                call_command("prepare_database", skip_checks=False)
        self.assertIn("users.E001", str(refused.exception))
        self.assertIn('echo "KAZI_RUN_AS=$(id -u):$(id -g)" >> .env', str(refused.exception))

    def test_a_writable_folder_passes_and_keeps_the_key(self):
        with override_settings(DEBUG=True, BASE_DIR=self.folder):
            self.assertEqual(encryption_key_is_kept(None), [])
        self.assertEqual((self.folder / ".encryption.key").read_text().encode(), TokenEncryption._key)

    def test_nothing_is_written_when_a_key_is_set_or_in_production(self):
        with override_settings(DEBUG=False, BASE_DIR=self.folder):
            self.assertEqual(encryption_key_is_kept(None), [])
        os.environ["ENCRYPTION_KEY"] = "set-by-the-person"
        with override_settings(DEBUG=True, BASE_DIR=self.folder):
            self.assertEqual(encryption_key_is_kept(None), [])
        self.assertEqual(list(self.folder.iterdir()), [])

    @skipIf(HAS_DOTENV, "a .env provides DJANGO_SECRET_KEY")
    def test_a_login_key_that_cannot_be_saved_stops_the_start(self):
        env = {**os.environ, "DJANGO_DEBUG": "1", "DJANGO_DEV_SECRET_KEY_FILE": str(self.folder / "missing" / "key")}
        env.pop("DJANGO_SECRET_KEY", None)
        proc = subprocess.run(  # nosec B603 — fixed argv
            [sys.executable, "manage.py", "check"], cwd=BACKEND_DIR, env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("cannot save its generated DJANGO_SECRET_KEY", proc.stderr)


class ComposeUserTests(SimpleTestCase):
    def test_every_container_that_writes_into_the_folder_can_run_as_its_owner(self):
        for file in ("docker-compose.yml", "docker-compose.oci.yml"):
            services = yaml.safe_load((REPO_ROOT / file).read_text(encoding="utf-8"))["services"]
            mounted = {name: service.get("user") for name, service in services.items()
                       if any(volume.startswith(".:/app") for volume in service.get("volumes", []))}
            with self.subTest(file):
                self.assertEqual(mounted, dict.fromkeys(
                    ("web", "celery_worker", "celery_beat", "temporal_worker"), "${KAZI_RUN_AS:-}"))
