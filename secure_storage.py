"""Authenticated encryption helpers for SI-1 persisted content."""

from __future__ import annotations

import base64
import binascii
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


ENCRYPTED_PREFIX = b"SI1ENC1:"
_NONCE_BYTES = 12
_KEY_BYTES = 32


class StorageEncryptionError(Exception):
    """Base error for encrypted-storage key and authentication failures."""


class StorageKeyUnavailable(StorageEncryptionError):
    """Raised when ciphertext is read without a configured key."""


class StorageAuthenticationError(StorageEncryptionError):
    """Raised when ciphertext is malformed or fails authentication."""


def parse_encryption_key(value: str | bytes | None) -> bytes | None:
    """Parse a base64url-encoded AES-256 key; never derive or invent one."""
    if value is None or value == "":
        return None
    if isinstance(value, bytes):
        key = value
    else:
        encoded = value.encode("ascii")
        encoded += b"=" * (-len(encoded) % 4)
        try:
            key = base64.b64decode(encoded, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError) as error:
            raise ValueError("SI1_ENCRYPTION_KEY must be base64url-encoded") from error
    if len(key) != _KEY_BYTES:
        raise ValueError("SI1_ENCRYPTION_KEY must decode to exactly 32 bytes")
    return key


class StorageCipher:
    """AES-256-GCM envelope cipher using a caller-provisioned 32-byte key."""

    def __init__(self, key: str | bytes) -> None:
        parsed_key = parse_encryption_key(key)
        if parsed_key is None:
            raise ValueError("An encryption key is required")
        self._aes = AESGCM(parsed_key)

    def encrypt(self, plaintext: bytes) -> bytes:
        nonce = os.urandom(_NONCE_BYTES)
        ciphertext = self._aes.encrypt(nonce, plaintext, ENCRYPTED_PREFIX)
        encoded = base64.urlsafe_b64encode(nonce + ciphertext).rstrip(b"=")
        return ENCRYPTED_PREFIX + encoded

    def decrypt(self, envelope: bytes) -> bytes:
        if not envelope.startswith(ENCRYPTED_PREFIX):
            raise StorageAuthenticationError("Encrypted storage prefix is missing")
        encoded = envelope[len(ENCRYPTED_PREFIX):]
        encoded += b"=" * (-len(encoded) % 4)
        try:
            payload = base64.b64decode(encoded, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError) as error:
            raise StorageAuthenticationError("Encrypted storage envelope is malformed") from error
        if len(payload) <= _NONCE_BYTES:
            raise StorageAuthenticationError("Encrypted storage envelope is truncated")
        try:
            return self._aes.decrypt(
                payload[:_NONCE_BYTES],
                payload[_NONCE_BYTES:],
                ENCRYPTED_PREFIX,
            )
        except InvalidTag as error:
            raise StorageAuthenticationError(
                "Encrypted storage authentication failed (wrong key or modified data)"
            ) from error

    def encrypt_text(self, plaintext: str) -> str:
        return self.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt_text(self, envelope: str) -> str:
        return self.decrypt(envelope.encode("ascii")).decode("utf-8")
