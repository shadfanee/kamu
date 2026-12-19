from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from kamu.protocol.messages import (
    INBOUND,
    ApprovalDecision,
    ApprovalRequest,
    Error,
    Status,
    ToolsStatus,
    UserMessage,
    encode,
)


def parse(obj: dict[str, object]) -> object:
    return INBOUND.validate_json(json.dumps(obj))


def test_user_message() -> None:
    m = parse(
        {
            "type": "user_message",
            "conversation_id": "c1",
            "message_id": "m1",
            "device_id": "cli",
            "text": "hi",
            "future": 1,
        }
    )
    assert isinstance(m, UserMessage) and m.text == "hi"


@pytest.mark.parametrize(
    "obj",
    [
        {"type": "user_message", "conversation_id": "c1", "message_id": "m1", "device_id": "d", "text": ""},
        {"type": "user_message", "conversation_id": "c 1", "message_id": "m1", "device_id": "d", "text": "x"},
        {"type": "user_message", "conversation_id": "c1", "message_id": 5, "device_id": "d", "text": "x"},
        {
            "type": "approval_decision",
            "approval_id": "a1",
            "device_id": "d",
            "decision": "yes",
            "action_hash": "0" * 64,
            "timestamp": 1,
            "signature": "x",
        },
        {
            "type": "approval_decision",
            "approval_id": "a1",
            "device_id": "d",
            "decision": "approve",
            "action_hash": "Z" * 64,
            "timestamp": 1,
            "signature": "x",
        },
        {
            "type": "approval_decision",
            "approval_id": "a1",
            "device_id": "d",
            "decision": "approve",
            "action_hash": "0" * 64,
            "timestamp": "1",
            "signature": "x",
        },
        {"type": "launch_missiles"},
        {"no_type": True},
    ],
)
def test_rejects(obj: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        parse(obj)


def test_approval_decision() -> None:
    m = parse(
        {
            "type": "approval_decision",
            "approval_id": "apr_1",
            "device_id": "phone",
            "decision": "deny",
            "action_hash": "a" * 64,
            "timestamp": 1767225600,
            "signature": "abc",
        }
    )
    assert isinstance(m, ApprovalDecision) and m.decision == "deny"


def test_encode_is_one_line() -> None:
    line = encode(Error(code="bad_request", detail="a\nb"))
    assert line.endswith(b"\n") and line.count(b"\n") == 1
    assert json.loads(line) == {"type": "error", "code": "bad_request", "detail": "a\nb"}


def test_status_extra_keys() -> None:
    s = Status(model="asleep", tools=ToolsStatus(stopped=False, health={}, servers={}), mail={"state": "ok"})  # type: ignore[call-arg]
    assert json.loads(encode(s))["mail"] == {"state": "ok"}


def test_approval_request_draft() -> None:
    a = ApprovalRequest(
        approval_id="d1",
        summary="Draft",
        action={"tool": "kamu.draft_reply", "arguments": {}},
        tier="draft",
        expires_at=1,
    )
    assert json.loads(encode(a))["tier"] == "draft"
