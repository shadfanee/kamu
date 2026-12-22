"""Gateway state in SQLite: conversation context, labels, Stop, pending approvals.

Context keeps recent turns per conversation, limited by a token budget and an
age limit. Old turns are **dropped, not summarised**: a summary written by the
model could carry injected instructions forward without the taint marker.
Taint is per conversation and sticky, even after tainted turns are dropped.
So is the private label (the conversation has held the user's private data),
and the set of known URLs (hashes only) that egress tools may use freely.
Reasoning is never stored. The memories table holds the notes the user
approved (kamu.store.memory); they never expire.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    tainted INTEGER NOT NULL DEFAULT 0,
    private INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS urls (
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    url_hash TEXT NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (conversation_id, url_hash)
);
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    exchange INTEGER NOT NULL,
    ts REAL NOT NULL,
    message TEXT NOT NULL,
    chars INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS turns_conv ON turns(conversation_id, id);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    private INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    conversation_id TEXT,
    message_id TEXT,
    tier TEXT NOT NULL,
    action TEXT NOT NULL,
    action_hash TEXT NOT NULL,
    summary TEXT NOT NULL,
    created REAL NOT NULL,
    expires_at INTEGER NOT NULL,
    state TEXT NOT NULL,
    tainted INTEGER NOT NULL DEFAULT 0,
    decided_by TEXT,
    decided_at REAL
);
"""

# Rough characters-per-token for budgeting. Conservative for English and code.
CHARS_PER_TOKEN = 3.0

# Known URLs kept per conversation; the oldest are forgotten first.
MAX_URLS_PER_CONVERSATION = 5000


def estimate_tokens(chars: int) -> int:
    return int(chars / CHARS_PER_TOKEN) + 1


@dataclass(frozen=True)
class MemoryRow:
    id: int
    text: str
    private: bool
    source: str  # "user" (added by the user) or "kamu" (proposed by the model, approved by the user)
    created: float


@dataclass(frozen=True)
class StoredApproval:
    approval_id: str
    conversation_id: str | None
    message_id: str | None
    tier: str
    action: dict[str, Any]
    action_hash: str
    summary: str
    created: float
    expires_at: int
    state: str
    tainted: bool


