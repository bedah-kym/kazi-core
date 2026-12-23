"""Refuse to start when the generated encryption key cannot be kept (#528)."""
import os

from django.conf import settings
from django.core.checks import Error, register

from users.encryption import EncryptionKeyError, TokenEncryption


@register()
def encryption_key_is_kept(app_configs, **kwargs):
    if not settings.DEBUG or os.environ.get("ENCRYPTION_KEY"):
        return []
    try:
        TokenEncryption.get_key()
    except EncryptionKeyError as exc:
        return [Error(str(exc), id="users.E001")]
    return []
