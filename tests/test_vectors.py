"""docs/test-vectors.json is the contract with kamu-app: it must match the code."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kamu.approvals.signing import approval_message, control_message, verify
from kamu.protocol.canonical import CanonicalError, action_hash, canonical_json, strict_loads

from .vectors_gen import OUT, render

VECTORS = json.loads(Path(OUT).read_text())


def test_file_is_up_to_date() -> None:
    assert Path(OUT).read_text() == render(), "run: uv run python -m tests.vectors_gen --write"


@pytest.mark.parametrize("v", VECTORS["canonical_json"]["valid"], ids=lambda v: v["name"])
def test_canonical_valid(v: dict[str, str]) -> None:
    value = strict_loads(v["input"])
    assert canonical_json(value) == v["canonical"]
    assert action_hash(value) == v["sha256"]
    # Canonical form is a fixed point.
    assert canonical_json(strict_loads(v["canonical"])) == v["canonical"]


@pytest.mark.parametrize("v", VECTORS["canonical_json"]["invalid"], ids=lambda v: v["name"])
def test_canonical_invalid(v: dict[str, str]) -> None:
    with pytest.raises((CanonicalError, ValueError)):
        canonical_json(strict_loads(v["input"]))


@pytest.mark.parametrize("v", VECTORS["approvals"], ids=lambda v: v["name"])
def test_approval_vectors(v: dict[str, object]) -> None:
    keys = VECTORS["keys"]
    # Verifier computes the hash of the action it holds, then the message.
    h = action_hash(v["action"])
    assert h == v["action_hash"]
    msg = approval_message(str(v["approval_id"]), h, str(v["decision"]), int(v["timestamp"]))  # type: ignore[call-overload]
    ok = verify(keys["approval_key"], msg, str(v["signature"]))
    assert ok is v["valid"]
    if v["valid"]:
        assert msg.decode() == v["message"]


@pytest.mark.parametrize("v", VECTORS["control"], ids=lambda v: v["name"])
def test_control_vectors(v: dict[str, object]) -> None:
    msg = control_message(str(v["verb"]), str(v["target"]), int(v["timestamp"]), str(v["nonce"]))  # type: ignore[call-overload]
    assert msg.decode() == v["message"]
    assert verify(VECTORS["keys"]["approval_key"], msg, str(v["signature"])) is v["valid"]


def test_float_rejected_directly() -> None:
    with pytest.raises(CanonicalError):
        canonical_json({"a": 1.0})
    with pytest.raises(CanonicalError):
        canonical_json({"a": float("nan")})
    with pytest.raises(CanonicalError):
        canonical_json({1: "x"})


def test_bool_is_not_int() -> None:
    assert canonical_json([True, False, 1, 0]) == "[true,false,1,0]"


def test_verify_never_raises_on_garbage() -> None:
    k = VECTORS["keys"]["approval_key"]
    for sig in ["", "!!!", "AAAA", "A" * 88, "=" * 4]:
        assert verify(k, b"x", sig) is False
    assert verify("not-a-key", b"x", VECTORS["approvals"][0]["signature"]) is False
