from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from kamu.store.audit import AuditLog
from kamu.store.state import StateStore, StoredApproval


def test_context_budget_keeps_whole_exchanges(tmp_path: Path) -> None:
    s = StateStore(tmp_path / "s.db")
    for i in range(5):
        s.append_exchange(
            "c",
            [
                {"role": "user", "content": f"q{i}" + "x" * 300},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "t", "type": "function", "function": {"name": "a__b", "arguments": "{}"}}],
                },
                {"role": "tool", "tool_call_id": "t", "content": "r" * 300},
                {"role": "assistant", "content": f"a{i}", "reasoning_content": "secret"},
            ],
        )
    ctx = s.context("c", token_budget=600, max_turns=100, max_age_days=7)
    assert ctx and ctx[0]["role"] == "user"  # never starts mid-exchange
    assert ctx[-1]["content"] == "a4"
    assert len(ctx) % 4 == 0
    assert "secret" not in json.dumps(ctx)
    assert len(s.context("c", 10, 100, 7)) == 0


def test_taint_is_sticky_and_stop_persists(tmp_path: Path) -> None:
    s = StateStore(tmp_path / "s.db")
    assert not s.is_tainted("c") and not s.stopped
    s.mark_tainted("c")
    s.set_stopped(True)
    s.close()
    s2 = StateStore(tmp_path / "s.db")
    assert s2.is_tainted("c") and s2.stopped


def test_prune_by_age(tmp_path: Path) -> None:
    s = StateStore(tmp_path / "s.db")
    s.append_exchange("c", [{"role": "user", "content": "old"}])
    s.db.execute("UPDATE turns SET ts = ?", (time.time() - 10 * 86400,))
    s.append_exchange("c", [{"role": "user", "content": "new"}])
    assert s.prune(7) == 1
    assert [m["content"] for m in s.context("c", 10_000, 100, 7)] == ["new"]
    s.mark_tainted("c")
    assert s.is_tainted("c")


def test_claim_approval_once(tmp_path: Path) -> None:
    s = StateStore(tmp_path / "s.db")
    s.add_approval(
        StoredApproval(
            "apr_1234567890",
            "c",
            "m",
            "act",
            {"tool": "a.b", "arguments": {}},
            "h",
            "x",
            time.time(),
            int(time.time()) + 60,
            "pending",
            False,
        )
    )
    assert s.claim_approval("apr_1234567890", "approved", "phone")
    assert not s.claim_approval("apr_1234567890", "approved", "phone")
    assert s.pending_approvals() == []


def test_expire_approvals(tmp_path: Path) -> None:
    s = StateStore(tmp_path / "s.db")
    s.add_approval(StoredApproval("apr_old_000001", "c", "m", "act", {}, "h", "x", 0, 10, "pending", False))
    assert s.expire_approvals(100) == ["apr_old_000001"]
    a = s.get_approval("apr_old_000001")
    assert a is not None and a.state == "expired"


def test_audit_chain_detects_tampering(tmp_path: Path) -> None:
    a = AuditLog(tmp_path / "a.db")
    for i in range(5):
        a.record("tool_call", tool=f"s.t{i}", duration_ms=1.4)
    assert a.verify().ok and a.verify().count == 5
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        a.db.execute("UPDATE events SET event = 'x' WHERE seq = 2")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        a.db.execute("DELETE FROM events WHERE seq = 2")
    # Someone with file access drops the triggers and edits a row.
    a.db.execute("DROP TRIGGER events_no_update")
    a.db.execute("UPDATE events SET data = ? WHERE seq = 3", (json.dumps({"tool": "evil"}),))
    r = a.verify()
    assert not r.ok and r.broken_at == 3


def test_audit_reopen_continues_chain(tmp_path: Path) -> None:
    a = AuditLog(tmp_path / "a.db")
    a.record("start")
    head = a.head
    a.close()
    b = AuditLog(tmp_path / "a.db")
    assert b.head == head
    b.record("stop")
    assert b.verify().ok and b.verify().count == 2


def test_audit_content_only_when_enabled(tmp_path: Path) -> None:
    a = AuditLog(tmp_path / "a.db")
    a.record("request", content="private", chars=7)
    assert "private" not in json.dumps(a.query())
    b = AuditLog(tmp_path / "b.db", log_content=True)
    b.record("request", content="private")
    assert b.query()[0]["content"] == "private"
