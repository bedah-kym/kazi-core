"""Messages on the Redis channel layer are encrypted, and production refuses to start without a key."""
import json
import os
import subprocess  # nosec B404 - test infra spawns python with fixed argv
import sys
from pathlib import Path
from unittest import TestCase, skipIf

from channels_redis.core import RedisChannelLayer
from cryptography.fernet import InvalidToken
from django.core.exceptions import ImproperlyConfigured

from Backend.channel_layer import KEYS_ENV, redis_channel_layers

BACKEND_DIR = Path(__file__).resolve().parents[1]
REDIS_URL = "redis://127.0.0.1:1/0"
KEY_A = "a" * 40
KEY_B = "b" * 40
SECRET_TEXT = "plain-chat-text-6620"  # nosec B105 - chat text fixture, not a password
MESSAGE = {"type": "stream_v2", "frames": [{"type": "message.created", "message": {"content": SECRET_TEXT}}]}

_PROBE = (
    "import json, sys\n"
    "sys.path.insert(0, '.')\n"
    "from Backend import settings\n"
    "print('BACKEND=' + settings.CHANNEL_LAYERS['default']['BACKEND'])\n"
    "print('CONFIG=' + json.dumps(settings.CHANNEL_LAYERS['default'].get('CONFIG', {})"
    ".get('symmetric_encryption_keys')))\n"
)


def _layer(config):
    return RedisChannelLayer(**config["default"]["CONFIG"])


class RedisChannelLayersTests(TestCase):
    def test_production_refuses_to_start_without_a_key(self):
        for raw in (None, "", " , "):
            with self.subTest(raw=raw), self.assertRaises(ImproperlyConfigured) as caught:
                redis_channel_layers(REDIS_URL, raw, debug=False)
            self.assertIn(KEYS_ENV, str(caught.exception))

    def test_a_short_key_is_refused_in_every_mode(self):
        for debug in (False, True):
            with self.subTest(debug=debug), self.assertRaises(ImproperlyConfigured) as caught:
                redis_channel_layers(REDIS_URL, KEY_A + ",short", debug=debug)
            self.assertNotIn("short", str(caught.exception))
            self.assertNotIn(KEY_A, str(caught.exception))

    def test_every_key_reaches_the_layer_the_first_one_encrypting(self):
        layers = redis_channel_layers(REDIS_URL, f" {KEY_A} , {KEY_B} ", debug=False)
        self.assertEqual(layers["default"]["CONFIG"]["symmetric_encryption_keys"], [KEY_A, KEY_B])
        self.assertEqual(layers["default"]["BACKEND"], "channels_redis.core.RedisChannelLayer")
        self.assertEqual(
            layers["default"]["CONFIG"]["hosts"], [{"address": REDIS_URL, "socket_timeout": None}],
        )
        old_only = _layer(redis_channel_layers(REDIS_URL, KEY_B, debug=False))
        new_only = _layer(redis_channel_layers(REDIS_URL, KEY_A, debug=False))
        self.assertEqual(new_only.deserialize(_layer(layers).serialize(MESSAGE)), MESSAGE)
        self.assertEqual(_layer(layers).deserialize(old_only.serialize(MESSAGE)), MESSAGE)

    def test_debug_without_a_key_runs_unencrypted_and_says_so(self):
        with self.assertLogs("Backend.channel_layer", level="WARNING") as logs:
            layers = redis_channel_layers(REDIS_URL, "", debug=True)
        self.assertNotIn("symmetric_encryption_keys", layers["default"]["CONFIG"])
        self.assertIn(KEYS_ENV, logs.output[0])

    def test_a_message_on_the_wire_is_encrypted_and_only_its_key_reads_it(self):
        layer = _layer(redis_channel_layers(REDIS_URL, KEY_A, debug=False))
        wire = layer.serialize(MESSAGE)
        self.assertNotIn(SECRET_TEXT.encode(), wire)
        self.assertEqual(layer.deserialize(wire), MESSAGE)
        stranger = _layer(redis_channel_layers(REDIS_URL, KEY_B, debug=False))
        with self.assertRaises(InvalidToken):
            stranger.deserialize(wire)


@skipIf((BACKEND_DIR.parent / ".env").exists(), "a checkout .env overrides the probe's environment")
class SettingsUseTheEncryptedLayerTests(TestCase):
    def _settings(self, **extra):
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("DJANGO_", "REDIS_", "KAZI_", "CHANNEL_LAYER_", "DATABASE_"))
        }
        env.update({
            "DJANGO_DEBUG": "False",
            "DJANGO_SECRET_KEY": "fake-test-key",  # nosec B105 - fake test secret
            "DJANGO_ALLOWED_HOSTS": "example.com",
            "DJANGO_CSRF_TRUSTED_ORIGINS": "https://example.com",
            "REDIS_URL": REDIS_URL,
            **extra,
        })
        return subprocess.run(  # nosec B603 - fixed argv, no shell
            [sys.executable, "-c", _PROBE], env=env, capture_output=True, text=True,
            cwd=str(BACKEND_DIR), timeout=120,
        )

    def test_production_settings_refuse_to_load_without_a_key(self):
        proc = self._settings()
        self.assertNotEqual(proc.returncode, 0, proc.stdout[-500:])
        self.assertIn("ImproperlyConfigured", proc.stderr)
        self.assertIn(KEYS_ENV, proc.stderr)

    def test_production_settings_carry_the_key_to_the_layer(self):
        proc = self._settings(**{KEYS_ENV: KEY_A})
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        line = [entry for entry in proc.stdout.splitlines() if entry.startswith("CONFIG=")]
        self.assertEqual(line, ["CONFIG=" + json.dumps([KEY_A])])

    def test_lite_settings_keep_the_in_memory_layer_and_need_no_key(self):
        proc = self._settings(KAZI_LITE_PROFILE="1")
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        lines = [entry for entry in proc.stdout.splitlines() if entry.startswith(("BACKEND=", "CONFIG="))]
        self.assertEqual(lines, ["BACKEND=channels.layers.InMemoryChannelLayer", "CONFIG=null"])
