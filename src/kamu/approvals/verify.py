"""Verify an approval decision independently of whoever relayed it.

The gateway runs exactly the stored action of a pending approval, never
anything the model regenerates, and only after every check here passes.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from kamu.approvals.registry import DeviceRegistry
from kamu.approvals.signing import (
    DECISIONS,
    HASH_RE,
    SignatureFormatError,
    approval_message,
    verify,
)
from kamu.protocol.canonical import action_hash


class Rejection(StrEnum):
    UNKNOWN_APPROVAL = "unknown_approval"
    NOT_DECIDABLE = "not_decidable"  # e.g. a draft card
    ALREADY_DECIDED = "already_decided"
    EXPIRED = "expired"
    UNKNOWN_DEVICE = "unknown_device"
    REVOKED_DEVICE = "revoked_device"
    HASH_MISMATCH = "hash_mismatch"
    BAD_DECISION = "bad_decision"
    TIMESTAMP_WINDOW = "timestamp_out_of_window"
    BAD_SIGNATURE = "bad_signature"
    MALFORMED = "malformed"


class ApprovalRejected(Exception):
    def __init__(self, reason: Rejection) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True)
class PendingApproval:
    approval_id: str
    action: dict[str, Any]
    tier: str  # "act" is decidable; "draft" is not
    expires_at: int
    decided: bool = False

    @property
    def action_hash(self) -> str:
        return action_hash(self.action)


@dataclass(frozen=True)
class Decision:
    approval_id: str
    device_id: str
    decision: str
    action_hash: str
    timestamp: int
    signature: str


def verify_decision(
    pending: PendingApproval | None,
    d: Decision,
    registry: DeviceRegistry,
    now: int,
    clock_skew: int,
) -> str:
    """Return the verified decision ("approve" or "deny") or raise ApprovalRejected.

    Order matters only for which reason is reported; every check must pass.
    """
    if pending is None or pending.approval_id != d.approval_id:
        raise ApprovalRejected(Rejection.UNKNOWN_APPROVAL)
    if pending.tier != "act":
        raise ApprovalRejected(Rejection.NOT_DECIDABLE)
    if pending.decided:
        raise ApprovalRejected(Rejection.ALREADY_DECIDED)
    if now > pending.expires_at:
        raise ApprovalRejected(Rejection.EXPIRED)
    if d.decision not in DECISIONS:
        raise ApprovalRejected(Rejection.BAD_DECISION)
    if not isinstance(d.action_hash, str) or not HASH_RE.fullmatch(d.action_hash):
        raise ApprovalRejected(Rejection.MALFORMED)
    device = registry.get(d.device_id)
    if device is None:
        raise ApprovalRejected(Rejection.UNKNOWN_DEVICE)
    if device.revoked:
        raise ApprovalRejected(Rejection.REVOKED_DEVICE)
    if d.action_hash != pending.action_hash:
        raise ApprovalRejected(Rejection.HASH_MISMATCH)
    if isinstance(d.timestamp, bool) or not isinstance(d.timestamp, int):
        raise ApprovalRejected(Rejection.MALFORMED)
    if abs(now - d.timestamp) > clock_skew or d.timestamp > pending.expires_at:
        raise ApprovalRejected(Rejection.TIMESTAMP_WINDOW)
    try:
        msg = approval_message(d.approval_id, d.action_hash, d.decision, d.timestamp)
    except SignatureFormatError:
        raise ApprovalRejected(Rejection.MALFORMED) from None
    # Only the approval key counts. The device key is never accepted here.
    if not verify(device.approval_key, msg, d.signature):
        raise ApprovalRejected(Rejection.BAD_SIGNATURE)
    return d.decision


def verify_local_decision(
    pending: PendingApproval | None, approval_id: str, decision: str, a_hash: str, now: int
) -> str:
    """The same checks as verify_decision, minus device and signature: for a
    decision made at the machine itself (the CLI socket), when that is enabled."""
    if pending is None or pending.approval_id != approval_id:
        raise ApprovalRejected(Rejection.UNKNOWN_APPROVAL)
    if pending.tier != "act":
        raise ApprovalRejected(Rejection.NOT_DECIDABLE)
    if pending.decided:
        raise ApprovalRejected(Rejection.ALREADY_DECIDED)
    if now > pending.expires_at:
        raise ApprovalRejected(Rejection.EXPIRED)
    if decision not in DECISIONS:
        raise ApprovalRejected(Rejection.BAD_DECISION)
    if not isinstance(a_hash, str) or not HASH_RE.fullmatch(a_hash):
        raise ApprovalRejected(Rejection.MALFORMED)
    if a_hash != pending.action_hash:
        raise ApprovalRejected(Rejection.HASH_MISMATCH)
    return decision
