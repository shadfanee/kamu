"""Encryption of private memory notes at rest (AES-256-GCM).

The key is a systemd credential that only the gateway unit loads
(``memory.key_credential``). This protects the notes in the state database,
its backups and copies of the disk. It does not protect them from a
compromised gateway, which holds the key while it runs.
"""

from __future__ import annotations

import base64
import binascii
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_AAD = b"kamu-memory-note-v1"
_PREFIX = "v1:"


class SealError(ValueError):
    pass


def parse_key(text: str) -> bytes:
    """A 32-byte key written as 64 hex digits or as base64."""
    value = text.strip()
    try:
        raw = bytes.fromhex(value) if len(value) == 64 else base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise SealError("the memory key must be 32 bytes, as 64 hex digits or base64") from None
    if len(raw) != 32:
        raise SealError(f"the memory key must be 32 bytes (got {len(raw)})")
    return raw


class NoteKey:
    __slots__ = ("_aead",)

    def __init__(self, raw: bytes) -> None:
        if len(raw) != 32:
            raise SealError("the memory key must be 32 bytes")
        self._aead = AESGCM(raw)

    @classmethod
    def from_secret(cls, text: str) -> NoteKey:
        return cls(parse_key(text))

    def seal(self, plain: str) -> str:
        nonce = os.urandom(12)
        ct = self._aead.encrypt(nonce, plain.encode("utf-8"), _AAD)
        return _PREFIX + base64.b64encode(nonce + ct).decode("ascii")

    def open(self, token: str) -> str:
        if not token.startswith(_PREFIX):
            raise SealError("not a sealed note")
        try:
            blob = base64.b64decode(token[len(_PREFIX) :], validate=True)
            return self._aead.decrypt(blob[:12], blob[12:], _AAD).decode("utf-8")
        except (ValueError, binascii.Error, InvalidTag):
            raise SealError("the note can't be decrypted with this key") from None

    def __repr__(self) -> str:
        return "NoteKey(<redacted>)"
