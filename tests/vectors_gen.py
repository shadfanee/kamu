"""Generate docs/test-vectors.json (shared with kamu-app).

    uv run python -m tests.vectors_gen --write

Signatures use RFC 6979 deterministic ECDSA so the file is reproducible.
Verifiers must accept any valid ECDSA signature, not only deterministic ones.
"""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from kamu.approvals.signing import approval_message, control_message, public_key_b64
from kamu.protocol.canonical import action_hash, canonical_json
from tests.helpers.keys import TestDevice, key_from_seed, private_scalar_hex, sign

OUT = Path(__file__).resolve().parent.parent / "docs" / "test-vectors.json"

CANONICAL_OK: list[tuple[str, str]] = [
    ("empty object", "{}"),
    ("key order", '{"b":1,"a":2,"A":3,"_":4}'),
    (
        "nested",
        '{"tool":"mail.set_flag","arguments":{"message_id":"m1","flag":"done","extra":[1,2,{"z":null,"y":true}]}}',
    ),
    ("whitespace removed", '{ "a" : [ 1 , 2 ] ,\n "b" : false }'),
    (
        "escapes",
        '{"s":"quote \\" backslash \\\\ slash / tab \\t newline \\n cr \\r bs \\b ff \\f nul \\u0000 us \\u001f del \\u007f"}',
    ),
    ("non-ascii kept raw", '{"s":"caf\\u00e9 \\u65e5\\u672c \\ud83d\\ude00","\\u00e9":1,"z":2}'),
    ("integers", '{"neg":-42,"zero":0,"max":9007199254740991,"min":-9007199254740991}'),
    ("key order by code point", '{"\\u00e9":1,"z":2,"Z":3,"\\ud83d\\ude00":4,"\\uffff":5}'),
    ("unicode unescaped in input", '{"s":"Ωmega ✓"}'),
]

CANONICAL_BAD: list[tuple[str, str]] = [
    ("float", '{"a":1.5}'),
    ("exponent", '{"a":1e3}'),
    ("integer too large", '{"a":9007199254740992}'),
    ("duplicate key", '{"a":1,"a":2}'),
    ("lone surrogate", '{"a":"\\ud800"}'),
]


def generate() -> dict[str, Any]:
    from kamu.protocol.canonical import CanonicalError, strict_loads

    canonical = []
    for name, text in CANONICAL_OK:
        value = strict_loads(text)
        c = canonical_json(value)
        canonical.append({"name": name, "input": text, "canonical": c, "sha256": action_hash(value)})
    invalid = []
    for name, text in CANONICAL_BAD:
        try:
            canonical_json(strict_loads(text))
        except (CanonicalError, ValueError):
            invalid.append({"name": name, "input": text})
        else:  # pragma: no cover - generator self-check
            raise AssertionError(f"{name} should be rejected")

    dev = TestDevice.new("vector-phone", seed="kamu test vectors v1")
    other = key_from_seed("kamu test vectors v1/unregistered")
    action = {"tool": "mail.set_flag", "arguments": {"message_id": "m1", "flag": "done"}}
    h = action_hash(action)
    aid = "apr_0123456789abcdef"
    ts = 1767225600  # 2026-01-01T00:00:00Z

    def approval(
        name: str,
        valid: bool,
        *,
        decision: str = "approve",
        key: Any = None,
        act: Any = None,
        msg_override: bytes | None = None,
        sig_override: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        a = act if act is not None else action
        ah = action_hash(a)
        msg = approval_message(aid, h, decision, ts)
        sig = sig_override or sign(key or dev.approval_key, msg_override or msg)
        out: dict[str, Any] = {
            "name": name,
            "approval_id": aid,
            "action": a,
            "action_hash": ah,
            "decision": decision,
            "timestamp": ts,
            "message": msg.decode(),
            "signature": sig,
            "valid": valid,
        }
        if note:
            out["note"] = note
        return out

    der = dev.approval_key.sign(
        approval_message(aid, h, "approve", ts), ec.ECDSA(hashes.SHA256(), deterministic_signing=True)
    )
    der_sig = base64.b64encode(der).decode()
    approvals = [
        approval("valid approve", True),
        approval("valid deny", True, decision="deny"),
        approval("signed with the device key instead of the approval key", False, key=dev.device_key),
        approval("signed by an unregistered key", False, key=other),
        approval(
            "action tampered after signing",
            False,
            act={"tool": "mail.set_flag", "arguments": {"message_id": "m2", "flag": "done"}},
            note="action_hash of the shown action differs from the hash in the signed message",
        ),
        approval(
            "signature over a different decision",
            False,
            msg_override=approval_message(aid, h, "deny", ts),
            note="message says approve, signature is over deny",
        ),
        approval("DER signature encoding (must be raw r||s)", False, sig_override=der_sig),
    ]
    cnonce = "n0nce-0123456789abcdef"
    cmsg = control_message("restart", "kamu.service", ts, cnonce)
    control = [
        {
            "name": "valid restart",
            "verb": "restart",
            "target": "kamu.service",
            "timestamp": ts,
            "nonce": cnonce,
            "message": cmsg.decode(),
            "signature": sign(dev.approval_key, cmsg),
            "valid": True,
        },
        {
            "name": "approval signature replayed as control",
            "verb": "restart",
            "target": "kamu.service",
            "timestamp": ts,
            "nonce": cnonce,
            "message": cmsg.decode(),
            "signature": approvals[0]["signature"],
            "valid": False,
        },
    ]
    return {
        "description": "Kamu test vectors: canonical JSON, action hashes, approval and control signatures. "
        "TEST KEYS ONLY. Never register these keys on a real device.",
        "version": 1,
        "canonical_json": {"valid": canonical, "invalid": invalid},
        "keys": {
            "curve": "P-256",
            "device_id": dev.device_id,
            "approval_key_private_scalar_hex": private_scalar_hex(dev.approval_key),
            "approval_key": public_key_b64(dev.approval_key.public_key()),
            "device_key_private_scalar_hex": private_scalar_hex(dev.device_key),
            "device_key": public_key_b64(dev.device_key.public_key()),
            "encoding": "public keys: base64 of 65-byte uncompressed X9.63 point; signatures: base64 of 64-byte raw r||s",
        },
        "approvals": approvals,
        "control": control,
    }


def render() -> str:
    return json.dumps(generate(), indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    if a.write:
        OUT.write_text(render(), encoding="utf-8")
        print(f"wrote {OUT}")
    else:
        print(render())
