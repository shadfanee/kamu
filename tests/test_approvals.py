from __future__ import annotations

from pathlib import Path

import pytest

from kamu.approvals.registry import DeviceRegistry
from kamu.approvals.verify import ApprovalRejected, Decision, PendingApproval, Rejection, verify_decision

from .helpers.keys import TestDevice, write_registry

NOW = 1_800_000_000
ACTION = {"tool": "fake.set_flag", "arguments": {"message_id": "m1", "flag": "done"}}


@pytest.fixture
def phone() -> TestDevice:
    return TestDevice.new("phone")


@pytest.fixture
def registry(tmp_path: Path, phone: TestDevice) -> DeviceRegistry:
    revoked = TestDevice.new("old-phone", revoked=True)
    return DeviceRegistry(write_registry(tmp_path / "devices.json", [phone, revoked]))


def pending(**kw: object) -> PendingApproval:
    base: dict[str, object] = {"approval_id": "apr_test_0001", "action": ACTION, "tier": "act", "expires_at": NOW + 300}
    base.update(kw)
    return PendingApproval(**base)  # type: ignore[arg-type]


def decision(
    dev: TestDevice,
    p: PendingApproval,
    *,
    decision: str = "approve",
    ts: int = NOW,
    h: str | None = None,
    device_id: str | None = None,
    with_device_key: bool = False,
    sig: str | None = None,
) -> Decision:
    h = h or p.action_hash
    return Decision(
        approval_id=p.approval_id,
        device_id=device_id or dev.device_id,
        decision=decision,
        action_hash=h,
        timestamp=ts,
        signature=sig or dev.sign_approval(p.approval_id, h, decision, ts, with_device_key=with_device_key),
    )


def reject(p: PendingApproval | None, d: Decision, reg: DeviceRegistry, reason: Rejection) -> None:
    with pytest.raises(ApprovalRejected) as e:
        verify_decision(p, d, reg, NOW, 120)
    assert e.value.reason is reason


def test_valid_approve(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending()
    assert verify_decision(p, decision(phone, p), registry, NOW, 120) == "approve"


def test_valid_deny(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending()
    assert verify_decision(p, decision(phone, p, decision="deny"), registry, NOW, 120) == "deny"


def test_wrong_key(registry: DeviceRegistry) -> None:
    stranger = TestDevice.new("phone")  # same id, different keys
    p = pending()
    reject(p, decision(stranger, p), registry, Rejection.BAD_SIGNATURE)


def test_device_key_is_not_an_approval_key(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending()
    reject(p, decision(phone, p, with_device_key=True), registry, Rejection.BAD_SIGNATURE)


def test_tampered_action(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending()
    d = decision(phone, p)
    tampered = pending(action={"tool": "fake.set_flag", "arguments": {"message_id": "m2", "flag": "done"}})
    reject(tampered, d, registry, Rejection.HASH_MISMATCH)


def test_hash_signed_but_different_from_stored(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending()
    other_hash = "0" * 64
    reject(p, decision(phone, p, h=other_hash), registry, Rejection.HASH_MISMATCH)


def test_signature_over_other_decision(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending()
    deny_sig = phone.sign_approval(p.approval_id, p.action_hash, "deny", NOW)
    reject(p, decision(phone, p, decision="approve", sig=deny_sig), registry, Rejection.BAD_SIGNATURE)


def test_replay(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending()
    d = decision(phone, p)
    reject(pending(decided=True), d, registry, Rejection.ALREADY_DECIDED)


def test_replay_against_other_approval(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending()
    d = decision(phone, p)
    reject(pending(approval_id="apr_test_0002"), d, registry, Rejection.UNKNOWN_APPROVAL)


def test_expired(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending(expires_at=NOW - 1)
    reject(p, decision(phone, p, ts=NOW - 10), registry, Rejection.EXPIRED)


@pytest.mark.parametrize("ts", [NOW - 121, NOW + 121])
def test_timestamp_window(phone: TestDevice, registry: DeviceRegistry, ts: int) -> None:
    p = pending()
    reject(p, decision(phone, p, ts=ts), registry, Rejection.TIMESTAMP_WINDOW)


def test_timestamp_after_expiry(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending(expires_at=NOW + 10)
    reject(p, decision(phone, p, ts=NOW + 60), registry, Rejection.TIMESTAMP_WINDOW)


def test_revoked(registry: DeviceRegistry, tmp_path: Path) -> None:
    old = TestDevice.new("old-phone")
    p = pending()
    # Signed by whatever key: the device is revoked, so the signature is never even checked.
    reject(p, decision(old, p), registry, Rejection.REVOKED_DEVICE)


def test_unknown_device(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending()
    reject(p, decision(phone, p, device_id="tablet"), registry, Rejection.UNKNOWN_DEVICE)


def test_draft_not_decidable(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending(tier="draft")
    reject(p, decision(phone, p), registry, Rejection.NOT_DECIDABLE)


def test_unknown_approval(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending()
    reject(None, decision(phone, p), registry, Rejection.UNKNOWN_APPROVAL)


def test_bad_decision_value(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending()
    d = decision(phone, p)
    reject(
        p,
        Decision(d.approval_id, d.device_id, "maybe", d.action_hash, d.timestamp, d.signature),
        registry,
        Rejection.BAD_DECISION,
    )


def test_garbage_signature(phone: TestDevice, registry: DeviceRegistry) -> None:
    p = pending()
    reject(p, decision(phone, p, sig="not base64!"), registry, Rejection.BAD_SIGNATURE)


def test_missing_registry_fails_closed(phone: TestDevice, tmp_path: Path) -> None:
    p = pending()
    reject(p, decision(phone, p), DeviceRegistry(tmp_path / "missing.json"), Rejection.UNKNOWN_DEVICE)


def test_corrupt_registry_fails_closed(phone: TestDevice, tmp_path: Path) -> None:
    f = tmp_path / "devices.json"
    f.write_text("{not json")
    p = pending()
    reject(p, decision(phone, p), DeviceRegistry(f), Rejection.UNKNOWN_DEVICE)


def test_registry_rejects_same_key_for_both(tmp_path: Path, phone: TestDevice) -> None:
    import json

    entry = phone.entry()
    entry["device_key"] = entry["approval_key"]
    f = tmp_path / "devices.json"
    f.write_text(json.dumps({"version": 1, "devices": [entry]}))
    assert DeviceRegistry(f).get("phone") is None


def test_registry_reloads_on_change(tmp_path: Path, phone: TestDevice) -> None:
    f = write_registry(tmp_path / "devices.json", [phone])
    reg = DeviceRegistry(f)
    assert reg.get("phone") is not None
    phone.revoked = True
    write_registry(f, [phone])
    dev = reg.get("phone")
    assert dev is not None and dev.revoked
