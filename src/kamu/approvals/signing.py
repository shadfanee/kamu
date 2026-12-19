"""P-256 ECDSA signatures from paired devices. See docs/protocol.md.

Encodings (shared with kamu-app):

* Public keys: standard base64 (RFC 4648 section 4, with padding) of the
  65-byte uncompressed X9.63 point ``04 || X || Y``.
* Signatures: standard base64 of the 64-byte raw ``r || s`` (each 32 bytes,
  big-endian), ECDSA over SHA-256 of the UTF-8 message.
* Approval message: ``approve|<approval_id>|<action_hash>|<decision>|<timestamp>``.
* Control message: ``control|<verb>|<target>|<timestamp>|<nonce>``.
"""

from __future__ import annotations

import base64
import binascii
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

APPROVAL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
VERB_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
TARGET_RE = re.compile(r"^[A-Za-z0-9@._-]{0,200}$")
DECISIONS = ("approve", "deny")


class SignatureFormatError(ValueError):
    pass


def b64decode_strict(s: str) -> bytes:
    try:
        return base64.b64decode(s.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError) as e:
        raise SignatureFormatError("not valid standard base64") from e


def load_public_key(b64: str) -> ec.EllipticCurvePublicKey:
    raw = b64decode_strict(b64)
    if len(raw) != 65 or raw[0] != 0x04:
        raise SignatureFormatError("public key must be a 65-byte uncompressed P-256 point")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError as e:
        raise SignatureFormatError("public key is not a point on P-256") from e


def public_key_b64(key: ec.EllipticCurvePublicKey) -> str:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    return base64.b64encode(key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)).decode()


def approval_message(approval_id: str, action_hash: str, decision: str, timestamp: int) -> bytes:
    if not APPROVAL_ID_RE.fullmatch(approval_id):
        raise SignatureFormatError("bad approval_id")
    if not HASH_RE.fullmatch(action_hash):
        raise SignatureFormatError("action_hash must be 64 lowercase hex characters")
    if decision not in DECISIONS:
        raise SignatureFormatError("decision must be 'approve' or 'deny'")
    if isinstance(timestamp, bool) or not isinstance(timestamp, int) or timestamp < 0:
        raise SignatureFormatError("timestamp must be a non-negative integer")
    return f"approve|{approval_id}|{action_hash}|{decision}|{timestamp}".encode()


def control_message(verb: str, target: str, timestamp: int, nonce: str) -> bytes:
    if not VERB_RE.fullmatch(verb):
        raise SignatureFormatError("bad verb")
    if not TARGET_RE.fullmatch(target):
        raise SignatureFormatError("bad target")
    if not NONCE_RE.fullmatch(nonce):
        raise SignatureFormatError("bad nonce")
    if isinstance(timestamp, bool) or not isinstance(timestamp, int) or timestamp < 0:
        raise SignatureFormatError("timestamp must be a non-negative integer")
    return f"control|{verb}|{target}|{timestamp}|{nonce}".encode()


def verify(public_key_b64_: str, message: bytes, signature_b64: str) -> bool:
    """True only for a valid signature. Malformed input is False, never an exception."""
    try:
        key = load_public_key(public_key_b64_)
        raw = b64decode_strict(signature_b64)
    except SignatureFormatError:
        return False
    if len(raw) != 64:
        return False
    r = int.from_bytes(raw[:32], "big")
    s = int.from_bytes(raw[32:], "big")
    if r == 0 or s == 0:
        return False
    try:
        key.verify(encode_dss_signature(r, s), message, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        return False
    return True