class StateStore:
    def __init__(self, path: Path) -> None:
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self._migrate()
        self.db.executescript(SCHEMA)

    def _migrate(self) -> None:
        """Bring a database from an older kamu up to date (columns added later)."""
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(conversations)")}
        if cols and "private" not in cols:
            self.db.execute("ALTER TABLE conversations ADD COLUMN private INTEGER NOT NULL DEFAULT 0")

    def close(self) -> None:
        self.db.close()

    # ---- key/value (Stop) --------------------------------------------------

    def get(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    @property
    def stopped(self) -> bool:
        return self.get("tools_stopped") == "1"

    def set_stopped(self, stopped: bool) -> None:
        self.set("tools_stopped", "1" if stopped else "0")

    # ---- conversations ------------------------------------------------------

    def _ensure(self, conversation_id: str) -> None:
        now = time.time()
        self.db.execute(
            "INSERT INTO conversations(id, created, updated) VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET updated = ?",
            (conversation_id, now, now, now),
        )

    def is_tainted(self, conversation_id: str) -> bool:
        row = self.db.execute("SELECT tainted FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
        return bool(row and row[0])

    def mark_tainted(self, conversation_id: str) -> None:
        self._ensure(conversation_id)
        self.db.execute("UPDATE conversations SET tainted = 1 WHERE id = ?", (conversation_id,))

    def is_private(self, conversation_id: str) -> bool:
        row = self.db.execute("SELECT private FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
        return bool(row and row[0])

    def mark_private(self, conversation_id: str) -> None:
        self._ensure(conversation_id)
        self.db.execute("UPDATE conversations SET private = 1 WHERE id = ?", (conversation_id,))

    def add_url_hashes(self, conversation_id: str, hashes: list[str]) -> None:
        if not hashes:
            return
        self._ensure(conversation_id)
        now = time.time()
        self.db.executemany(
            "INSERT INTO urls(conversation_id, url_hash, ts) VALUES (?, ?, ?) "
            "ON CONFLICT(conversation_id, url_hash) DO UPDATE SET ts = excluded.ts",
            [(conversation_id, h, now) for h in hashes],
        )
        self.db.execute(
            "DELETE FROM urls WHERE conversation_id = ? AND url_hash NOT IN "
            "(SELECT url_hash FROM urls WHERE conversation_id = ? ORDER BY ts DESC LIMIT ?)",
            (conversation_id, conversation_id, MAX_URLS_PER_CONVERSATION),
        )

    def knows_url_hash(self, conversation_id: str, url_hash: str) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM urls WHERE conversation_id = ? AND url_hash = ?", (conversation_id, url_hash)
        ).fetchone()
        return row is not None

    def append_exchange(self, conversation_id: str, messages: list[dict[str, Any]]) -> None:
        """Store one exchange: the user message and everything that answered it."""
        if not messages:
            return
        self._ensure(conversation_id)
        row = self.db.execute(
            "SELECT COALESCE(MAX(exchange), 0) FROM turns WHERE conversation_id = ?", (conversation_id,)
        ).fetchone()
        ex = int(row[0]) + 1
        now = time.time()
        self.db.execute("BEGIN")
        try:
            for m in messages:
                m = {k: v for k, v in m.items() if k != "reasoning_content"}
                text = json.dumps(m, ensure_ascii=False)
                self.db.execute(
                    "INSERT INTO turns(conversation_id, exchange, ts, message, chars) VALUES (?, ?, ?, ?, ?)",
                    (conversation_id, ex, now, text, len(text)),
                )
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def context(
        self, conversation_id: str, token_budget: int, max_turns: int, max_age_days: int
    ) -> list[dict[str, Any]]:
        """Recent whole exchanges that fit the budget, oldest first.

        An exchange is never split, so a tool call is never separated from its result.
        """
        cutoff = time.time() - max_age_days * 86400
        rows = self.db.execute(
            "SELECT exchange, message, chars FROM turns WHERE conversation_id = ? AND ts >= ? ORDER BY id",
            (conversation_id, cutoff),
        ).fetchall()
        exchanges: dict[int, list[tuple[str, int]]] = {}
        for ex, msg, chars in rows:
            exchanges.setdefault(ex, []).append((msg, chars))
        picked: list[list[dict[str, Any]]] = []
        used = 0
        turns = 0
        for ex in sorted(exchanges, reverse=True):
            items = exchanges[ex]
            cost = estimate_tokens(sum(c for _, c in items))
            if used + cost > token_budget or turns + len(items) > max_turns:
                break
            used += cost
            turns += len(items)
            picked.append([json.loads(m) for m, _ in items])
        return [m for ex_msgs in reversed(picked) for m in ex_msgs]

    def prune(self, max_age_days: int) -> int:
        cutoff = time.time() - max_age_days * 86400
        n = self.db.execute("DELETE FROM turns WHERE ts < ?", (cutoff,)).rowcount
        self.db.execute(
            "DELETE FROM conversations WHERE updated < ? AND id NOT IN (SELECT DISTINCT conversation_id FROM turns)",
            (cutoff,),
        )
        self.db.execute("DELETE FROM approvals WHERE expires_at < ?", (int(cutoff),))
        return int(n)

    # ---- memories -----------------------------------------------------------

    def memories(self) -> list[MemoryRow]:
        rows = self.db.execute("SELECT id, text, private, source, created FROM memories ORDER BY id").fetchall()
        return [MemoryRow(r[0], r[1], bool(r[2]), r[3], r[4]) for r in rows]

    def add_memory(self, text: str, private: bool, source: str) -> MemoryRow:
        now = time.time()
        cur = self.db.execute(
            "INSERT INTO memories(text, private, source, created) VALUES (?, ?, ?, ?)",
            (text, int(private), source, now),
        )
        assert cur.lastrowid is not None
        return MemoryRow(cur.lastrowid, text, private, source, now)

    def delete_memory(self, memory_id: int) -> bool:
        return self.db.execute("DELETE FROM memories WHERE id = ?", (memory_id,)).rowcount == 1

    def set_memory_private(self, memory_id: int, private: bool) -> bool:
        cur = self.db.execute("UPDATE memories SET private = ? WHERE id = ?", (int(private), memory_id))
        return cur.rowcount == 1

    # ---- approvals ----------------------------------------------------------

    def add_approval(self, a: StoredApproval) -> None:
        self.db.execute(
            "INSERT INTO approvals(approval_id, conversation_id, message_id, tier, action, action_hash, summary, created, expires_at, state, tainted)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                a.approval_id,
                a.conversation_id,
                a.message_id,
                a.tier,
                json.dumps(a.action, ensure_ascii=False),
                a.action_hash,
                a.summary,
                a.created,
                a.expires_at,
                a.state,
                int(a.tainted),
            ),
        )

    def get_approval(self, approval_id: str) -> StoredApproval | None:
        row = self.db.execute(
            "SELECT approval_id, conversation_id, message_id, tier, action, action_hash, summary, created, expires_at, state, tainted"
            " FROM approvals WHERE approval_id = ?",
            (approval_id,),
        ).fetchone()
        if not row:
            return None
        return StoredApproval(
            row[0], row[1], row[2], row[3], json.loads(row[4]), row[5], row[6], row[7], row[8], row[9], bool(row[10])
        )

    def claim_approval(self, approval_id: str, new_state: str, device_id: str) -> bool:
        """Atomically move a pending approval to a decided state. False if it wasn't pending."""
        cur = self.db.execute(
            "UPDATE approvals SET state = ?, decided_by = ?, decided_at = ? WHERE approval_id = ? AND state = 'pending'",
            (new_state, device_id, time.time(), approval_id),
        )
        return cur.rowcount == 1

    def set_approval_state(self, approval_id: str, state: str) -> None:
        self.db.execute("UPDATE approvals SET state = ? WHERE approval_id = ?", (state, approval_id))

    def pending_approvals(self) -> list[StoredApproval]:
        ids = [
            r[0] for r in self.db.execute("SELECT approval_id FROM approvals WHERE state = 'pending' AND tier = 'act'")
        ]
        return [a for i in ids if (a := self.get_approval(i)) is not None]

    def expire_approvals(self, now: int) -> list[str]:
        ids = [
            r[0]
            for r in self.db.execute(
                "SELECT approval_id FROM approvals WHERE state = 'pending' AND tier = 'act' AND expires_at < ?", (now,)
            )
        ]
        for i in ids:
            self.db.execute("UPDATE approvals SET state = 'expired' WHERE approval_id = ? AND state = 'pending'", (i,))
        return ids
