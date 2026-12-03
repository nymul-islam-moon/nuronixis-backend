"""Encryption at rest for third-party credentials (Meta page tokens, app secrets).

Values are Fernet-encrypted (AES-128-CBC + HMAC-SHA256) with the key in
META_CREDENTIALS_KEY and stored as "enc:v1:<token>". Rows written before the
key existed stay readable as plain text until they are re-saved or converted
with `python -m app.scripts.encrypt_meta_credentials`.

Without META_CREDENTIALS_KEY values are stored as plain text (a warning is
logged once) so a fresh setup keeps working; set the key in production.
"""
import logging
import os
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.types import Text, TypeDecorator

logger = logging.getLogger(__name__)
PREFIX = "enc:v1:"


@lru_cache(maxsize=1)
def _fernet() -> Fernet | None:
    key = os.getenv("META_CREDENTIALS_KEY", "").strip()
    if not key:
        logger.warning("META_CREDENTIALS_KEY is not set — Meta credentials are stored unencrypted.")
        return None
    return Fernet(key.encode())


def encryption_available() -> bool:
    """True when META_CREDENTIALS_KEY is set, so a value saved now is really encrypted."""
    return _fernet() is not None


def is_encrypted(value: str | None) -> bool:
    return bool(value) and value.startswith(PREFIX)


def encrypt(value: str | None) -> str | None:
    if value is None or value == "" or is_encrypted(value):
        return value
    f = _fernet()
    if f is None:
        return value
    return PREFIX + f.encrypt(value.encode()).decode()


def decrypt(value: str | None) -> str | None:
    if not is_encrypted(value):
        return value
    f = _fernet()
    if f is None:
        raise RuntimeError("Stored Meta credentials are encrypted but META_CREDENTIALS_KEY is not set.")
    try:
        return f.decrypt(value[len(PREFIX):].encode()).decode()
    except InvalidToken as exc:
        raise RuntimeError("Could not decrypt Meta credentials — META_CREDENTIALS_KEY does not match.") from exc


class EncryptedText(TypeDecorator):
    """Text column that is encrypted on write and decrypted on read."""
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return encrypt(value)

    def process_result_value(self, value, dialect):
        return decrypt(value)
