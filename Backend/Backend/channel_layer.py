"""The Redis channel layer's settings: every message on it is encrypted with keys Redis never sees."""
import logging

from django.core.exceptions import ImproperlyConfigured

logger = logging.getLogger(__name__)

KEYS_ENV = "CHANNEL_LAYER_ENCRYPTION_KEYS"
MIN_KEY_LENGTH = 32


def encryption_keys(raw):
    """Comma-separated keys: the first encrypts, every one decrypts (for rotation)."""
    return [key.strip() for key in (raw or "").split(",") if key.strip()]


def redis_channel_layers(redis_url, raw_keys, *, debug):
    """``CHANNEL_LAYERS`` for Redis. Without a key, production refuses to start and DEBUG warns."""
    keys = encryption_keys(raw_keys)
    if any(len(key) < MIN_KEY_LENGTH for key in keys):
        raise ImproperlyConfigured(f"Every key in {KEYS_ENV} must be at least {MIN_KEY_LENGTH} characters.")
    if not keys and not debug:
        raise ImproperlyConfigured(
            f"{KEYS_ENV} is required: the channel layer uses Redis and DEBUG is off, "
            "so chat messages on it must be encrypted."
        )
    config = {
        "hosts": [
            {
                "address": redis_url,
                # redis-py 8.0.0 defaults socket_timeout to 5s, which
                # collides with channels_redis's 5s bzpopmin poll and
                # tears down otherwise-idle WebSockets. None restores the
                # pre-8.0 behaviour; bzpopmin still returns on its own
                # 5s poll without raising.
                "socket_timeout": None,
            }
        ],
    }
    if keys:
        config["symmetric_encryption_keys"] = keys
    else:
        logger.warning("%s is not set: the Redis channel layer is unencrypted (DEBUG only).", KEYS_ENV)
    return {"default": {"BACKEND": "channels_redis.core.RedisChannelLayer", "CONFIG": config}}
