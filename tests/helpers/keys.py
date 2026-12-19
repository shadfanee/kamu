"""Throwaway device keys, registries and signatures for tests only.

kamu itself never signs approvals; only paired devices do. This module lives
under tests/ and is not shipped.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from kamu.approvals.signing import approval_message, control_message, public_key_b64

_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def key_from_seed(seed: str) -> ec.EllipticCurvePrivateKey:
    """A deterministic P-256 key from a label (test vectors only)."""
    scalar = int.from_bytes(hashlib.sha256(seed.encode()).digest(), "big") % (_N - 1) + 1
    return ec.derive_private_key(scalar, ec.SECP256R1())


def private_scalar_hex(key: ec.EllipticCurvePrivateKey) -> str:
    return f"{key.private_numbers().private_value:064x}"


def sign(key: ec.EllipticCurvePrivateKey, message: bytes, *, deterministic: bool = True) -> str:
    der = key.sign(message, ec.ECDSA(hashes.SHA256(), deterministic_signing=deterministic))
    r, s = decode_dss_signature(der)
    return base64.b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode()


@dataclass
class TestDevice:
    __test__ = False
    device_id: str
    device_key: ec.EllipticCurvePrivateKey
    approval_key: ec.EllipticCurvePrivateKey
    revoked: bool = False

    @classmethod
    def new(cls, device_id: str = "test-phone", *, seed: str | None = None, revoked: bool = False) -> TestDevice:
        if seed is None:
            return cls(
                device_id, ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1()), revoked
            )
        return cls(device_id, key_from_seed(seed + "/device"), key_from_seed(seed + "/approval"), revoked)

    def entry(self) -> dict[str, object]:
        return {
            "device_id": self.device_id,
            "name": f"{self.device_id} (test)",
            "device_key": public_key_b64(self.device_key.public_key()),
            "approval_key": public_key_b64(self.approval_key.public_key()),
            "revoked": self.revoked,
        }

    def sign_approval(
        self, approval_id: str, action_hash: str, decision: str, timestamp: int, *, with_device_key: bool = False
    ) -> str:
        key = self.device_key if with_device_key else self.approval_key
        return sign(key, approval_message(approval_id, action_hash, decision, timestamp))

    def sign_control(self, verb: str, target: str, timestamp: int, nonce: str) -> str:
        return sign(self.approval_key, control_message(verb, target, timestamp, nonce))


def write_registry(path: Path, devices: list[TestDevice]) -> Path:
    path.write_text(json.dumps({"version": 1, "devices": [d.entry() for d in devices]}, indent=2))
    return path
